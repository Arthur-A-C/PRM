"""Persistência da comparação de catálogos (tabelas cmp_*).

Importação em staging com reconciliação (lidos = aceitos + rejeitados) antes de ativar; ``content_key`` (hash do arquivo +
versão das regras de leitura e classificação) torna a reimportação idempotente: o mesmo arquivo nunca duplica variantes.
Decisões humanas (cmp_reviews) ficam fora das versões importadas e prevalecem em todas as execuções seguintes.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.orm import Session

from app.models.catalog_comparison import (CmpCoverage, CmpImport, CmpIssue, CmpObservation, CmpOffer, CmpPair, CmpRejection, CmpReview,
                                           CmpRun, CmpSource, CmpVariant)
from app.services.catalog_comparison.pipeline import SOURCE_NAMES
from app.services.catalog_comparison.text import sha256_text

CHUNK = 5000
ADAPTER_NAMES = {"portwell": "OwnPackageAdapter", "choice": "OwnPackageAdapter", "eco": "EcoXlsxAdapter",
                 "dimensional": "DimensionalCsvSource", "sincevision": "ManufacturerCatalogAdapter",
                 "beasensors-asia": "ManufacturerCatalogAdapter"}


def _now():
    return datetime.now(timezone.utc)


def _bulk(db: Session, model, rows):
    for start in range(0, len(rows), CHUNK):
        db.execute(insert(model), rows[start:start + CHUNK])


def ensure_source(db: Session, organization_id, code, kind):
    source = db.scalar(select(CmpSource).where(CmpSource.organization_id == organization_id, CmpSource.code == code))
    if source is None:
        source = CmpSource(organization_id=organization_id, code=code, name=SOURCE_NAMES.get(code, code), kind=kind,
                           adapter=ADAPTER_NAMES.get(code, ""))
        db.add(source)
        db.flush()
    return source


def content_key(result, classification_version):
    return sha256_text(f"{result.sha256}|{result.rule_version}|{classification_version}")


def _json_safe(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def import_result(db: Session, organization_id, result, classification_version, *, log=print):
    """Importa (ou reaproveita) uma versão de fonte. Devolve (CmpImport, criado?, {local_key: variant_id})."""
    source = ensure_source(db, organization_id, result.source_code, result.kind)
    key = content_key(result, classification_version)
    existing = db.scalar(select(CmpImport).where(CmpImport.organization_id == organization_id, CmpImport.source_id == source.id,
                                                 CmpImport.content_key == key, CmpImport.status.in_(("active", "superseded"))))
    if existing is not None:
        if existing.status != "active":
            _activate(db, source, existing)
        ids = dict(db.execute(select(CmpVariant.local_key, CmpVariant.id).where(CmpVariant.import_id == existing.id)).all())
        log(f"[importação] {result.source_code}: arquivo e regras idênticos à versão {existing.id} — reaproveitada, nada duplicado")
        return existing, False, ids
    # tentativa anterior interrompida do MESMO conteúdo (nunca ativada): descartada antes de reimportar
    db.execute(delete(CmpImport).where(CmpImport.organization_id == organization_id, CmpImport.source_id == source.id,
                                       CmpImport.content_key == key, CmpImport.status.in_(("staging", "failed"))))
    record = CmpImport(organization_id=organization_id, source_id=source.id, file_name=result.file_name, file_sha256=result.sha256,
                       rule_version=f"{result.rule_version}|{classification_version}"[:80], content_key=key, status="staging",
                       counts={}, diagnostics=_json_safe(result.diagnostics), imported_at=_now())
    db.add(record)
    db.flush()
    variants, observations, offers, ids = [], [], [], {}
    observation_count = offer_count = 0
    for v in result.variants:
        vid = uuid.uuid4()
        ids[v.local_key] = vid
        variants.append({"id": vid, "organization_id": organization_id, "import_id": record.id, "source_code": result.source_code,
                         "local_key": v.local_key, "logical_line": v.logical_line, "title": v.title, "brand": v.brand[:200],
                         "manufacturer": (v.manufacturer or "")[:200], "manufacturer_status": v.manufacturer_status[:40],
                         "model_candidates": list(v.model_candidates), "ean": (v.ean or "")[:40], "ean_status": v.ean_status,
                         "family": v.family or "", "subtype": v.subtype or "", "role": v.role or "", "domain": v.domain or "",
                         "classification_rule": (v.classification_rule or "")[:300], "category": v.category or "", "url": v.url or "",
                         "flags": _json_safe(v.flags), "description": v.description or "", "raw": _json_safe(v.raw)})
        for o in v.observations:
            observations.append({"id": uuid.uuid4(), "variant_id": vid, "import_id": record.id, "attribute": o.attribute[:120],
                                 "raw_name": o.raw_name[:300], "raw_value": o.raw_value, "normalized": o.normalized,
                                 "unit": o.unit[:40], "scope": o.scope[:80], "state": o.state[:40], "rule": o.rule[:120],
                                 "evidence": _json_safe(o.evidence)})
        for o in v.offers:
            offers.append({"id": uuid.uuid4(), "variant_id": vid, "import_id": record.id, "condition": o.condition,
                           "price": o.price, "price_raw": o.price_raw[:60], "price_status": o.price_status, "currency": o.currency,
                           "availability": o.availability[:40], "availability_raw": o.availability_raw[:200],
                           "stock_raw": o.stock_raw[:60], "stock_reliable": o.stock_reliable, "observed_at": None,
                           "sale_unit": o.sale_unit[:60], "hidden": o.hidden, "blocks": list(o.blocks)})
        if len(variants) >= 250:
            _bulk(db, CmpVariant, variants)
            _bulk(db, CmpObservation, observations)
            _bulk(db, CmpOffer, offers)
            observation_count += len(observations)
            offer_count += len(offers)
            variants.clear(); observations.clear(); offers.clear()
    rejections = [{"id": uuid.uuid4(), "import_id": record.id, "logical_line": line, "reason": reason[:300], "raw": _json_safe(raw)}
                  for line, reason, raw in result.rejections]
    _bulk(db, CmpVariant, variants)
    _bulk(db, CmpObservation, observations)
    _bulk(db, CmpOffer, offers)
    _bulk(db, CmpRejection, rejections)
    stored = db.scalar(select(func.count()).select_from(CmpVariant).where(CmpVariant.import_id == record.id))
    rejected = db.scalar(select(func.count()).select_from(CmpRejection).where(CmpRejection.import_id == record.id))
    observation_count += len(observations)
    offer_count += len(offers)
    counts = {"lidos": result.read, "aceitos": stored, "rejeitados": rejected, "observacoes": observation_count, "ofertas": offer_count}
    record.counts = counts
    if stored != len(result.variants) or result.read != stored + rejected:
        record.status = "failed"
        record.diagnostics = {**record.diagnostics, "erro": f"reconciliação falhou: {counts}"}
        db.flush()
        raise RuntimeError(f"{result.source_code}: reconciliação falhou {counts}")
    _activate(db, source, record)
    log(f"[importação] {result.source_code}: nova versão {record.id} lidos={result.read} aceitos={stored} rejeitados={rejected} "
        f"observações={observation_count} ofertas={offer_count}")
    return record, True, ids


def _activate(db, source, record):
    db.execute(update(CmpImport).where(CmpImport.source_id == source.id, CmpImport.status == "active", CmpImport.id != record.id)
               .values(status="superseded"))
    record.status = "active"
    record.activated_at = _now()
    db.flush()


def load_reviews(db: Session, organization_id):
    rows = db.scalars(select(CmpReview).where(CmpReview.organization_id == organization_id, CmpReview.superseded.is_(False))
                      .order_by(CmpReview.created_at)).all()
    return {(r.external_key, r.own_key): {"decision": r.decision, "justification": r.justification,
             "snapshots": (r.pair_snapshot or {}).get("snapshots"),
             "versions": (r.pair_snapshot or {}).get("versions")} for r in rows}


def save_run(db: Session, organization_id, analysis, imports, key_ids, *, report_path="", duration=None):
    """Grava execução, pares e cobertura (uma linha por registro aceito, nos dois sentidos)."""
    run = CmpRun(organization_id=organization_id, status="running", rule_version=" | ".join(f"{k}={v}" for k, v in analysis.versions.items())[:120],
                 imports={code: {"import_id": str(rec.id), "arquivo": rec.file_name, "sha256": rec.file_sha256, "criada": created}
                          for code, (rec, created) in imports.items()},
                 counts={}, profiles=_json_safe(analysis.profiles), report_path=report_path)
    db.add(run)
    db.flush()
    pair_rows = []
    for p in analysis.pairs:
        pair_rows.append({"id": uuid.uuid4(), "run_id": run.id, "external_variant_id": key_ids[p["external_key"]],
                          "own_variant_id": key_ids[p["own_key"]], "external_key": p["external_key"], "own_key": p["own_key"],
                          "external_source": p["external_source"], "own_source": p["own_source"], "family": p["family"] or "",
                          "retrieval": p["retrieval"], "decision": p["decision"], "decision_source": p["source"],
                          "reason": p["reason"], "requirements": _json_safe(p["rows"]),
                          "identity": _json_safe({**p["identity"], "codigos_motivo": p.get("codes", []), "sentidos": p["directions"],
                                                  "pontuacao": p["score"], "familia_concorrente": p.get("external_family", "")}),
                          "price": _json_safe(p["price"]), "rank": p["rank"]})
    _bulk(db, CmpPair, pair_rows)
    coverage_rows = [{"id": uuid.uuid4(), "run_id": run.id, "variant_id": key_ids[c["key"]], "direction": c["direction"],
                      "source_code": c["source"], "local_key": c["key"], "family": c["family"] or "", "state": c["state"],
                      "reason": c["reason"], "by_counterpart": _json_safe(c["by_counterpart"]), "pairs": c["pairs"],
                      "indicators": _json_safe({**c["indicators"], "melhor_par": c["best_pair"], "dominio": c["domain"]})}
                     for c in analysis.coverage]
    _bulk(db, CmpCoverage, coverage_rows)
    issue_rows = [{"id": uuid.uuid4(), "run_id": run.id, "variant_id": key_ids[i["key"]], "local_key": i["key"], "side": i["side"],
                   "source_code": i["source"], "family": i["family"] or "", "code": i["code"][:120], "category": i["category"],
                   "severity": i["severity"], "label": i["label"][:300], "detail": i["detail"], "action": i["action"],
                   "evidence": _json_safe(i["evidence"])} for i in analysis.issues]
    _bulk(db, CmpIssue, issue_rows)
    run.counts = _json_safe(summary_counts(analysis))
    run.status = "completed"
    run.finished_at = _now()
    run.duration_seconds = duration if duration is None else Decimal(str(round(duration, 2)))
    db.flush()
    return run


def summary_counts(analysis):
    from collections import Counter
    states = Counter((c["direction"], c["source"], c["state"]) for c in analysis.coverage)
    decisions = Counter(p["decision"] for p in analysis.pairs)
    comparable = [p for p in analysis.pairs if p["price"].get("comparavel")]
    blocks = Counter(b for p in analysis.pairs for b in p["price"].get("bloqueios", []))
    sources = {code: {"lidos": r.read, "aceitos": len(r.variants), "rejeitados": len(r.rejections), "arquivo": r.file_name,
                      "sha256": r.sha256, "versao_regras": r.rule_version} for code, r in analysis.results.items()}
    from .metrics import coverage_metrics
    return {"coverage_metrics": coverage_metrics(analysis.coverage), "fontes": sources, "fontes_ausentes": analysis.missing_sources, "estados": [[d, s, st, n] for (d, s, st), n in sorted(states.items())],
            "decisoes": dict(decisions), "pares": len(analysis.pairs), "pares_preco_comparavel": len(comparable),
            "bloqueios_preco": dict(blocks.most_common()), "conflitos_ean": len(analysis.ean_conflicts),
            "matriz": analysis.matrix, "fila_requisitos": analysis.requirement_queue, "tempos": analysis.timings,
            "versoes": analysis.versions, "dominios_foco": analysis.focus_domains,
            "familias_proprias": sorted({i.family for i in analysis.items.values() if i.side == "own" and i.family
                                         and not (i.flags.get("teste") or i.flags.get("fora_comercial"))}),
            "registros_cobertura": len(analysis.coverage), "qualidade": _json_safe(analysis.quality)}


def latest_run(db: Session, organization_id):
    from .publication import published_run
    return published_run(db, organization_id)


def _local(moment):
    from zoneinfo import ZoneInfo
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).astimezone(ZoneInfo("America/Sao_Paulo"))


def dashboard_summary(db: Session, organization_id):
    """Agregados da última execução para os cards do Dashboard, Comparador e Catálogos (sem preços)."""
    run = latest_run(db, organization_id)
    if run is None:
        return None
    counts = run.counts or {}
    states = {}
    for direction, _source, state, n in counts.get("estados", []):
        states[(direction, state)] = states.get((direction, state), 0) + n
    fontes = {k: v.get("aceitos", 0) for k, v in (counts.get("fontes") or {}).items()}
    quality = counts.get("qualidade") or {}
    return {"run_id": str(run.id), "concluida": _local(run.finished_at).strftime("%d/%m/%Y %H:%M") if run.finished_at else "",
            "registros": counts.get("registros_cobertura", 0), "fontes": fontes,
            "proprios": fontes.get("portwell", 0) + fontes.get("choice", 0), "externos": sum(v for k, v in fontes.items() if k not in ("portwell", "choice")),
            "candidatos": (counts.get("decisoes") or {}).get("candidato_a_validar", 0),
            "inconclusivos": states.get(("externo", "inconclusivo"), 0),
            "lacunas": states.get(("externo", "possivel_lacuna_configuracao"), 0) + states.get(("externo", "possivel_lacuna_familia"), 0),
            "preco_comparavel": counts.get("pares_preco_comparavel", 0), "pendencias": quality.get("total", 0),
            "pendencias_altas": (quality.get("por_severidade") or {}).get("alta", 0),
            "principais": [t for t in quality.get("tipos", []) if t.get("severidade") in {"alta", "media"}][:5]}
