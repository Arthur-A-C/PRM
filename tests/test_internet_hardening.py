"""Proteções para exposição na internet: cabeçalhos, origem, documentação, limite de login, política de senha."""

import base64
import hashlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app.config import get_settings
from app.db import get_db_session
from app.main import app
from app.models import (AuthChallenge, LoginAttempt, LoginSession, Organization, RecoveryCode, SecurityEvent,
                        SecurityPolicy, StoreWriteAuthorization, User, UserMFA)
from app.services import auth as auth_service
from app.services.http_security import THEME_SCRIPT_SHA256, SameOriginMiddleware, allowed_host_list
from app.services.security import hash_password, validate_new_password, verify_password

STRONG = "frase-longa-e-segura-1"


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (Organization, User, LoginSession, LoginAttempt, UserMFA, RecoveryCode, AuthChallenge,
                  SecurityPolicy, SecurityEvent, StoreWriteAuthorization):
        model.__table__.create(engine)
    with Session(engine, expire_on_commit=False) as session:
        org = Organization(name="Testes")
        session.add(org)
        session.flush()
        for email, password in (("ana@empresa.com", STRONG), ("velha@empresa.com", "123456")):
            session.add(User(name=email, email=email, role="gestor", organization_id=org.id,
                             password_hash=hash_password(password), active=True))
        session.commit()
        app.dependency_overrides[get_db_session] = lambda: session
        yield session
        app.dependency_overrides.pop(get_db_session, None)
    engine.dispose()


def client_from(ip):
    return TestClient(app, client=(ip, 50000))


def api_login(ip, email, password):
    return client_from(ip).post("/api/v1/auth/login", json={"email": email, "password": password})


# --- cabeçalhos, CSP, documentação ---------------------------------------------------------------

def test_security_headers_on_pages_and_static() -> None:
    for path in ("/login", "/conta/senha", "/static/favicon.svg"):
        response = TestClient(app).get(path)
        assert response.status_code == 200
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert "strict-transport-security" not in response.headers  # só sob HTTPS


def test_hsts_only_over_https() -> None:
    response = TestClient(app, base_url="https://testserver").get("/login")
    assert response.headers["strict-transport-security"].startswith("max-age=")


@pytest.mark.parametrize("template", ["app/templates/base.html", "app/static/direct-comparison.html"])
def test_csp_hash_matches_inline_theme_script(template) -> None:
    html = Path(template).read_text(encoding="utf-8")
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    assert scripts, "script inline do tema não encontrado"
    for body in scripts:
        digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode()
        assert digest == THEME_SCRIPT_SHA256, f"atualize THEME_SCRIPT_SHA256 para {digest}"


def test_api_docs_are_disabled_by_default() -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        response = TestClient(app).get(path, follow_redirects=False)
        assert '"openapi"' not in response.text and "swagger" not in response.text.lower()


def test_same_origin_middleware() -> None:
    inner = Starlette(routes=[Route("/x", lambda r: PlainTextResponse("ok"), methods=["GET", "POST"])])
    client = TestClient(SameOriginMiddleware(inner, allowed_host_list("prm.empresa.com.br")))
    assert client.post("/x", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/x", headers={"Referer": "https://evil.example/page"}).status_code == 403
    assert client.post("/x", headers={"Origin": "null"}).status_code == 403
    assert client.post("/x", headers={"Origin": "https://prm.empresa.com.br"}).status_code == 200
    assert client.post("/x").status_code == 200  # sem Origin/Referer: segue para CSRF/sessão
    assert client.get("/x", headers={"Origin": "https://evil.example"}).status_code == 200


def test_same_origin_without_allowed_hosts_compares_with_host() -> None:
    # PRM_ALLOWED_HOSTS ausente não desliga a proteção: a origem precisa coincidir com o Host da requisição.
    inner = Starlette(routes=[Route("/x", lambda r: PlainTextResponse("ok"), methods=["POST"])])
    client = TestClient(SameOriginMiddleware(inner), base_url="http://prm.local:8000")
    assert client.post("/x", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/x", headers={"Origin": "null"}).status_code == 403
    assert client.post("/x", headers={"Origin": "http://prm.local:8000"}).status_code == 200
    assert client.post("/x", headers={"Referer": "http://prm.local:8000/login"}).status_code == 200
    assert client.post("/x").status_code == 200


def test_session_cookie_is_secure_by_default_in_production() -> None:
    from app.config import Settings
    assert Settings(_env_file=None, environment="production").session_cookie_secure is True
    assert Settings(_env_file=None, environment="production", session_cookie_secure=False).session_cookie_secure is False
    assert Settings(_env_file=None, environment="development").session_cookie_secure is False


def test_allowed_hosts_keep_internal_healthcheck() -> None:
    assert allowed_host_list("") == []
    assert allowed_host_list(" PRM.Empresa.com.br ,") == ["prm.empresa.com.br", "127.0.0.1", "localhost"]


# --- limite de login (no banco: vale entre processos e reinícios) ---------------------------------

def test_brute_force_blocks_the_attacker_origin_not_the_owner(db) -> None:
    for _ in range(5):
        assert api_login("10.0.0.66", "ana@empresa.com", "errada").status_code == 401
    blocked = api_login("10.0.0.66", "ana@empresa.com", STRONG)
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    # O dono, de outro IP, continua entrando (sem DoS de bloqueio de conta).
    assert api_login("10.0.0.7", "ana@empresa.com", STRONG).status_code == 200
    outcomes = db.scalars(select(LoginAttempt.outcome).order_by(LoginAttempt.attempted_at)).all()
    assert outcomes.count("failure") == 5 and "blocked" in outcomes and outcomes[-1] == "success"


def test_ip_scanning_many_accounts_is_blocked(db) -> None:
    for i in range(20):
        assert api_login("10.0.0.9", f"conta{i}@empresa.com", "errada").status_code == 401
    assert api_login("10.0.0.9", "ana@empresa.com", STRONG).status_code == 429


def test_distributed_attack_on_one_account_has_a_global_ceiling(db) -> None:
    for i in range(50):
        assert api_login(f"10.1.{i}.1", "ana@empresa.com", "errada").status_code == 401
    assert api_login("10.9.9.9", "ana@empresa.com", STRONG).status_code == 429


def test_window_expires(db) -> None:
    for _ in range(5):
        api_login("10.0.0.66", "ana@empresa.com", "errada")
    old = datetime.now(timezone.utc) - timedelta(minutes=get_settings().login_window_minutes + 1)
    for attempt in db.scalars(select(LoginAttempt)).all():
        attempt.attempted_at = old
    db.commit()
    assert api_login("10.0.0.66", "ana@empresa.com", STRONG).status_code == 200


def test_page_login_is_throttled_and_email_is_normalized(db) -> None:
    client = client_from("10.0.0.5")
    for i in range(5):
        email = "Ana@Empresa.com " if i % 2 else "ana@empresa.com"
        response = client.post("/login", data={"email": email, "password": "x"}, follow_redirects=False)
        assert response.status_code == 401
    response = client.post("/login", data={"email": "ANA@empresa.com", "password": STRONG}, follow_redirects=False)
    assert response.status_code == 429 and "Muitas tentativas" in response.text


def test_unknown_email_costs_a_password_verification(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(auth_service, "verify_password", lambda h, p: calls.append(h) or False)

    class NoUser:
        def scalar(self, *_):
            return None

    assert auth_service.authenticate(NoUser(), "ninguem@empresa.com", "qualquer") is None
    assert calls == [auth_service.DUMMY_PASSWORD_HASH]


# --- política de senha e troca -------------------------------------------------------------------

def test_new_password_policy() -> None:
    validate_new_password("cavalo-bateria-grampo", 12)
    for weak in ("curta", "aaaaaaaaaaaaaaaa", "x" * 1025):
        with pytest.raises(ValueError):
            validate_new_password(weak, 12)


def test_legacy_short_password_must_be_changed_before_any_session(db) -> None:
    client = client_from("10.0.0.8")
    response = client.post("/login", data={"email": "velha@empresa.com", "password": "123456"}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/conta/senha?motivo=politica"
    assert get_settings().session_cookie_name not in response.cookies
    assert api_login("10.0.0.8", "velha@empresa.com", "123456").status_code == 403
    assert db.scalar(select(LoginSession)) is None


def test_password_change_requires_current_password_and_revokes_sessions(db) -> None:
    assert api_login("10.0.0.2", "ana@empresa.com", STRONG).status_code == 200  # sessão aberta
    client = client_from("10.0.0.2")
    form = {"email": "ana@empresa.com", "current_password": "errada", "new_password": "outra-frase-bem-longa",
            "confirm_password": "outra-frase-bem-longa"}
    assert client.post("/conta/senha", data=form, follow_redirects=False).status_code == 401
    form["current_password"] = STRONG
    assert client.post("/conta/senha", data={**form, "confirm_password": "diferente-de-proposito"},
                       follow_redirects=False).status_code == 422
    assert client.post("/conta/senha", data={**form, "new_password": "curta", "confirm_password": "curta"},
                       follow_redirects=False).status_code == 422
    done = client.post("/conta/senha", data=form, follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"] == "/login?senha=alterada"
    user = db.scalar(select(User).where(User.email == "ana@empresa.com"))
    assert verify_password(user.password_hash, "outra-frase-bem-longa")
    assert all(s.revoked_at is not None for s in db.scalars(select(LoginSession)).all())


def test_password_change_errors_explain_the_reason_and_keep_only_the_email(db) -> None:
    client = client_from("10.0.0.4")
    form = {"email": "ana@empresa.com", "current_password": STRONG, "new_password": "outra-frase-bem-longa",
            "confirm_password": "outra-frase-bem-longa"}
    cases = (({"confirm_password": "diferente-de-proposito"}, "A confirmação não confere com a nova senha."),
             ({"new_password": STRONG, "confirm_password": STRONG}, "A nova senha precisa ser diferente da atual."),
             ({"new_password": "curta-11ch", "confirm_password": "curta-11ch"}, "A senha deve ter entre 12 e 1024"),
             ({"new_password": "a" * 13 + "b", "confirm_password": "a" * 13 + "b"}, "A senha é repetitiva demais."))
    for change, message in cases:
        page = client.post("/conta/senha", data={**form, **change}, follow_redirects=False)
        assert page.status_code == 422 and message in page.text
        assert 'value="ana@empresa.com"' in page.text and STRONG not in page.text
        assert change.get("new_password", "outra-frase-bem-longa") not in page.text
    # Campo ausente: página com mensagem, não JSON do FastAPI.
    missing = client.post("/conta/senha", data={"email": "ana@empresa.com", "current_password": STRONG,
                                                "new_password": "outra-frase-bem-longa"}, follow_redirects=False)
    assert missing.status_code == 422 and "text/html" in missing.headers["content-type"]
    assert "A confirmação não confere com a nova senha." in missing.text
    blank = client.post("/conta/senha", data={}, follow_redirects=False)
    assert blank.status_code == 422 and "Informe o e-mail e a senha atual." in blank.text
    # O e-mail devolvido é escapado.
    evil = client.post("/conta/senha", data={**form, "email": '"><script>x</script>', "current_password": "errada"},
                       follow_redirects=False)
    assert evil.status_code == 401 and "<script>x</script>" not in evil.text
    user = db.scalar(select(User).where(User.email == "ana@empresa.com"))
    assert verify_password(user.password_hash, STRONG)  # nada foi alterado


def test_failed_password_changes_count_towards_the_login_limit(db) -> None:
    client = client_from("10.0.0.3")
    form = {"email": "ana@empresa.com", "current_password": "errada", "new_password": "outra-frase-bem-longa",
            "confirm_password": "outra-frase-bem-longa"}
    for _ in range(5):
        assert client.post("/conta/senha", data=form, follow_redirects=False).status_code == 401
    assert api_login("10.0.0.3", "ana@empresa.com", STRONG).status_code == 429
