"""Reproducible evidence metrics. Scores are indices, never probabilities."""
from collections import Counter

VERSION = "evidence-metrics-1.0-provisional"
WEIGHTS = {"obrigatório": 4, "impeditivo": 4, "relevante": 2, "descritivo": 1}
VALIDATED = {"mesmo_item_confirmado", "alternativa_tecnica_validada"}


def pair_metrics(rows):
    weighted = [{**r, "weight": WEIGHTS.get(r["tier"], 1)} for r in rows]
    total = sum(r["weight"] for r in weighted)
    known = [r for r in weighted if r.get("match") is not None and r["result"] != "conflitante"]
    known_weight = sum(r["weight"] for r in known)
    coverage = round(100 * known_weight / total, 2) if total else None
    missing_critical = any(r["tier"] in {"obrigatório", "impeditivo"} and r.get("match") is None for r in weighted)
    conflicts = any(r["result"] == "conflitante" for r in weighted)
    # Do not display 100/100 based on one coincident attribute in a sparse profile.
    calculable = len(known) >= 2 and coverage is not None and coverage >= 50
    similarity = round(100 * sum(r["weight"] * float(r["match"]) for r in known) / known_weight, 2) if calculable else None
    evidence_weight = sum(r["weight"] for r in known if r.get("ours_evidence") and r.get("theirs_evidence"))
    confidence = round(100 * evidence_weight / total, 2) if calculable and total else None
    if confidence is not None and (missing_critical or conflicts):
        confidence = min(confidence, 49)
    return {"methodology": VERSION, "provisional": True, "probability": False,
            "technical_similarity": similarity, "evidence_confidence": confidence,
            "attribute_coverage": coverage, "missing_critical": missing_critical,
            "conflicts": conflicts, "attributes": weighted,
            "direction": "proprio_atende_requisitos_concorrente",
            "not_calculable_reason": None if calculable else "Menos de dois atributos comparáveis ou cobertura inferior a 50%"}


def coverage_metrics(coverage):
    """Six denominators; each competitor SKU counts once per own company/group."""
    result = []
    extras = sorted({r["source"] for r in coverage if r["direction"] == "externo"} - {"eco", "dimensional"})
    for competitor in ("eco", "dimensional", *extras):
        records = [r for r in coverage if r["direction"] == "externo" and r["source"] == competitor]
        if len({r["key"] for r in records}) != len(records):
            raise ValueError("Cobertura com identidades duplicadas")
        for own in ("choice", "portwell", "grupo"):
            counts = Counter()
            for r in records:
                state, decision = r["state"], r["by_counterpart"].get(own)
                if state == "excluido": bucket = "excluded"
                elif decision in VALIDATED: bucket = "validated"
                elif decision == "candidato_a_validar": bucket = "potential"
                elif not r["family"]: bucket = "classification_pending"
                elif decision in {"inconclusivo_por_dados", "revisao_por_conflito", "similaridade_parcial"}: bucket = "inconclusive"
                elif decision in {"incompativel_por_requisito", "rejeitado_em_revisao"}: bucket = "evaluated_no_match"
                else: bucket = "inconclusive"  # no retrieved candidate is not proof of a technical gap
                counts[bucket] += 1
            eligible = len(records) - counts["excluded"]
            evaluated = counts["validated"] + counts["potential"] + counts["evaluated_no_match"]
            pct = lambda n, d: round(100 * n / d, 4) if d else None
            result.append({"competitor": competitor, "own": own, "total": len(records), "eligible": eligible,
                           "evaluated": evaluated, "counts": dict(counts),
                           "validated_pct": pct(counts["validated"], eligible),
                           "potential_pct": pct(counts["potential"], eligible),
                           "evaluated_pct": pct(evaluated, eligible),
                           "validated_among_evaluated_pct": pct(counts["validated"], evaluated)})
    return result
