"""Revisão de segurança para exposição na internet (03/12/2026): corpo anônimo limitado antes do parse, trava
progressiva do 2FA, sessão antiga encerrada em novo login, páginas sem cache, zip bomb em .xlsx."""
import io
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.main import app
from app.models import LoginAttempt, LoginSession
from app.services import login_throttle
from app.services.xlsx_guard import check_xlsx_package
from tests.test_internet_hardening import STRONG, api_login, db  # noqa: F401  (fixture)


def test_anonymous_large_body_is_refused_before_parsing(db) -> None:
    client = TestClient(app)
    huge = b'{"email":"a@b.com","password":"' + b"x" * (2 * 1024 * 1024) + b'"}'
    response = client.post("/api/v1/auth/login", content=huge, headers={"content-type": "application/json"})
    assert response.status_code == 413
    forged = client.post("/api/v1/auth/login", content=huge, headers={"content-type": "application/json"},
                         cookies={get_settings().session_cookie_name: "token-inventado"})
    assert forged.status_code == 413
    assert api_login("10.0.0.1", "ana@empresa.com", STRONG).status_code == 200   # login normal continua


def test_logged_in_user_is_not_limited_by_the_anonymous_ceiling(db) -> None:
    client = TestClient(app, client=("10.0.0.2", 5000))
    assert client.post("/api/v1/auth/login", json={"email": "ana@empresa.com", "password": STRONG}).status_code == 200
    big = b"x" * (2 * 1024 * 1024)
    response = client.post("/api/v1/auth/logout", content=big, headers={"content-type": "application/octet-stream"})
    assert response.status_code != 413


def test_new_login_revokes_the_previous_session_of_the_same_browser(db) -> None:
    client = TestClient(app, client=("10.0.0.3", 5000))
    assert client.post("/api/v1/auth/login", json={"email": "ana@empresa.com", "password": STRONG}).status_code == 200
    assert client.post("/api/v1/auth/login", json={"email": "ana@empresa.com", "password": STRONG}).status_code == 200
    sessions = db.scalars(select(LoginSession).order_by(LoginSession.created_at)).all()
    assert len(sessions) == 2 and sessions[0].revoked_at is not None and sessions[1].revoked_at is None


def test_pages_are_not_cached_but_static_files_are() -> None:
    client = TestClient(app)
    assert client.get("/login").headers["cache-control"] == "no-store"
    assert client.get("/static/favicon.svg").headers.get("cache-control") != "no-store"


def test_slow_totp_guessing_hits_a_long_lockout(db) -> None:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    # Erros espalhados (2 por hora, abaixo do limite da janela de 15 min), sem login completo no meio.
    for i in range(settings.mfa_lockout_failures):
        db.add(LoginAttempt(attempted_at=now - timedelta(minutes=30 * (i + 1)), email="ana@empresa.com",
                            ip=f"10.2.{i}.1", outcome="failure", stage="totp"))
    db.commit()
    wait = login_throttle.mfa_retry_after(db, settings, "ana@empresa.com")
    assert wait > 20 * 3600
    # Um login completo zera a trava progressiva.
    db.add(LoginAttempt(attempted_at=now - timedelta(minutes=1), email="ana@empresa.com", ip="10.0.0.1",
                        outcome="success", stage="totp"))
    db.commit()
    assert login_throttle.mfa_retry_after(db, settings, "ana@empresa.com") == 0


def _xlsx(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_xlsx_zip_bomb_is_refused_before_openpyxl() -> None:
    bomb = _xlsx({"xl/workbook.xml": "<workbook/>", "xl/sharedStrings.xml": b"\0" * (40 * 1024 * 1024)})
    with pytest.raises(ValueError, match="compressão suspeita|descompactada"):
        check_xlsx_package(bomb)
    with pytest.raises(ValueError):
        check_xlsx_package(b"nao e zip")
    check_xlsx_package(_xlsx({"xl/workbook.xml": "<workbook/>", "xl/worksheets/sheet1.xml": "<x/>" * 100}))


def test_supplier_document_reader_refuses_xlsx_bomb(tmp_path) -> None:
    from types import SimpleNamespace

    from app.services import supplier_ai
    path = tmp_path / "bomba.xlsx"
    path.write_bytes(_xlsx({"xl/workbook.xml": "<workbook/>", "xl/sharedStrings.xml": b"\0" * (40 * 1024 * 1024)}))
    document = SimpleNamespace(id="d1", data={"original_name": "bomba.xlsx"})
    with pytest.raises(ValueError):
        supplier_ai.document_sources(path, ".xlsx", document, get_settings())
