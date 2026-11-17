import hashlib
import json
import zipfile
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from app.services.catalog_comparison.revised_packages import RevisedPackageAdapter
from app.services.catalog_comparison.adapters import LayoutError
from app.services.catalog_comparison import metrics, publication, matching, store, pipeline
from app.models.catalog_comparison import CmpRun, CmpPublication, CmpReview
from test_catalog_comparison import cmp_db, sources, persist, client, confirmed


def package(tmp_path, *, duplicate=False, bad_hash=False):
    product = {"produto_id": "eco:0001", "empresa": "eco", "sku": "0001", "nome": "Sensor",
        "familia": "sensor", "atributos_canonicos": {}, "status_dados": "perfil_tecnico_pendente",
        "snapshot_sha256": "a" * 64}
    rows = [product] * (2 if duplicate else 1)
    payloads = {"produtos.jsonl": "".join(json.dumps(p) + "\n" for p in rows),
        "observacoes.jsonl": "", "ofertas.jsonl": "", "pendencias.jsonl": "", "documentos.jsonl": "",
        "INTEGRACAO_PRM.md": "Dados de teste. Não executar.",
        "contrato.json": json.dumps({"versao": "concorrentes-2.0.0", "schema_produto": {"required": list(product)}}),
        "resumo.json": json.dumps({"metricas": {"produtos": len(rows)}, "tabelas": {"produtos": len(rows)}}),
        "validacao.json": json.dumps({"registros_verificados": len(rows)})}
    manifest = {"empresa": "eco", "versao": "concorrentes-2.0.0", "arquivos": [
        {"nome": k, "tamanho_bytes": len(v.encode()), "sha256": hashlib.sha256(v.encode()).hexdigest()}
        for k, v in payloads.items()]}
    if bad_hash: manifest["arquivos"][0]["sha256"] = "0" * 64
    payloads["manifesto.json"] = json.dumps(manifest)
    path = tmp_path / "revised.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for k, v in payloads.items(): archive.writestr("eco/" + k, v)
    return path


def test_revised_preserves_sku_and_reads_single_representation(tmp_path):
    result = RevisedPackageAdapter().read(package(tmp_path))
    assert result.read == 1 and result.variants[0].local_key == "eco:0001"
    assert result.diagnostics["representacao"] == "JSONL"
    assert result.variants[0].family == "sensor"


@pytest.mark.parametrize("options", [{"duplicate": True}, {"bad_hash": True}])
def test_invalid_package_blocks_before_publication(tmp_path, options):
    with pytest.raises(LayoutError): RevisedPackageAdapter().read(package(tmp_path, **options))


def row(match=1, tier="obrigatório", result="atende"):
    return {"tier": tier, "match": match, "result": result,
            "ours_evidence": {"arquivo": "a"}, "theirs_evidence": {"arquivo": "b"}}


def test_sparse_data_cannot_score_one_hundred():
    assert metrics.pair_metrics([row()])["technical_similarity"] is None
    assert metrics.pair_metrics([])["evidence_confidence"] is None
    result = metrics.pair_metrics([row(), row(), row(None, result="nao_informado")])
    assert result["technical_similarity"] == 100 and result["evidence_confidence"] == 49
    assert result["attribute_coverage"] == 66.67 and result["probability"] is False


def test_group_union_and_inconclusives_not_hidden():
    records = [dict(key="eco:1", direction="externo", source="eco", family="sensor", state="candidato_a_validar",
        by_counterpart={"choice": "candidato_a_validar", "portwell": "candidato_a_validar", "grupo": "candidato_a_validar"}),
        dict(key="eco:2", direction="externo", source="eco", family="sensor", state="sem_candidato", by_counterpart={})]
    result = next(m for m in metrics.coverage_metrics(records) if m["competitor"] == "eco" and m["own"] == "grupo")
    assert result["total"] == 2 and result["potential_pct"] == 50
    assert result["counts"]["inconclusive"] == 1 and result["eligible"] == 2
    with pytest.raises(ValueError): metrics.coverage_metrics(records + records[:1])


@pytest.mark.parametrize("field", ["observed_at", "region", "package_quantity", "taxes_included", "freight_included", "payment_terms", "sale_unit"])
def test_incomplete_commercial_conditions_block_price(field):
    own, ext = confirmed("110"), confirmed("100", "pix")
    ext.pop(field)
    assert not matching.price_comparison([own], [ext], technically_eligible=True)["comparavel"]


def test_hidden_price_cannot_be_competitiveness():
    own = confirmed("110"); own["hidden"] = True
    assert not matching.price_comparison([own], [confirmed("100", "pix")], technically_eligible=True)["comparavel"]


def test_no_published_pointer_means_no_old_fallback(sources, cmp_db):
    run, _ = persist(cmp_db.db, cmp_db.org.id, pipeline.analyze(sources, log=lambda *_: None))
    cmp_db.db.delete(cmp_db.db.get(CmpPublication, cmp_db.org.id)); cmp_db.db.commit()
    assert store.latest_run(cmp_db.db, cmp_db.org.id) is None
    assert client(cmp_db, cmp_db.seller).get("/api/v1/comparador-catalogos/overview").status_code == 404
    with pytest.raises(ValueError, match="Reconciliação"):
        publication.publish(cmp_db.db, cmp_db.org.id, run)


def test_browser_old_run_is_rejected_instead_of_mixing(sources, cmp_db):
    analysis = pipeline.analyze(sources, log=lambda *_: None)
    first, _ = persist(cmp_db.db, cmp_db.org.id, analysis)
    second, _ = persist(cmp_db.db, cmp_db.org.id, analysis)
    response = client(cmp_db, cmp_db.seller).get("/api/v1/comparador-catalogos/coverage", params={"run_id": str(first.id)})
    assert response.status_code == 409
    assert store.latest_run(cmp_db.db, cmp_db.org.id).id == second.id


def test_other_organization_cannot_see_published_run(sources, cmp_db):
    import uuid
    persist(cmp_db.db, cmp_db.org.id, pipeline.analyze(sources, log=lambda *_: None))
    assert publication.published_run(cmp_db.db, uuid.uuid4()) is None
