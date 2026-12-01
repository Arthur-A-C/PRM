"""Sessões de 7 dias (168 h) absolutas: relógio simulado, SQLite em memória, usuários fictícios.

O relógio das sessões (app.services.auth.now_utc), o da Central de Segurança (security_center.now_utc) e o do TOTP
(mfa.clock) andam juntos, para simular dias sem esperar."""

import base64
import secrets
from datetime import datetime, timedelta, timezone

import pyotp
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import get_settings
from app.db import get_db_session
from app.main import app
from app.models import (AuthChallenge, LoginAttempt, LoginSession, Organization, RecoveryCode, SecurityEvent,
                        SecurityPolicy, StoreWriteAuthorization, User, UserMFA)
from app.services import auth as auth_service
from app.services import mfa
from app.services import security_center as center
from app.services.security import hash_password

PASSWORD = "frase-longa-e-segura-1"
TABLES = (Organization, User, LoginSession, LoginAttempt, UserMFA, RecoveryCode, AuthChallenge, SecurityPolicy,
          SecurityEvent, StoreWriteAuthorization)
WEEK = timedelta(hours=168)


class Clock:
    def __init__(self):
        self.at = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def now(self):
        return self.at

    def ts(self):
        return self.at.timestamp()

    def advance(self, delta):
        self.at += delta


@pytest.fixture
def env(monkeypatch):
    for name in ("PRM_SESSION_TTL_HOURS", "PRM_SESSION_IDLE_MINUTES"):
        monkeypatch.delenv(name, raising=False)  # valem os padrões do código
    monkeypatch.setenv("PRM_MFA_ENABLED", "true")
    monkeypatch.setenv("PRM_MFA_ENCRYPTION_KEYS", "k1:" + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())
    get_settings.cache_clear()
    clock = Clock()
    monkeypatch.setattr(auth_service, "now_utc", clock.now)
    monkeypatch.setattr(center, "now_utc", clock.now)
    monkeypatch.setattr(mfa, "clock", clock.ts)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in TABLES:
        model.__table__.create(engine)
    with Session(engine, expire_on_commit=False) as db:
        org, other = Organization(name="Org de testes"), Organization(name="Outra org")
        db.add_all([org, other])
        db.flush()
        people = {}
        for name, role, organization in (("gestora", "gestor", org), ("gestor2", "gestor", org),
                                         ("vend", "vendedor", org), ("estranho", "gestor", other)):
            people[name] = User(name=name, email=f"{name}@empresa.test", role=role, organization_id=organization.id,
                                password_hash=hash_password(PASSWORD), active=True)
            db.add(people[name])
        db.commit()
        app.dependency_overrides[get_db_session] = lambda: db
        yield db, people, clock
        app.dependency_overrides.pop(get_db_session, None)
    engine.dispose()
    get_settings.cache_clear()


def client(ip="10.0.0.1"):
    return TestClient(app, client=(ip, 50000))


def csrf(c):
    return {"X-CSRF-Token": c.cookies.get(get_settings().csrf_cookie_name)}


def logged(email, ip="10.0.0.1"):
    c = client(ip)
    assert c.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
    return c


def reopen(c, ip="10.0.0.1"):
    """Fecha e reabre o navegador: só os cookies persistentes sobrevivem (os mesmos valores)."""
    fresh = client(ip)
    settings = get_settings()
    for name in (settings.session_cookie_name, settings.csrf_cookie_name):
        if c.cookies.get(name):
            fresh.cookies.set(name, c.cookies.get(name))
    return fresh


def only_session(db, user):
    rows = db.scalars(select(LoginSession).where(LoginSession.user_id == user.id,  # válidas agora (relógio simulado)
                                                 LoginSession.revoked_at.is_(None),
                                                 LoginSession.expires_at > auth_service.now_utc())).all()
    assert len(rows) == 1
    return rows[0]


def aware(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# --- configuração e cookies ------------------------------------------------------------------------------------

def test_defaults_are_seven_absolute_days_without_idle_logout(env):
    settings = get_settings()
    assert settings.session_ttl_hours == 168 and settings.session_idle_minutes == 0
    assert settings.mfa_challenge_minutes <= 30  # a etapa intermediária (TOTP) continua curta
    c = client()
    response = c.post("/api/v1/auth/login", json={"email": "gestora@empresa.test", "password": PASSWORD})
    cookies = response.headers.get_list("set-cookie")
    session_cookie = next(h for h in cookies if h.startswith(settings.session_cookie_name + "="))
    csrf_cookie = next(h for h in cookies if h.startswith(settings.csrf_cookie_name + "="))
    for header in (session_cookie, csrf_cookie):
        assert "Max-Age=604800" in header and "samesite=lax" in header.lower()  # persistente: sobrevive ao fechar
    assert "httponly" in session_cookie.lower() and "httponly" not in csrf_cookie.lower()
    assert PASSWORD not in " ".join(cookies)


def test_session_valid_through_the_week_and_expires_exactly_at_168_hours(env):
    db, people, clock = env
    c = logged("gestora@empresa.test")
    row = only_session(db, people["gestora"])
    login_at = clock.now()
    assert aware(row.expires_at) == login_at + WEEK
    for elapsed in (timedelta(hours=1), timedelta(hours=24), timedelta(days=6), WEEK - timedelta(seconds=1)):
        clock.at = login_at + elapsed
        c = reopen(c)  # navegador fechado e reaberto entre um dia e outro
        assert c.get("/api/v1/auth/me").status_code == 200, elapsed
        assert aware(only_session(db, people["gestora"]).expires_at) == login_at + WEEK  # o uso não prolonga
    clock.at = login_at + WEEK
    assert c.get("/api/v1/auth/me").status_code == 401
    assert c.get("/api/v1/seguranca/minha-conta").status_code == 401
    assert c.post("/api/v1/seguranca/sessoes/encerrar-outras", headers=csrf(c)).status_code == 401
    clock.advance(timedelta(days=30))
    assert c.get("/api/v1/auth/me").status_code == 401


def test_idle_days_do_not_log_out_before_the_deadline(env):
    db, people, clock = env
    c = logged("vend@empresa.test")
    clock.advance(timedelta(days=5, hours=23))  # sem nenhum uso nesse intervalo (fim de semana, feriado)
    assert reopen(c).get("/api/v1/auth/me").status_code == 200


def test_api_restart_keeps_valid_sessions(env):
    db, people, clock = env
    c = logged("gestora@empresa.test")
    clock.advance(timedelta(days=2))
    get_settings.cache_clear()  # novo processo: configuração relida; a sessão está no banco
    assert reopen(c).get("/api/v1/auth/me").status_code == 200


# --- revogação --------------------------------------------------------------------------------------------------

def test_logout_revokes_immediately_and_token_cannot_be_reused(env):
    db, people, clock = env
    c = logged("gestora@empresa.test")
    stolen = reopen(c, "10.0.0.66")  # cópia do cookie (ex.: outro navegador com o mesmo valor)
    assert c.post("/api/v1/auth/logout", headers=csrf(c)).status_code == 204
    assert stolen.get("/api/v1/auth/me").status_code == 401
    row = db.scalar(select(LoginSession).where(LoginSession.user_id == people["gestora"].id))
    assert row.revoked_at is not None and row.revoked_reason == "saída (logout)"
    clock.advance(timedelta(hours=1))
    assert stolen.get("/api/v1/auth/me").status_code == 401


def test_revocations_before_the_deadline(env):
    db, people, clock = env
    # O próprio usuário encerra as outras sessões.
    a, b = logged("vend@empresa.test", "10.0.0.11"), logged("vend@empresa.test", "10.0.0.12")
    assert a.post("/api/v1/seguranca/sessoes/encerrar-outras", headers=csrf(a)).json()["sessions_closed"] == 1
    assert b.get("/api/v1/auth/me").status_code == 401 and a.get("/api/v1/auth/me").status_code == 200
    # Administrador da mesma organização encerra uma sessão específica (com autenticação recente).
    admin = logged("gestora@empresa.test", "10.0.0.13")
    sid = only_session(db, people["vend"]).id
    assert admin.post(f"/api/v1/seguranca/admin/sessoes/{sid}/encerrar", headers=csrf(admin)).status_code == 200
    assert a.get("/api/v1/auth/me").status_code == 401
    # Administrador de outra organização não alcança a sessão.
    target = logged("gestor2@empresa.test", "10.0.0.14")
    sid = only_session(db, people["gestor2"]).id
    stranger = logged("estranho@empresa.test", "10.0.0.15")
    assert stranger.post(f"/api/v1/seguranca/admin/sessoes/{sid}/encerrar", headers=csrf(stranger)).status_code == 404
    assert target.get("/api/v1/auth/me").status_code == 200
    # Conta desativada: a sessão para de valer na hora.
    people["gestor2"].active = False
    db.commit()
    assert target.get("/api/v1/auth/me").status_code == 401


def test_password_change_revokes_week_long_sessions(env):
    db, people, clock = env
    c = logged("vend@empresa.test")
    clock.advance(timedelta(days=3))
    form = {"email": "vend@empresa.test", "current_password": PASSWORD, "new_password": "outra-frase-bem-longa-2",
            "confirm_password": "outra-frase-bem-longa-2"}
    assert client("10.0.0.20").post("/conta/senha", data=form, follow_redirects=False).status_code == 303
    assert c.get("/api/v1/auth/me").status_code == 401


# --- 2FA e autenticação recente ---------------------------------------------------------------------------------

def enroll(c, clock):
    setup = c.post("/api/v1/seguranca/2fa/iniciar", headers=csrf(c)).json()
    secret = setup["secret"].replace(" ", "")
    done = c.post("/api/v1/seguranca/2fa/confirmar", json={"code": pyotp.TOTP(secret).at(clock.ts())},
                  headers=csrf(c))
    assert done.status_code == 200
    return secret


def test_2fa_account_after_expiry_needs_password_and_code_and_gets_a_new_week(env):
    db, people, clock = env
    c = logged("gestora@empresa.test")
    secret = enroll(c, clock)
    first = only_session(db, people["gestora"])
    clock.advance(WEEK)
    assert c.get("/api/v1/auth/me").status_code == 401
    again = client("10.0.0.30")
    step1 = again.post("/api/v1/auth/login", json={"email": "gestora@empresa.test", "password": PASSWORD})
    assert step1.json() == {"mfa_required": True, "next": "/api/v1/auth/login/2fa"}
    assert again.get("/api/v1/auth/me").status_code == 401  # senha sozinha não abre sessão
    clock.advance(timedelta(seconds=30))
    assert again.post("/api/v1/auth/login/2fa", json={"code": pyotp.TOTP(secret).at(clock.ts())}).status_code == 200
    second = only_session(db, people["gestora"])
    assert second.id != first.id and second.token_hash != first.token_hash  # sessão nova, token novo
    assert second.mfa_verified and aware(second.expires_at) == clock.now() + WEEK
    clock.advance(WEEK - timedelta(seconds=1))
    assert again.get("/api/v1/auth/me").status_code == 200


def test_user_without_2fa_logs_in_again_with_password_only(env):
    db, people, clock = env
    c = logged("vend@empresa.test")
    clock.advance(WEEK + timedelta(minutes=1))
    assert c.get("/api/v1/auth/me").status_code == 401
    again = logged("vend@empresa.test", "10.0.0.31")
    assert aware(only_session(db, people["vend"]).expires_at) == clock.now() + WEEK
    assert again.get("/api/v1/auth/me").status_code == 200


def test_week_long_session_is_not_recent_authentication(env):
    db, people, clock = env
    c = logged("gestora@empresa.test")
    secret = enroll(c, clock)
    clock.advance(timedelta(days=1))
    assert c.get("/api/v1/auth/me").status_code == 200
    refused = c.post("/api/v1/seguranca/2fa/codigos", headers=csrf(c))  # ação sensível
    assert refused.status_code == 401 and refused.headers.get("X-PRM-Reauth") == "required"
    target = logged("vend@empresa.test", "10.0.0.40")
    clock.advance(timedelta(minutes=11))
    vid = only_session(db, people["vend"]).id
    admin_action = c.post(f"/api/v1/seguranca/admin/sessoes/{vid}/encerrar", headers=csrf(c))
    assert admin_action.status_code == 401 and target.get("/api/v1/auth/me").status_code == 200


def test_security_center_lists_expiry_without_tokens(env):
    db, people, clock = env
    c = logged("gestora@empresa.test")
    logged("vend@empresa.test", "10.0.0.50")
    mine = c.get("/api/v1/seguranca/minha-conta").json()["sessions"]
    assert mine[0]["expires_at"] == (clock.now() + WEEK).isoformat()
    view = c.get("/api/v1/seguranca/admin/visao").json()
    assert {s["user"] for s in view["sessions"]} == {"gestora", "vend"}  # só a própria organização
    assert view["settings"]["session_ttl_hours"] == 168 and view["settings"]["session_idle_minutes"] == 0
    rows = db.scalars(select(LoginSession)).all()
    text = c.get("/api/v1/seguranca/minha-conta").text + c.get("/api/v1/seguranca/admin/visao").text
    assert not any(r.token_hash in text or r.csrf_hash in text for r in rows)
    assert c.cookies.get(get_settings().session_cookie_name) not in text
