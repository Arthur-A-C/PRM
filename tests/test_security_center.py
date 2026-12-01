"""Central de Segurança: 2FA (TOTP), recuperação, política por cargo, sessões, administração e autorização
reforçada das operações de loja. Banco SQLite em memória, usuários fictícios, nenhum serviço externo."""

import base64
import re
import secrets
import uuid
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
from app.services import mfa, mfa_crypto
from app.services import security_center as center
from app.services.auth import AuthContext
from app.services.security import hash_password

PASSWORD = "frase-longa-e-segura-1"
TABLES = (Organization, User, LoginSession, LoginAttempt, UserMFA, RecoveryCode, AuthChallenge, SecurityPolicy,
          SecurityEvent, StoreWriteAuthorization)


def new_key(kid="k1"):
    return f"{kid}:" + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now

    def tick(self, seconds=30):
        self.now += seconds


@pytest.fixture
def env(monkeypatch):
    key = new_key()
    for name, value in {"PRM_MFA_ENABLED": "true", "PRM_MFA_ENCRYPTION_KEYS": key, "PRM_STORE_STRONG_AUTH": "audit",
                        "PRM_SESSION_IDLE_MINUTES": "240"}.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    clock = Clock()
    monkeypatch.setattr(mfa, "clock", clock)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in TABLES:
        model.__table__.create(engine)
    with Session(engine, expire_on_commit=False) as db:
        org = Organization(name="Org de testes")
        other = Organization(name="Outra org")
        db.add_all([org, other])
        db.flush()
        people = {}
        for name, role, organization in (("dev", "desenvolvedor", org), ("gestora", "gestor", org),
                                         ("gestor2", "gestor", org), ("vend", "vendedor", org),
                                         ("estranho", "gestor", other)):
            user = User(name=name, email=f"{name}@empresa.test", role=role, organization_id=organization.id,
                        password_hash=hash_password(PASSWORD), active=True)
            db.add(user)
            people[name] = user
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


def login(c, email, password=PASSWORD):
    return c.post("/api/v1/auth/login", json={"email": email, "password": password})


def code_for(secret, clock, offset=0):
    return pyotp.TOTP(secret.replace(" ", "")).at(clock.now + offset)


def enroll(c, clock):
    """Ativa o 2FA pela tela Meu perfil (sessão recém-aberta = reautenticação recente)."""
    setup = c.post("/api/v1/seguranca/2fa/iniciar", headers=csrf(c)).json()
    done = c.post("/api/v1/seguranca/2fa/confirmar", json={"code": code_for(setup["secret"], clock)}, headers=csrf(c))
    assert done.status_code == 200, done.text
    return setup["secret"].replace(" ", ""), done.json()["recovery_codes"]


def form_token(html):
    return re.search(r'name="form_token" value="([0-9a-f]{64})"', html).group(1)


def logged(email, ip="10.0.0.1"):
    c = client(ip)
    assert login(c, email).status_code == 200
    return c


def mfa_login(email, secret, clock, ip="10.0.0.2"):
    c = client(ip)
    first = login(c, email)
    assert first.json() == {"mfa_required": True, "next": "/api/v1/auth/login/2fa"}
    clock.tick()
    assert c.post("/api/v1/auth/login/2fa", json={"code": code_for(secret, clock)}).status_code == 200
    return c


# --- ativação ------------------------------------------------------------------------------------------

def test_activation_needs_confirmation_and_stores_only_ciphertext_and_hashes(env):
    db, people, clock = env
    c = logged("vend@empresa.test")
    setup = c.post("/api/v1/seguranca/2fa/iniciar", headers=csrf(c))
    assert setup.status_code == 200 and setup.json()["qr"].startswith("data:image/svg+xml;base64,")
    secret = setup.json()["secret"].replace(" ", "")
    # Pendente não ativa nada: o login continua sem 2º fator e a conta aparece sem 2FA.
    assert not mfa.is_enabled(db, people["vend"].id)
    assert login(client("10.0.0.6"), "vend@empresa.test").json()["role"] == "vendedor"
    assert c.post("/api/v1/seguranca/2fa/confirmar", json={"code": "000000"}, headers=csrf(c)).status_code == 422
    assert not mfa.is_enabled(db, people["vend"].id)
    done = c.post("/api/v1/seguranca/2fa/confirmar", json={"code": code_for(secret, clock)}, headers=csrf(c))
    codes = done.json()["recovery_codes"]
    assert done.status_code == 200 and len(codes) == 10 and len(set(codes)) == 10
    row = db.scalar(select(UserMFA).where(UserMFA.user_id == people["vend"].id))
    assert row.status == "active" and secret not in row.secret_ciphertext
    stored = [r.code_hash for r in db.scalars(select(RecoveryCode))]
    assert all(code.replace("-", "") not in h for code in codes for h in stored)
    account = c.get("/api/v1/seguranca/minha-conta").text
    assert secret not in account and "secret" not in account.lower().replace("keys_configured", "")


def test_enrollment_requires_recent_password(env):
    db, people, clock = env
    c = logged("vend@empresa.test")
    session = db.scalar(select(LoginSession))
    session.reauth_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    db.commit()
    refused = c.post("/api/v1/seguranca/2fa/iniciar", headers=csrf(c))
    assert refused.status_code == 401 and refused.headers["X-PRM-Reauth"] == "required"
    assert c.post("/api/v1/seguranca/reautenticar", json={"password": "errada"}, headers=csrf(c)).status_code == 401
    assert c.post("/api/v1/seguranca/reautenticar", json={"password": PASSWORD}, headers=csrf(c)).status_code == 200
    assert c.post("/api/v1/seguranca/2fa/iniciar", headers=csrf(c)).status_code == 200


def test_pending_enrollment_expires(env, monkeypatch):
    db, people, clock = env
    c = logged("vend@empresa.test")
    secret = c.post("/api/v1/seguranca/2fa/iniciar", headers=csrf(c)).json()["secret"]
    pending = db.scalar(select(UserMFA))
    pending.pending_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    expired = c.post("/api/v1/seguranca/2fa/confirmar", json={"code": code_for(secret, clock)}, headers=csrf(c))
    assert expired.status_code == 422 and "expirado" in expired.json()["detail"]
    assert not mfa.is_enabled(db, people["vend"].id)


def test_pilot_list_limits_voluntary_activation(env, monkeypatch):
    monkeypatch.setenv("PRM_MFA_PILOT_EMAILS", "gestora@empresa.test")
    get_settings.cache_clear()
    c = logged("vend@empresa.test")
    assert c.post("/api/v1/seguranca/2fa/iniciar", headers=csrf(c)).status_code == 403
    g = logged("gestora@empresa.test")
    assert g.post("/api/v1/seguranca/2fa/iniciar", headers=csrf(g)).status_code == 200


# --- códigos ---------------------------------------------------------------------------------------------

def test_totp_window_expiry_and_replay(env):
    db, people, clock = env
    secret = pyotp.random_base32()
    assert mfa.matching_step(secret, code_for(secret, clock), 1) is not None
    assert mfa.matching_step(secret, code_for(secret, clock, -30), 1) is not None     # relógio 30 s atrasado
    assert mfa.matching_step(secret, code_for(secret, clock, 30), 1) is not None      # 30 s adiantado
    assert mfa.matching_step(secret, code_for(secret, clock, -90), 1) is None         # expirado
    assert mfa.matching_step(secret, "12345", 1) is None and mfa.matching_step(secret, "abcdef", 1) is None

    c = logged("vend@empresa.test")
    secret, _ = enroll(c, clock)
    clock.tick()
    used = code_for(secret, clock)
    first = client("10.0.0.3")
    login(first, "vend@empresa.test")
    assert first.post("/api/v1/auth/login/2fa", json={"code": used}).status_code == 200
    second = client("10.0.0.4")
    login(second, "vend@empresa.test")
    replay = second.post("/api/v1/auth/login/2fa", json={"code": used})
    assert replay.status_code == 401 and get_settings().session_cookie_name not in second.cookies


def test_recovery_code_is_single_use(env):
    db, people, clock = env
    c = logged("vend@empresa.test")
    secret, codes = enroll(c, clock)
    for attempt, expected in ((codes[0], 200), (codes[0], 401)):
        other = client("10.0.0.5")
        login(other, "vend@empresa.test")
        assert other.post("/api/v1/auth/login/2fa", json={"code": attempt.upper()}).status_code == expected
    assert mfa.remaining_recovery_codes(db, people["vend"].id) == 9
    notices = db.scalars(select(SecurityEvent).where(SecurityEvent.event == "mfa_recovery_used")).all()
    assert notices and notices[0].notify


def test_regenerate_codes_and_self_disable_need_recent_password_and_code(env):
    db, people, clock = env
    c = logged("gestora@empresa.test")
    secret, old_codes = enroll(c, clock)
    new_codes = c.post("/api/v1/seguranca/2fa/codigos", headers=csrf(c)).json()["recovery_codes"]
    assert len(new_codes) == 10 and not set(new_codes) & set(old_codes)
    assert mfa.remaining_recovery_codes(db, people["gestora"].id) == 10
    for attempt, expected in ((old_codes[1], 401), (new_codes[1], 200)):  # os antigos deixam de valer
        other = client("10.0.0.6")
        login(other, "gestora@empresa.test")
        assert other.post("/api/v1/auth/login/2fa", json={"code": attempt}).status_code == expected
    # A tela mostra só a quantidade restante, nunca os códigos já emitidos.
    me = c.get("/api/v1/seguranca/minha-conta").text
    assert not any(code in me for code in new_codes) and secret not in me
    # Fora da janela de reautenticação: desativar exige senha E código.
    for row in db.scalars(select(LoginSession).where(LoginSession.user_id == people["gestora"].id)):
        row.reauth_at = datetime.now(timezone.utc) - timedelta(days=1)
    db.commit()
    assert c.post("/api/v1/seguranca/2fa/desativar", headers=csrf(c)).status_code == 401
    assert c.post("/api/v1/seguranca/reautenticar", json={"password": PASSWORD}, headers=csrf(c)).status_code == 401
    clock.tick()
    ok = c.post("/api/v1/seguranca/reautenticar", json={"password": PASSWORD, "code": code_for(secret, clock)},
                headers=csrf(c))
    assert ok.status_code == 200
    assert c.post("/api/v1/seguranca/2fa/desativar").status_code == 403  # sem CSRF
    assert c.post("/api/v1/seguranca/2fa/desativar", headers=csrf(c)).status_code == 200
    assert not mfa.is_enabled(db, people["gestora"].id)
    assert login(client("10.0.0.7"), "gestora@empresa.test").json().get("mfa_required") is not True
    events = {e.event for e in db.scalars(select(SecurityEvent))}
    assert {"mfa_recovery_regenerated", "mfa_disabled"} <= events


# --- login em duas etapas ----------------------------------------------------------------------------------

def test_incomplete_login_has_no_access_anywhere(env):
    db, people, clock = env
    c = logged("gestora@empresa.test")
    secret, _ = enroll(c, clock)
    attacker = client("10.0.0.9")
    first = login(attacker, "gestora@empresa.test")
    assert first.status_code == 200 and first.json()["mfa_required"]
    settings = get_settings()
    assert settings.session_cookie_name not in attacker.cookies and settings.mfa_cookie_name in attacker.cookies
    # Só o cookie intermediário: nada além de concluir a verificação.
    assert attacker.get("/api/v1/auth/me").status_code == 401
    assert attacker.get("/api/v1/seguranca/minha-conta").status_code == 401
    assert attacker.get("/api/v1/cadastro-api").status_code == 401
    assert attacker.get("/", follow_redirects=False).headers["location"] == "/login"
    # O token do desafio usado como cookie de sessão não vale.
    attacker.cookies.set(settings.session_cookie_name, attacker.cookies.get(settings.mfa_cookie_name))
    assert attacker.get("/api/v1/auth/me").status_code == 401
    assert db.scalar(select(LoginSession).where(LoginSession.user_id == people["gestora"].id,
                                                LoginSession.mfa_verified.is_(True))) is not None  # só a do enroll
    # Sem cookie de desafio não existe 2ª etapa.
    assert client("10.0.0.8").post("/api/v1/auth/login/2fa", json={"code": "123456"}).status_code == 401


def test_page_login_flow_with_2fa(env):
    db, people, clock = env
    secret, _ = enroll(logged("gestora@empresa.test"), clock)
    c = client("10.0.0.20")
    first = c.post("/login", data={"email": "gestora@empresa.test", "password": PASSWORD}, follow_redirects=False)
    assert first.status_code == 303 and first.headers["location"] == "/login/verificacao"
    page = c.get("/login/verificacao")
    assert page.status_code == 200
    token = form_token(page.text)
    # Sem o token do formulário (ex.: envio vindo de outro site), nada é conferido nem consumido.
    forged = c.post("/login/verificacao", data={"code": "000000"}, follow_redirects=False)
    assert forged.status_code == 403
    wrong = c.post("/login/verificacao", data={"code": "000000", "form_token": token}, follow_redirects=False)
    assert wrong.status_code == 401
    clock.tick()
    ok = c.post("/login/verificacao", data={"code": code_for(secret, clock), "form_token": token}, follow_redirects=False)
    assert ok.status_code == 303 and get_settings().session_cookie_name in ok.cookies


def test_challenge_attempts_and_account_limit(env):
    db, people, clock = env
    secret, _ = enroll(logged("vend@empresa.test"), clock)
    c = client("10.0.0.30")
    login(c, "vend@empresa.test")
    for _ in range(5):
        assert c.post("/api/v1/auth/login/2fa", json={"code": "000000"}).status_code == 401
    clock.tick()
    assert c.post("/api/v1/auth/login/2fa", json={"code": code_for(secret, clock)}).status_code == 401  # desafio encerrado
    # Mais tentativas em novos desafios, de outros IPs: limite por conta para o 2º fator.
    for i in range(5):
        other = client(f"10.0.1.{i}")
        login(other, "vend@empresa.test")
        other.post("/api/v1/auth/login/2fa", json={"code": "000000"})
    last = client("10.0.2.1")
    login(last, "vend@empresa.test")
    clock.tick()
    blocked = last.post("/api/v1/auth/login/2fa", json={"code": code_for(secret, clock)})
    assert blocked.status_code == 429


def test_password_success_before_2fa_does_not_reset_the_limit(env):
    db, people, clock = env
    enroll(logged("vend@empresa.test"), clock)
    c = client("10.0.0.40")
    for _ in range(5):
        login(c, "vend@empresa.test")  # senha certa (parcial) ...
        c.post("/api/v1/auth/login/2fa", json={"code": "000000"})  # ... código errado
    assert login(c, "vend@empresa.test").status_code == 429  # conta+IP bloqueados mesmo com senhas corretas


# --- política e cadastro obrigatório -----------------------------------------------------------------------

def test_required_policy_forces_enrollment_before_any_session(env):
    db, people, clock = env
    db.add(SecurityPolicy(organization_id=people["vend"].organization_id, role="vendedor", require_mfa=True))
    db.commit()
    c = client("10.0.0.50")
    first = login(c, "vend@empresa.test")
    assert first.json()["mfa_enrollment_required"] and get_settings().session_cookie_name not in c.cookies
    assert c.get("/api/v1/auth/me").status_code == 401
    raw_challenge = c.cookies[get_settings().mfa_cookie_name]
    page = c.get("/login/configurar-2fa")
    # O GET é somente leitura: não gera segredo nem QR Code.
    assert page.status_code == 200 and "data:image/svg+xml" not in page.text
    assert db.scalar(select(UserMFA).where(UserMFA.status == "pending")) is None
    token = form_token(page.text)
    assert c.post("/login/configurar-2fa/iniciar", data={}).status_code == 403
    assert db.scalar(select(UserMFA).where(UserMFA.status == "pending")) is None
    started = c.post("/login/configurar-2fa/iniciar", data={"form_token": token})
    assert started.status_code == 200 and "data:image/svg+xml;base64," in started.text
    pending = db.scalar(select(UserMFA).where(UserMFA.status == "pending"))
    secret = mfa._secret(get_settings(), pending)
    assert c.post("/login/configurar-2fa", data={"code": code_for(secret, clock)}).status_code == 403
    done = c.post("/login/configurar-2fa", data={"code": code_for(secret, clock), "form_token": token})
    assert done.status_code == 200 and "códigos de recuperação" in done.text.lower()
    assert c.get("/api/v1/auth/me").status_code == 200 and mfa.is_enabled(db, people["vend"].id)
    # Desativar não é permitido quando o cargo exige; trocar de celular é.
    assert c.post("/api/v1/seguranca/2fa/desativar", headers=csrf(c)).status_code == 403


def test_grace_period_warns_without_blocking(env):
    db, people, clock = env
    db.add(SecurityPolicy(organization_id=people["vend"].organization_id, role="vendedor", require_mfa=True,
                          enforce_from=datetime.now(timezone.utc) + timedelta(days=7)))
    db.commit()
    c = client()
    assert login(c, "vend@empresa.test").json()["role"] == "vendedor"
    account = c.get("/api/v1/seguranca/minha-conta").json()
    assert account["mfa"]["grace_until"] and not account["mfa"]["required"] and account["mfa"]["can_enroll"]


def test_policy_needs_admin_own_2fa_and_closes_sessions_without_2fa(env):
    db, people, clock = env
    vendor = logged("vend@empresa.test", "10.0.0.61")
    admin = logged("gestora@empresa.test", "10.0.0.60")
    body = {"role": "gestor", "require_mfa": True}
    assert admin.put("/api/v1/seguranca/admin/politica", json=body, headers=csrf(admin)).status_code == 409
    enroll(admin, clock)
    assert admin.put("/api/v1/seguranca/admin/politica", json=body, headers=csrf(admin)).status_code == 200
    assert admin.put("/api/v1/seguranca/admin/politica", json={"role": "vendedor", "require_mfa": True},
                     headers=csrf(admin)).status_code == 200
    assert vendor.get("/api/v1/auth/me").status_code == 401  # sessão sem 2FA encerrada pela política
    assert admin.get("/api/v1/auth/me").status_code == 200


# --- recuperação e administração -----------------------------------------------------------------------------

def test_admin_reset_requires_strong_auth_and_never_shows_secret(env):
    db, people, clock = env
    vend = logged("vend@empresa.test", "10.0.0.70")
    secret, _ = enroll(vend, clock)
    admin = logged("gestora@empresa.test", "10.0.0.71")
    body = {"reason": "celular roubado sem códigos", "verification": "presencial", "ticket": "CH-1"}
    url = f"/api/v1/seguranca/admin/usuarios/{people['vend'].id}/redefinir-2fa"
    session = db.scalar(select(LoginSession).where(LoginSession.user_id == people["gestora"].id))
    session.reauth_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db.commit()
    assert admin.post(url, json=body, headers=csrf(admin)).status_code == 401  # reautenticação exigida
    assert admin.post("/api/v1/seguranca/reautenticar", json={"password": PASSWORD}, headers=csrf(admin)).status_code == 200
    done = admin.post(url, json=body, headers=csrf(admin))
    assert done.status_code == 200 and secret not in done.text
    assert not mfa.is_enabled(db, people["vend"].id) and vend.get("/api/v1/auth/me").status_code == 401
    event = db.scalar(select(SecurityEvent).where(SecurityEvent.event == "mfa_reset_by_admin"))
    assert event.notify and event.details["verification"] == "presencial" and event.actor_id == people["gestora"].id
    overview = admin.get("/api/v1/seguranca/admin/visao").text
    assert secret not in overview and "password_hash" not in overview and "code_hash" not in overview


def test_admin_limits(env):
    db, people, clock = env
    admin = logged("gestora@empresa.test")
    enroll(logged("dev@empresa.test", "10.0.0.80"), clock)
    enroll(admin, clock)
    body = {"reason": "teste de limites administrativos", "verification": "presencial"}
    me = admin.post(f"/api/v1/seguranca/admin/usuarios/{people['gestora'].id}/redefinir-2fa", json=body, headers=csrf(admin))
    assert me.status_code == 403  # nunca o próprio 2FA
    dev = admin.post(f"/api/v1/seguranca/admin/usuarios/{people['dev'].id}/redefinir-2fa", json=body, headers=csrf(admin))
    assert dev.status_code == 403  # gestor não altera desenvolvedor
    stranger = admin.post(f"/api/v1/seguranca/admin/usuarios/{people['estranho'].id}/encerrar-sessoes", headers=csrf(admin))
    assert stranger.status_code == 404  # outra organização (sem IDOR)
    login(client("10.7.7.7"), "estranho@empresa.test", "errada")  # falha em conta de outra organização
    attempts = admin.get("/api/v1/seguranca/admin/visao").json()["attempts"]
    assert all(a["email"] != "estranho@empresa.test" and a["ip"] != "10.7.7.7" for a in attempts)
    seller = logged("vend@empresa.test", "10.0.0.81")
    assert seller.get("/api/v1/seguranca/admin/visao").status_code == 403
    assert seller.get("/api/v1/seguranca/minha-conta").status_code == 200
    from app.services.access import api_allowed
    assert not api_allowed("vendedor", "/api/v1/seguranca/admin/visao")
    assert api_allowed("vendedor", "/api/v1/seguranca/2fa/iniciar")
    assert admin.post("/api/v1/seguranca/2fa/codigos").status_code == 403  # sem CSRF


# --- sessões ----------------------------------------------------------------------------------------------------

def test_idle_expiry_logout_and_remote_revocation(env):
    db, people, clock = env
    c = logged("vend@empresa.test")
    session = db.scalar(select(LoginSession))
    session.last_seen_at = datetime.now(timezone.utc) - timedelta(minutes=241)
    db.commit()
    assert c.get("/api/v1/auth/me").status_code == 401
    assert db.scalar(select(LoginSession)).revoked_reason == "inatividade"
    c = logged("vend@empresa.test")
    assert c.post("/api/v1/auth/logout", headers=csrf(c)).status_code == 204
    assert c.get("/api/v1/auth/me").status_code == 401
    a, b = logged("vend@empresa.test", "10.0.0.91"), logged("vend@empresa.test", "10.0.0.92")
    assert a.post("/api/v1/seguranca/sessoes/encerrar-outras", headers=csrf(a)).json()["sessions_closed"] >= 1
    assert b.get("/api/v1/auth/me").status_code == 401 and a.get("/api/v1/auth/me").status_code == 200
    other = db.scalar(select(LoginSession).where(LoginSession.user_id == people["gestora"].id))
    assert other is None  # nunca encerra sessão alheia pela rota pessoal
    g = logged("gestora@empresa.test", "10.0.0.93")
    gid = db.scalar(select(LoginSession).where(LoginSession.user_id == people["gestora"].id)).id
    assert a.post(f"/api/v1/seguranca/sessoes/{gid}/encerrar", headers=csrf(a)).status_code == 404
    assert g.get("/api/v1/auth/me").status_code == 200


def test_legacy_sessions_without_new_columns_still_work(env):
    db, people, clock = env
    c = logged("vend@empresa.test")
    session = db.scalar(select(LoginSession))
    session.last_seen_at = session.ip = session.user_agent = session.mfa_verified = session.reauth_at = None
    session.reauth_mfa = None
    db.commit()
    assert c.get("/api/v1/auth/me").status_code == 200


def test_2fa_change_and_password_change_close_sessions(env):
    db, people, clock = env
    other = logged("vend@empresa.test", "10.0.0.100")
    c = logged("vend@empresa.test", "10.0.0.101")
    secret, _ = enroll(c, clock)
    assert other.get("/api/v1/auth/me").status_code == 401 and c.get("/api/v1/auth/me").status_code == 200
    form = {"email": "vend@empresa.test", "current_password": PASSWORD, "new_password": "outra-frase-bem-longa-2",
            "confirm_password": "outra-frase-bem-longa-2"}
    assert client("10.0.0.102").post("/conta/senha", data=form, follow_redirects=False).status_code == 401  # sem código
    clock.tick()
    done = client("10.0.0.102").post("/conta/senha", data={**form, "code": code_for(secret, clock)}, follow_redirects=False)
    assert done.status_code == 303 and c.get("/api/v1/auth/me").status_code == 401


# --- cifra ------------------------------------------------------------------------------------------------------

def test_crypto_binding_rotation_and_fail_closed(env, monkeypatch):
    db, people, clock = env
    settings = get_settings()
    kid, token = mfa_crypto.encrypt(settings, "user-a", "SEGREDO")
    assert mfa_crypto.decrypt(settings, "user-a", kid, token) == "SEGREDO"
    with pytest.raises(Exception):
        mfa_crypto.decrypt(settings, "user-b", kid, token)  # AAD: não serve para outra conta
    old = settings.mfa_encryption_keys.get_secret_value()
    monkeypatch.setenv("PRM_MFA_ENCRYPTION_KEYS", new_key("k2") + "," + old)
    get_settings.cache_clear()
    assert mfa_crypto.decrypt(get_settings(), "user-a", kid, token) == "SEGREDO"  # rotação
    assert mfa_crypto.encrypt(get_settings(), "user-a", "x")[0] == "k2"

    c = logged("vend@empresa.test")
    secret, codes = enroll(c, clock)
    monkeypatch.setenv("PRM_MFA_ENCRYPTION_KEYS", "")
    get_settings.cache_clear()
    blocked = client("10.0.0.110")
    login(blocked, "vend@empresa.test")
    clock.tick()
    assert blocked.post("/api/v1/auth/login/2fa", json={"code": code_for(secret, clock)}).status_code == 401
    assert blocked.post("/api/v1/auth/login/2fa", json={"code": codes[1]}).status_code == 200  # recuperação segue valendo
    g = logged("gestora@empresa.test", "10.0.0.111")
    assert g.post("/api/v1/seguranca/2fa/iniciar", headers=csrf(g)).status_code == 503  # sem chave, sem cadastro


# --- lojas: autorização reforçada ----------------------------------------------------------------------------------

def _auth_for(db, user, *, reauth=True, mfa_ok=False):
    session = LoginSession(user_id=user.id, token_hash=uuid.uuid4().hex, csrf_hash="x",
                           expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                           reauth_at=datetime.now(timezone.utc) if reauth else None, reauth_mfa=mfa_ok)
    db.add(session)
    db.flush()
    return AuthContext(user, session)


def test_store_authorization_enforce(env, monkeypatch):
    from fastapi import HTTPException
    db, people, clock = env
    monkeypatch.setenv("PRM_STORE_STRONG_AUTH", "enforce")
    get_settings.cache_clear()
    settings = get_settings()
    user = people["gestora"]
    stale = _auth_for(db, user, reauth=False)
    with pytest.raises(HTTPException) as refused:
        center.store_authorization(db, stale, settings, purpose="store_publish", scope="lote-1", items=["A"])
    assert refused.value.status_code == 401
    fresh = _auth_for(db, user)
    granted = center.store_authorization(db, fresh, settings, purpose="store_publish", scope="lote-1", items=["A", "B"])
    check = lambda **kw: center.check_store_authorization(db, settings, kw.get("id", granted), actor=kw.get("actor", user.id),
                                                          organization_id=user.organization_id,
                                                          purposes=("store_publish",), scope=kw.get("scope", "lote-1"))
    assert check() is True
    for kwargs in ({"scope": "outro-lote"}, {"actor": people["gestor2"].id}, {"id": None}, {"id": "nao-e-uuid"}):
        with pytest.raises(center.StoreAuthorizationRefused):
            check(**kwargs)
    # Cargo passa a exigir 2FA: autorização emitida sem 2FA deixa de valer no worker.
    db.add(SecurityPolicy(organization_id=user.organization_id, role="gestor", require_mfa=True))
    db.commit()
    with pytest.raises(center.StoreAuthorizationRefused):
        check()
    with pytest.raises(HTTPException) as no_mfa:
        center.store_authorization(db, fresh, settings, purpose="store_publish", scope="lote-1")
    assert no_mfa.value.status_code == 403
    # Revogação (troca de senha/2FA) e expiração.
    db.delete(db.get(SecurityPolicy, (user.organization_id, "gestor")))
    db.commit()
    assert check() is True
    center.revoke_store_authorizations(db, user.id, "teste")
    with pytest.raises(center.StoreAuthorizationRefused):
        check()


def test_store_authorization_audit_never_blocks(env, monkeypatch):
    db, people, clock = env
    settings = get_settings()
    assert settings.store_strong_auth == "audit"
    stale = _auth_for(db, people["gestora"], reauth=False)
    assert center.store_authorization(db, stale, settings, purpose="store_publish", scope="l", items=["A"]) is None
    assert db.scalar(select(SecurityEvent).where(SecurityEvent.event == "store_authorization_missing"))
    assert center.check_store_authorization(db, settings, None, actor=people["gestora"].id,
                                            organization_id=people["gestora"].organization_id,
                                            purposes=("store_publish",), scope="l") is False


def test_worker_recheck_uses_strong_authorization(env, monkeypatch):
    """O worker confere a autorização persistente; não usa sessão nem código TOTP."""
    from app.services import store_registration_authorization as authorization
    db, people, clock = env
    monkeypatch.setenv("PRM_STORE_STRONG_AUTH", "enforce")
    get_settings.cache_clear()
    user = people["gestora"]
    granted = center.store_authorization(db, _auth_for(db, user), get_settings(), purpose="store_publish",
                                         scope="lote-9", items=["SKU1"])
    db.commit()

    class Factory:
        def __call__(self):
            return self

        def __enter__(self):
            return db

        def __exit__(self, *exc):
            return False

    job = {"org": str(user.organization_id), "batch": "lote-9"}
    authorization.check_strong({"by": str(user.id), "strong_auth": granted}, job, "publish", Factory())
    with pytest.raises(PermissionError):
        authorization.check_strong({"by": str(user.id)}, job, "publish", Factory())
    with pytest.raises(PermissionError):
        authorization.check_strong({"by": str(user.id), "strong_auth": granted}, {**job, "batch": "outro"}, "publish", Factory())
    with pytest.raises(PermissionError):
        authorization.check_strong({"by": str(user.id), "strong_auth": granted}, job, "rollback", Factory())


def test_store_authorization_scope_org_expiry_and_off(env, monkeypatch):
    """Modo enforce: vinculada a usuário + organização, lote, finalidade e prazo; off não emite nem confere nada."""
    db, people, clock = env
    monkeypatch.setenv("PRM_STORE_STRONG_AUTH", "enforce")
    get_settings.cache_clear()
    settings = get_settings()
    user = people["gestora"]
    granted = center.store_authorization(db, _auth_for(db, user), settings, purpose="store_publish", scope="lote-7",
                                         items=["SKU1"])
    db.commit()
    row = db.get(StoreWriteAuthorization, uuid.UUID(granted))
    assert row.organization_id == user.organization_id and row.user_id == user.id and row.items_sha256
    check = lambda **kw: center.check_store_authorization(
        db, settings, granted, actor=kw.get("actor", user.id), organization_id=kw.get("org", user.organization_id),
        purposes=kw.get("purposes", ("store_publish",)), scope=kw.get("scope", "lote-7"))
    assert check() is True
    refusals = ({"org": people["estranho"].organization_id}, {"actor": people["estranho"].id},
                {"purposes": ("store_rollback",)}, {"purposes": ("store_removal",)}, {"scope": "lote-8"})
    for kwargs in refusals:
        with pytest.raises(center.StoreAuthorizationRefused):
            check(**kwargs)
    events = db.scalars(select(SecurityEvent).where(SecurityEvent.event == "store_authorization_refused")).all()
    assert len(events) == len(refusals)
    assert db.scalar(select(SecurityEvent).where(SecurityEvent.event == "store_authorization_issued"))
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    with pytest.raises(center.StoreAuthorizationRefused, match="expirada"):
        check()
    # off: nada é emitido nem conferido (comportamento anterior à Central de Segurança).
    monkeypatch.setenv("PRM_STORE_STRONG_AUTH", "off")
    get_settings.cache_clear()
    off = get_settings()
    assert center.store_authorization(db, _auth_for(db, user, reauth=False), off, purpose="store_publish", scope="x") is None
    assert center.check_store_authorization(db, off, None, actor=user.id, organization_id=user.organization_id,
                                            purposes=("store_publish",), scope="x") is True
    get_settings.cache_clear()


def test_worker_fails_closed_in_enforce_without_database(monkeypatch):
    from app.services import store_registration_authorization as authorization
    monkeypatch.setenv("PRM_STORE_STRONG_AUTH", "enforce")
    get_settings.cache_clear()

    def broken():
        raise RuntimeError("banco indisponível")
    try:
        with pytest.raises(Exception):
            authorization.check_strong({"by": str(uuid.uuid4()), "strong_auth": str(uuid.uuid4())},
                                       {"org": str(uuid.uuid4()), "batch": "b"}, "publish", broken)
        monkeypatch.setenv("PRM_STORE_STRONG_AUTH", "audit")
        get_settings.cache_clear()
        authorization.check_strong({"by": "x"}, {"org": "y", "batch": "b"}, "publish", broken)  # audit: só registra
    finally:
        get_settings.cache_clear()


def test_totp_across_the_30_second_boundary(env):
    """Código gerado no último instante de um intervalo e conferido no início do seguinte continua válido;
    cada intervalo vale uma única vez, inclusive quando o mesmo código chega dos dois lados da virada."""
    db, people, clock = env
    secret, _ = enroll(logged("vend@empresa.test"), clock)
    settings = get_settings()
    user_id = people["vend"].id
    clock.tick(120)
    boundary = (int(clock.now) // 30 + 1) * 30
    late = pyotp.TOTP(secret).at(boundary - 0.001)          # último milissegundo do intervalo S
    clock.now = boundary + 0.5                              # chega já no intervalo S+1
    assert mfa.verify_totp(db, settings, user_id, late) is True
    assert mfa.verify_totp(db, settings, user_id, late) is False                    # mesmo código: recusado
    current = pyotp.TOTP(secret).at(clock.now)
    assert mfa.verify_totp(db, settings, user_id, current) is True                  # S+1 ainda não usado
    assert mfa.verify_totp(db, settings, user_id, current) is False
    # Um código antigo (S) não volta a valer depois que S+1 foi usado, mesmo dentro da tolerância.
    clock.now = boundary + 29.9
    assert mfa.verify_totp(db, settings, user_id, late) is False
    # Dois intervalos depois o código de S está fora da janela de ±30 s.
    clock.now = boundary + 61
    assert mfa.matching_step(secret, late, 1) is None
    # Todos os deslocamentos dentro do intervalo atual e nas bordas são aceitos uma vez cada.
    for offset in (0.0, 0.001, 14.9, 29.999):
        clock.tick(30)
        at = (int(clock.now) // 30) * 30 + offset
        clock.now = at
        assert mfa.verify_totp(db, settings, user_id, pyotp.TOTP(secret).at(at)) is True, offset


def test_fase_a_flag_off_keeps_existing_2fa_and_blocks_new_activation(env, monkeypatch):
    """PRM_MFA_ENABLED=false (Fase A) só impede novas ativações; quem já tem 2FA continua precisando do código."""
    db, people, clock = env
    secret, _ = enroll(logged("vend@empresa.test"), clock)
    monkeypatch.setenv("PRM_MFA_ENABLED", "false")
    get_settings.cache_clear()
    c = client("10.0.0.90")
    assert login(c, "vend@empresa.test").json() == {"mfa_required": True, "next": "/api/v1/auth/login/2fa"}
    assert c.get("/api/v1/auth/me").status_code == 401
    clock.tick()
    assert c.post("/api/v1/auth/login/2fa", json={"code": code_for(secret, clock)}).status_code == 200
    other = logged("gestora@empresa.test")
    assert other.post("/api/v1/seguranca/2fa/iniciar", headers=csrf(other)).status_code == 403
    get_settings.cache_clear()
