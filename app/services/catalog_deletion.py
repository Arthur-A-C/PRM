"""Safe, organization-scoped removal of one catalog import and its derived data."""

import uuid
from collections.abc import Iterable, Iterator

from sqlalchemy import delete, inspect, or_, select
from sqlalchemy.orm import Session

from app.models import (
    CatalogImport,
    CatalogMatch,
    CatalogMatchRun,
    Comparison,
    ComparisonItem,
    ImportRow,
    Offer,
    OfferObservation,
    OfferPrice,
    RefinedCatalogItem,
    RefinedCatalogRaw,
    RefinedCatalogRun,
)


def _chunks(values: Iterable[uuid.UUID], size: int = 5_000) -> Iterator[list[uuid.UUID]]:
    chunk: list[uuid.UUID] = []
    for value in values:
        chunk.append(value)
        if len(chunk) == size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def _manifest_import_ids(manifest: dict) -> set[str]:
    audit = manifest.get("audit") if isinstance(manifest, dict) else None
    identifiers = set(audit.get("import_ids", [])) if isinstance(audit, dict) else set()
    for item in manifest.get("inputs", []) if isinstance(manifest, dict) else []:
        if isinstance(item, dict) and item.get("id"):
            identifiers.add(str(item["id"]))
    return identifiers


def remove_catalog_import(
    db: Session, *, organization_id: uuid.UUID, import_id: uuid.UUID
) -> dict:
    batch = db.scalar(
        select(CatalogImport)
        .where(
            CatalogImport.id == import_id,
            CatalogImport.organization_id == organization_id,
        )
        .with_for_update()
    )
    if batch is None:
        raise LookupError("Importação não encontrada.")
    if batch.updated_count:
        raise ValueError(
            "Esta importação atualizou produtos existentes e não pode ser excluída automaticamente. "
            "Restaure uma versão anterior ou faça uma revisão manual."
        )

    offer_ids = set(
        db.scalars(
            select(ImportRow.offer_id).where(
                ImportRow.catalog_import_id == batch.id,
                ImportRow.offer_id.is_not(None),
            )
        )
    )
    if offer_ids:
        # Lock the exact offers before checking whether another import reuses them.
        for chunk in _chunks(offer_ids):
            list(db.scalars(select(Offer.id).where(Offer.id.in_(chunk)).with_for_update()))

    table_names = set(inspect(db.get_bind()).get_table_names())
    snapshot_ids: list[str] = []
    if "refined_catalog_runs" in table_names:
        runs = db.scalars(
            select(RefinedCatalogRun).where(
                RefinedCatalogRun.organization_id == organization_id
            )
        ).all()
        snapshot_ids = [
            run.id for run in runs if str(batch.id) in _manifest_import_ids(run.manifest)
        ]
        if snapshot_ids:
            db.execute(delete(RefinedCatalogItem).where(RefinedCatalogItem.run_id.in_(snapshot_ids)))
            db.execute(delete(RefinedCatalogRaw).where(RefinedCatalogRaw.run_id.in_(snapshot_ids)))
            db.execute(delete(RefinedCatalogRun).where(RefinedCatalogRun.id.in_(snapshot_ids)))

    comparison_ids: set[uuid.UUID] = set()
    if offer_ids and "comparisons" in table_names:
        for chunk in _chunks(offer_ids):
            comparison_ids.update(
                db.scalars(
                    select(Comparison.id).where(
                        Comparison.organization_id == organization_id,
                        Comparison.reference_offer_id.in_(chunk),
                    )
                )
            )
            comparison_ids.update(
                db.scalars(
                    select(ComparisonItem.comparison_id)
                    .join(Comparison, Comparison.id == ComparisonItem.comparison_id)
                    .where(
                        Comparison.organization_id == organization_id,
                        ComparisonItem.offer_id.in_(chunk),
                    )
                )
            )
        if comparison_ids:
            db.execute(
                delete(ComparisonItem).where(
                    ComparisonItem.comparison_id.in_(comparison_ids)
                )
            )
            db.execute(delete(Comparison).where(Comparison.id.in_(comparison_ids)))

    match_run_ids: set[uuid.UUID] = set()
    if offer_ids and "catalog_match_runs" in table_names:
        for chunk in _chunks(offer_ids):
            match_run_ids.update(
                db.scalars(
                    select(CatalogMatch.run_id)
                    .join(CatalogMatchRun, CatalogMatchRun.id == CatalogMatch.run_id)
                    .where(
                        CatalogMatchRun.organization_id == organization_id,
                        or_(
                            CatalogMatch.competitor_offer_id.in_(chunk),
                            CatalogMatch.own_offer_id.in_(chunk),
                        ),
                    )
                )
            )
        if match_run_ids:
            db.execute(
                delete(CatalogMatchRun).where(CatalogMatchRun.id.in_(match_run_ids))
            )

    observation_ids = select(OfferObservation.id).where(
        OfferObservation.catalog_import_id == batch.id
    )
    db.execute(
        delete(OfferPrice).where(OfferPrice.observation_id.in_(observation_ids))
    )
    db.execute(
        delete(OfferObservation).where(
            OfferObservation.catalog_import_id == batch.id
        )
    )
    filename = batch.original_filename
    db.execute(delete(ImportRow).where(ImportRow.catalog_import_id == batch.id))
    db.execute(delete(CatalogImport).where(CatalogImport.id == batch.id))
    db.flush()

    removed_offers = 0
    for chunk in _chunks(offer_ids):
        preserved = set(
            db.scalars(select(ImportRow.offer_id).where(ImportRow.offer_id.in_(chunk)))
        )
        preserved.update(
            db.scalars(
                select(OfferObservation.offer_id).where(
                    OfferObservation.offer_id.in_(chunk)
                )
            )
        )
        removable = set(chunk) - preserved
        if removable:
            result = db.execute(delete(Offer).where(Offer.id.in_(removable)))
            removed_offers += result.rowcount

    return {
        "id": str(import_id),
        "filename": filename,
        "offers_removed": removed_offers,
        "offers_preserved": len(offer_ids) - removed_offers,
        "snapshots_removed": len(snapshot_ids),
        "comparisons_removed": len(comparison_ids),
        "match_runs_removed": len(match_run_ids),
    }
