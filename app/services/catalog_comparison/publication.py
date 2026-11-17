"""Atomic publication after reconciliation. Callers commit their transaction."""
import uuid
from datetime import datetime, timezone
from sqlalchemy import select, func
from app.models import Organization
from app.models.catalog_comparison import CmpPublication, CmpRun, CmpCoverage, CmpVariant, CmpPair


def published_run(db, organization_id):
    return db.scalar(select(CmpRun).join(CmpPublication, CmpPublication.run_id == CmpRun.id)
                     .where(CmpPublication.organization_id == organization_id,
                            CmpRun.organization_id == organization_id, CmpRun.status == "completed"))


def publish(db, organization_id, run):
    if run.organization_id != organization_id or run.status != "completed":
        raise ValueError("Execução inválida para publicação")
    # Serialize pointer changes for an organization; no partial run is visible.
    db.scalar(select(Organization).where(Organization.id == organization_id).with_for_update())
    sources = (run.counts or {}).get("fontes", {})
    core = {"choice", "portwell", "eco", "dimensional"}
    from app.services.catalog_comparison.adapters import MANUFACTURER_RULES
    from app.services.catalog_comparison.pipeline import OPTIONAL_SOURCES
    extras = set(sources) - core
    if not core <= set(sources) or not extras <= set(OPTIONAL_SOURCES):
        raise ValueError("Publicação exige quatro snapshots completos")
    for code in extras:      # fabricante: lido inteiro (aceitos + rejeitados sem código = lidos), regras próprias
        info = sources[code]
        if info.get("versao_regras") != MANUFACTURER_RULES or info.get("lidos") != info.get("aceitos", 0) + info.get("rejeitados", 0):
            raise ValueError(f"Reconciliação incompleta do catálogo de fabricante: {code}")
    for code, expected in (("eco", 7945), ("dimensional", 77965)):
        if sources[code].get("aceitos") != expected or sources[code].get("rejeitados"):
            raise ValueError(f"Reconciliação revisada incompleta: {code}")
        if sources[code].get("versao_regras") != "revised-packages-2.0.0":
            raise ValueError("Concorrentes devem utilizar exclusivamente os pacotes revisados")
    total = sum(s["aceitos"] for s in sources.values())
    if db.scalar(select(func.count()).select_from(CmpCoverage).where(CmpCoverage.run_id == run.id)) != total:
        raise ValueError("Cobertura não contempla todos os produtos")
    import_ids = {uuid.UUID(v["import_id"]) for v in run.imports.values()}
    covered_ids = select(CmpCoverage.variant_id).where(CmpCoverage.run_id == run.id)
    if db.scalar(select(func.count()).select_from(CmpVariant).where(CmpVariant.id.in_(covered_ids),
            (CmpVariant.import_id.not_in(import_ids)) | (CmpVariant.organization_id != organization_id))):
        raise ValueError("Cobertura mistura snapshots ou organizações")
    pair_ids = select(CmpPair.external_variant_id).where(CmpPair.run_id == run.id).union(
        select(CmpPair.own_variant_id).where(CmpPair.run_id == run.id))
    if db.scalar(select(func.count()).select_from(CmpVariant).where(CmpVariant.id.in_(pair_ids), CmpVariant.id.not_in(covered_ids))):
        raise ValueError("Pares fora dos snapshots da análise")
    pointer = db.get(CmpPublication, organization_id)
    if pointer is None:
        pointer = CmpPublication(organization_id=organization_id, run_id=run.id)
        db.add(pointer)
    pointer.run_id = run.id
    pointer.published_at = datetime.now(timezone.utc)
    db.flush()
    return pointer
