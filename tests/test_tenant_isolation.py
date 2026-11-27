"""Isolamento entre organizações: a organização A não lê nem altera dados da organização B trocando identificadores.

Cobre o que fica fora do banco (execuções de Digitalização em disco, pastas e exportações do servidor) e o
upload em lote sem carregar o ZIP inteiro na memória. Os módulos com banco têm testes de isolamento próprios
(test_security_center, test_product_radar, test_planner_hub, test_store_*, test_seguranca_*).
"""
import io
import json
import zipfile
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from reportlab.pdfgen import canvas

from app.dependencies import get_current_auth
from app.main import app
from app.services import access
from app.services.digitalization_storage import Tenant, approve_draft, create_draft, load_run, run_file, verify_package
from app.services.operations_overview import operations_overview
from app.services.registration_package import process_image
from app.services.security import hash_secret

ORG_A, ORG_B = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
H = {"X-CSRF-Token": "csrf"}


def _pdf():
    output = io.BytesIO()
    page = canvas.Canvas(output)
    page.drawString(30, 30, "Produto")
    page.save()
    return output.getvalue()


def _image():
    output = io.BytesIO()
    Image.new("RGB", (10, 20), "red").save(output, format="PNG")
    return process_image(output.getvalue())


def _auth(org, role="gestor"):
    return SimpleNamespace(user=SimpleNamespace(role=role, id=f"user-{org[:4]}", organization_id=org),
                           login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))


@pytest.fixture
def storage(monkeypatch, tmp_path):
    monkeypatch.setenv("PRM_PRODUCT_STORAGE_ROOT", str(tmp_path))
    return tmp_path


def test_run_of_another_organization_looks_missing(storage):
    record = create_draft("choice", "00123", "Produto", {"x": 1}, [_image()], _pdf(), organization_id=ORG_A, created_by="u")
    assert record["organization_id"] == ORG_A
    run_id = record["run_id"]
    assert load_run(run_id, Tenant(ORG_A))["sku"] == "00123"
    for call in (lambda: load_run(run_id, Tenant(ORG_B, legacy=True)),
                 lambda: run_file(run_id, "datasheet", Tenant(ORG_B)),
                 lambda: approve_draft(run_id, tenant=Tenant(ORG_B)),
                 lambda: verify_package(run_id, Tenant(ORG_B))):
        with pytest.raises(ValueError, match="não encontrada"):
            call()
    assert load_run(run_id)["status"] == "draft"  # B não aprovou nada


def test_legacy_runs_only_visible_in_single_organization_deployments(storage):
    run_id = create_draft("choice", "00123", "Produto", {"x": 1}, [_image()], _pdf())["run_id"]
    assert "organization_id" not in load_run(run_id)
    assert load_run(run_id, Tenant(ORG_A, legacy=True))["run_id"] == run_id
    with pytest.raises(ValueError):
        load_run(run_id, Tenant(ORG_A, legacy=False))
    # Ler não grava nada no registro (nenhum GET com efeito colateral).
    assert "organization_id" not in load_run(run_id)


def test_operations_overview_lists_only_own_runs(storage):
    mine = create_draft("choice", "00123", "Produto", {"x": 1}, [_image()], _pdf(), organization_id=ORG_A)["run_id"]
    theirs = create_draft("choice", "00124", "Outro", {"x": 1}, [_image()], _pdf(), organization_id=ORG_B)["run_id"]
    legacy = create_draft("choice", "00125", "Antigo", {"x": 1}, [_image()], _pdf())["run_id"]
    ids = lambda tenant: {item["run_id"] for item in operations_overview(storage, tenant)["items"]}
    assert ids(Tenant(ORG_A)) == {mine}
    assert ids(Tenant(ORG_A, legacy=True)) == {mine, legacy}
    assert ids(Tenant(ORG_B)) == {theirs}


def test_digitalization_routes_refuse_other_organization(storage, monkeypatch):
    monkeypatch.setattr(access, "run_tenant", lambda auth: Tenant(str(auth.user.organization_id)))
    monkeypatch.setattr("app.routers.digitalizacao.run_tenant", lambda auth: Tenant(str(auth.user.organization_id)))
    monkeypatch.setattr("app.routers.registration.run_tenant", lambda auth: Tenant(str(auth.user.organization_id)))
    run_id = create_draft("choice", "00123", "Produto", {"x": 1}, [_image()], _pdf(), organization_id=ORG_A)["run_id"]
    client = TestClient(app)
    try:
        app.dependency_overrides[get_current_auth] = lambda: _auth(ORG_B)
        base = f"/api/v1/digitalizacao/execucoes/{run_id}"
        for path in ("", "/datasheet", "/fotos/1", "/previas/1", "/pacote"):
            assert client.get(base + path).status_code == 404, path
        assert client.post(base + "/aprovar", headers=H, data={"acknowledge_pending": "true"}).status_code == 422
        product = {"company": "choice", "cigam_code": "00123", "sku": "00123", "technical_name": "Produto",
                   "commercial_title": "Produto"}
        assert client.post("/api/v1/digitalizacao/finalizar", headers=H,
                           data={"run_id": run_id, "product_json": json.dumps(product)}).status_code == 422
        assert client.post("/api/v1/digitalizacao/cadastro/arquivos/previa", headers=H,
                           json={"company": "choice", "sku": "00123", "run_id": run_id}).status_code == 422
        assert load_run(run_id)["status"] == "draft"
        app.dependency_overrides[get_current_auth] = lambda: _auth(ORG_A)
        assert client.get(base).status_code == 200
        assert client.post(base + "/aprovar", headers=H, data={"acknowledge_pending": "true"}).status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_server_folders_and_exports_belong_to_the_store_organization(monkeypatch):
    monkeypatch.setenv("PRM_STORE_ORGANIZATION_ID", ORG_A)
    access.require_server_data(_auth(ORG_A))
    with pytest.raises(HTTPException) as denied:
        access.require_server_data(_auth(ORG_B))
    assert denied.value.status_code == 403
    client = TestClient(app)
    try:
        app.dependency_overrides[get_current_auth] = lambda: _auth(ORG_B)
        assert client.post("/api/v1/digitalizacao/cadastro/arquivos/previa", headers=H,
                           json={"company": "choice", "sku": "00123"}).status_code == 403
        sheet = client.post("/api/v1/digitalizacao/cadastro/planilha/previa", headers=H, data={"empresa": "choice"},
                            files={"arquivo": ("skus.csv", b"sku\n00123\n", "text/csv")})
        assert sheet.status_code == 403
        assert client.get("/api/v1/imagens/pastas").status_code == 403
        assert client.post("/api/v1/imagens/previa", headers=H, json={"caminho": "/srv"}).status_code == 403
    finally:
        app.dependency_overrides.clear()
    monkeypatch.setenv("PRM_STORE_ORGANIZATION_ID", "")
    access.require_server_data(_auth(ORG_B))  # instalação de uma só organização: comportamento anterior


def test_batch_archive_is_read_from_disk_not_memory(tmp_path):
    from app.config import Settings
    from app.services.datasheet_batches import parse_archive
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("00123/foto.jpg", _image())
    spooled = tmp_path / "upload.zip"
    spooled.write_bytes(payload.getvalue())
    settings = Settings(_env_file=None, batch_upload_mib=1)
    with spooled.open("rb") as handle:
        try:
            parse_archive(handle, settings, identification="folder", company="choice")
        except ValueError as exc:  # o conteúdo mínimo pode ser recusado pelas regras do lote, nunca pelo tipo
            assert "ZIP inválido" not in str(exc) and "limite" not in str(exc)
    big = tmp_path / "big.zip"
    big.write_bytes(b"0" * (1024 * 1024 + 1))
    with big.open("rb") as handle, pytest.raises(ValueError, match="limite"):
        parse_archive(handle, settings, identification="folder")
