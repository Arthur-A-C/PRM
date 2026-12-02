"""Radar (catálogo de fabricante) → Catálogos e Comparador: prévia, publicação somente-adicionar, idempotência,
regra de código (part number; sem código → SKU "MODELO:<modelo>") e arquivo/adaptador do Comparador. SQLite isolado, sem rede."""
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings, get_settings
from app.db import get_db_session
from app.dependencies import get_current_auth, require_module_access
from app.models import (AttributeDefinition, Brand, BrandAlias, CatalogImport, Category, Company, ImportRow, Offer, OfferAttribute,
                        OfferEnrichment, OfferObservation, OfferPrice, Organization, User)
from app.models.product_radar import RADAR_MODELS, RadarEvidence, RadarProduct, RadarSearch, RadarSource
from app.routers import product_radar
from app.services import manufacturer_catalog
from app.services.catalog_comparison.adapters import ManufacturerCatalogAdapter, discover_inputs
from app.services.security import hash_secret

import test_catalog_origin_import  # noqa: F401  (registra JSONB → JSON no SQLite de teste)

H = {"X-CSRF-Token": "csrf"}
NOW = datetime(2026, 11, 9, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def world():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for model in (Organization, User, Company, Brand, BrandAlias, Category, CatalogImport, Offer, OfferEnrichment, ImportRow,
                  OfferObservation, OfferPrice, AttributeDefinition, OfferAttribute, *RADAR_MODELS):
        model.__table__.create(engine)
    db = Session(engine, expire_on_commit=False)
    org, other = Organization(name="Org"), Organization(name="Outra"); db.add_all([org, other]); db.flush()
    manager = User(organization_id=org.id, name="Gestora", email="g@x.test", password_hash="x", role="gestor", active=True)
    seller = User(organization_id=org.id, name="Vendedor", email="v@x.test", password_hash="x", role="vendedor", active=True)
    outsider = User(organization_id=other.id, name="Fora", email="f@x.test", password_hash="x", role="gestor", active=True)
    rival = Company(organization_id=org.id, code="rival", name="Rival", company_type="concorrente", active=True)
    db.add_all([manager, seller, outsider, rival]); db.flush()
    db.add(Offer(organization_id=org.id, company_id=rival.id, external_code="SC-0042", name_raw="Revenda do mesmo código",
                 availability_state="nao_informado", source_fingerprint="x", active=True))
    source = RadarSource(organization_id=org.id, name="SinceVision", base_url="https://www.sincevision.com/", region="Global",
                         config={"catalog_adapter": "sincevision"})
    db.add(source); db.flush()
    search = RadarSearch(organization_id=org.id, created_by_id=manager.id, query_hash="h", status="completed", criteria={})
    db.add(search); db.flush()
    rows = [("SC-0042", "Sensor de contorno SC-0042", "modelo", {"Faixa": "10 mm", "Tensão": "24 V"}),
            ("0012345", "Cabo M12 0012345", "acessorio", {"Comprimento": "3 m"}),
            ("", "Família SC", "familia", {"Tipo de registro": "família"}),
            ("=CMD()", "Item com código suspeito", "modelo", {})]
    for n, (code, title, kind, specs) in enumerate(rows):
        p = RadarProduct(organization_id=org.id, canonical_key=f"k{n}", title=title, brand="SinceVision", manufacturer="SinceVision",
                         model=code or "SC", part_number=code, category="Sensores", description="desc" if n else "", source_company="SinceVision",
                         source_url=f"https://www.sincevision.com/p/{n}", specifications=specs, first_seen_at=NOW, last_seen_at=NOW)
        db.add(p); db.flush()
        db.add(RadarEvidence(organization_id=org.id, product_id=p.id, source_id=source.id, search_id=search.id, url=p.source_url,
                             source_company="SinceVision", payload={"catalog": {"record_type": kind}}, first_seen_at=NOW, last_seen_at=NOW))
    db.commit()
    app = FastAPI(); app.include_router(product_radar.router, dependencies=[Depends(require_module_access)])
    state = SimpleNamespace(user=manager)
    app.dependency_overrides[get_current_auth] = lambda: SimpleNamespace(user=state.user, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))
    app.dependency_overrides[get_db_session] = lambda: db
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None)
    yield SimpleNamespace(db=db, web=TestClient(app), state=state, org=org, manager=manager, seller=seller, outsider=outsider, rival=rival)
    db.close(); engine.dispose()


def test_preview_counts_codeless_by_model_and_flags_codes_in_other_catalogs(world):
    r = world.web.get("/api/v1/radar/manufacturers/sincevision/catalogo/previa"); assert r.status_code == 200, r.text
    p = r.json()
    assert p["counts"] == {"available": 4, "valid": 4, "duplicates_in_catalog": 0, "duplicates_other_catalogs": 1, "to_add": 4, "rejected": 0}
    # Sem part number: entra pelo nome do modelo (mesma identidade do Comparador), continua contado como "sem código".
    assert p["missing"]["sem_codigo"] == 1 and p["missing"]["sem_descricao"] == 1 and p["rejected_by_type"] == {}
    assert p["rejection_reasons"] == {} and any(x["sku"] == "MODELO:SC" for x in p["to_add_sample"])
    assert {"sku": "SC-0042", "catalogs": ["Rival"]} in p["elsewhere_sample"]
    assert not p["company"]["exists"]
    assert world.db.scalar(select(func.count()).select_from(Offer)) == 1          # prévia não grava nada
    world.state.user = world.seller
    assert world.web.get("/api/v1/radar/manufacturers/sincevision/catalogo/previa").status_code == 403
    world.state.user = world.outsider
    assert world.web.get("/api/v1/radar/manufacturers/sincevision/catalogo/previa").status_code == 404


def test_publish_adds_only_new_products_keeps_codes_and_is_idempotent(world):
    token = world.web.get("/api/v1/radar/manufacturers/sincevision/catalogo/previa").json()["preview_token"]
    assert world.web.post("/api/v1/radar/manufacturers/sincevision/catalogo/publicar", headers=H, json={"preview_token": "0" * 64}).status_code == 409
    r = world.web.post("/api/v1/radar/manufacturers/sincevision/catalogo/publicar", headers=H, json={"preview_token": token})
    assert r.status_code == 200, r.text
    done = r.json(); assert done["inserted"] == 4 and done["company"]["code"] == "fabricante-sincevision"
    company = world.db.scalar(select(Company).where(Company.code == "fabricante-sincevision"))
    assert company.company_type == "concorrente" and company.name == "SinceVision"
    offers = {o.external_code: o for o in world.db.scalars(select(Offer).where(Offer.company_id == company.id))}
    assert set(offers) == {"SC-0042", "0012345", "=CMD()", "MODELO:SC"}            # zeros à esquerda preservados
    assert not offers["MODELO:SC"].manufacturer_code                                # SKU derivado não vira part number
    assert offers["0012345"].manufacturer_code == "0012345" and offers["SC-0042"].source_url.startswith("https://")
    rival = world.db.scalar(select(Offer).where(Offer.company_id == world.rival.id))
    assert rival.name_raw == "Revenda do mesmo código"                              # outro catálogo intocado
    raw = world.db.scalar(select(ImportRow.raw_row).where(ImportRow.offer_id == offers["SC-0042"].id))
    assert raw["Nome do atributo 1"] == "Faixa" and raw["Valores do atributo 1"] == "10 mm"   # atributos chegam ao snapshot
    batch = world.db.get(CatalogImport, uuid.UUID(done["import_id"]))
    assert batch.mapping["_radar"]["adapter"] == "sincevision" and batch.mapping["_mode"] == "add_only"
    again = world.web.get("/api/v1/radar/manufacturers/sincevision/catalogo/previa").json()
    assert again["counts"]["to_add"] == 0 and again["counts"]["duplicates_in_catalog"] == 4
    assert world.web.post("/api/v1/radar/manufacturers/sincevision/catalogo/publicar", headers=H,
                          json={"preview_token": again["preview_token"]}).status_code == 409
    assert world.db.scalar(select(func.count()).select_from(Offer).where(Offer.company_id == company.id)) == 4


def test_comparator_file_is_read_by_the_manufacturer_adapter(world, tmp_path):
    content, name = manufacturer_catalog.comparator_file(world.db, world.manager, "sincevision")
    path = tmp_path / name; path.write_text(content, encoding="utf-8")
    found, unknown = discover_inputs(tmp_path)
    assert list(found) == ["sincevision"] and not unknown
    result = ManufacturerCatalogAdapter().read(path)
    # sem part number publicado: entra identificado pelo modelo (catálogo completo), sinalizado e sem código candidato
    assert result.read == 4 and len(result.variants) == 4 and not result.rejections
    uncoded = next(v for v in result.variants if v.local_key == "sincevision:modelo:SC")
    assert uncoded.flags["codigo_nao_publicado"] and uncoded.model_candidates == []
    variant = next(v for v in result.variants if v.local_key == "sincevision:0012345")
    assert variant.manufacturer == "SinceVision" and variant.manufacturer_status == "declarado" and not variant.offers
    assert {(o.raw_name, o.raw_value) for o in next(v for v in result.variants if v.local_key == "sincevision:SC-0042").observations} == {("Faixa", "10 mm"), ("Tensão", "24 V")}
    from app.services.catalog_comparison.pipeline import read_sources
    results, missing, *_ = read_sources(tmp_path, log=lambda *_: None)
    assert "sincevision" in results and set(missing) == {"portwell", "choice", "eco", "dimensional"}


def test_publication_accepts_optional_manufacturer_sources_only_when_reconciled(world, monkeypatch):
    from app.services.catalog_comparison import publication
    core = {c: {"aceitos": n, "rejeitados": 0, "lidos": n, "versao_regras": "revised-packages-2.0.0"} for c, n in
            (("choice", 1), ("portwell", 1), ("eco", 7945), ("dimensional", 77965))}
    run = SimpleNamespace(organization_id=world.org.id, status="completed", id=uuid.uuid4(), imports={},
                          counts={"fontes": {**core, "sincevision": {"lidos": 4, "aceitos": 3, "rejeitados": 0, "versao_regras": "fabricante-1.0.0"}}})
    with pytest.raises(ValueError, match="fabricante"):
        publication.publish(world.db, world.org.id, run)
    run.counts["fontes"]["sincevision"]["rejeitados"] = 1
    run.counts["fontes"]["desconhecido"] = {"lidos": 1, "aceitos": 1, "rejeitados": 0}
    with pytest.raises(ValueError, match="quatro snapshots"):
        publication.publish(world.db, world.org.id, run)
