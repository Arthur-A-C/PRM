"""Exportar: um conjunto por catálogo da base publicada (Portwell, Choice, SinceVision, BEA...), além do "catalogos" geral."""
from types import SimpleNamespace

import pytest

from app.services import catalog_publication, data_exports as exports

SOURCES = {"portwell": {"name": "Portwell", "kind": "own"}, "sincevision": {"name": "SinceVision", "kind": "competitor"},
           "beasensors-asia": {"name": "BEA Sensors Asia", "kind": "competitor"}, "ruim/../x": {"name": "Inválido"}}
USER = SimpleNamespace(role="gestor", organization_id="org", name="Gestor")


@pytest.fixture
def catalogs(monkeypatch):
    seen = []
    monkeypatch.setattr(exports, "catalog_sources", lambda db, user: SOURCES)
    monkeypatch.setattr(exports, "_has", lambda db, table: table in {"refined_catalog_items", "refined_catalog_runs"})
    monkeypatch.setattr(exports, "_quality_report", lambda: None)
    monkeypatch.setattr(exports, "_catalog_count", lambda db, user, options: seen.append(options["filters"]) or 7)
    monkeypatch.setattr(exports, "_catalog_rows", lambda db, user, options: iter([{"source": options["filters"]["sources"][0]}]))
    return seen


def test_each_published_catalog_is_its_own_export(catalogs):
    keys = [d.key for d in exports.available(None, USER)]
    assert {"catalogos", "catalogo-portwell", "catalogo-sincevision", "catalogo-beasensors-asia"} <= set(keys)
    assert not any("ruim" in k for k in keys)            # código estranho nunca vira nome de arquivo
    described = {d["key"]: d for d in exports.describe(None, USER)}
    assert described["catalogo-sincevision"]["label"] == "Catálogo — SinceVision"
    assert described["catalogo-sincevision"]["group"] == "Catálogos"


def test_catalog_export_is_locked_to_its_catalog(catalogs):
    request = exports.normalize_request(None, USER, {"datasets": [
        {"key": "catalogo-beasensors-asia", "filters": {"sources": ["portwell"]}}], "format": "xlsx"})
    assert request["datasets"][0]["filters"] == {}        # filtro de outra fonte não entra
    assert exports.estimate(None, USER, request) == {"counts": {"catalogo-beasensors-asia": 7}, "total": 7}
    assert catalogs == [{"sources": ["beasensors-asia"]}]
    rows = list(exports.dataset_for("catalogo-beasensors-asia", None, USER).rows(None, USER, {"filters": {"sources": ["portwell"]}}))
    assert rows == [{"source": "beasensors-asia"}]


def test_export_all_does_not_repeat_catalog_rows(catalogs):
    request = exports.normalize_request(None, USER, {"all": True, "format": "zip"})
    keys = [d["key"] for d in request["datasets"]]
    assert "catalogos" in keys and not any(k.startswith("catalogo-") for k in keys)


def test_history_label_survives_without_database():
    assert exports.dataset_for("catalogo-sincevision").label == "Catálogo — sincevision"
    assert exports.dataset_for("nao-existe") is None


def test_manufacturer_catalogs_keep_the_comparator_code():
    company = lambda code: {"code": code, "id": "dba215f9-70c1-4e6e-ae94-20a94d132c8d"}
    assert catalog_publication.source_code(company("fabricante-sincevision")) == "sincevision"
    assert catalog_publication.source_code(company("fabricante-beasensors-asia")) == "beasensors-asia"
    assert catalog_publication.source_code(company("outra")).startswith("c")
