"""Análise integral, em memória, das quatro fontes: leitura → classificação → busca nos dois sentidos → decisão →
preço → cobertura por registro → matriz família × fonte.

Não depende de banco nem de IA: o mesmo resultado alimenta a persistência (store.py), o relatório (report.py) e os testes.
Nenhuma categoria é excluída por nome e nenhuma amostra é usada: todo registro aceito recebe um estado final.
"""
from __future__ import annotations

import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from app.services.catalog_comparison import matching, quality, technical
from app.services.catalog_comparison.adapters import RULE_VERSION, LayoutError, discover_inputs
from app.services.catalog_comparison.taxonomy import Classifier, package_rules, refine_subtype
from app.services.catalog_comparison.text import plain

EXPECTED_SOURCES = ("portwell", "choice", "eco", "dimensional")
SOURCE_NAMES = {"portwell": "Portwell", "choice": "Choice", "eco": "Eco Automação", "dimensional": "Dimensional",
                "sincevision": "SinceVision", "beasensors-asia": "BEA Sensors Asia"}
# Fontes externas adicionais (catálogos de fabricantes): opcionais; as quatro acima continuam obrigatórias.
OPTIONAL_SOURCES = ("sincevision", "beasensors-asia")
TECH_ELIGIBLE = {"mesmo_item_confirmado", "alternativa_tecnica_validada"}
POSITIVE = {"mesmo_item_confirmado", "alternativa_tecnica_validada", "candidato_a_validar"}
KEEP_PER_SIDE = 5
ANALYSIS_VERSION = "comparador-catalogos-1.0.0"


@dataclass
class Analysis:
    results: dict
    missing_sources: list
    unknown_files: list
    items: dict = field(default_factory=dict)          # local_key -> Item
    pairs: list = field(default_factory=list)
    coverage: list = field(default_factory=list)
    matrix: list = field(default_factory=list)
    profiles: dict = field(default_factory=dict)
    ean_conflicts: list = field(default_factory=list)
    requirement_queue: list = field(default_factory=list)
    timings: dict = field(default_factory=dict)
    versions: dict = field(default_factory=dict)
    focus_domains: list = field(default_factory=list)
    issues: list = field(default_factory=list)
    quality: dict = field(default_factory=dict)


def read_sources(directory, *, log=print):
    found, unknown = discover_inputs(Path(directory))
    results, timings = {}, {}
    for code, (path, adapter) in sorted(found.items()):
        start = time.perf_counter()
        results[code] = adapter.read(path)
        timings[f"leitura_{code}"] = round(time.perf_counter() - start, 2)
        r = results[code]
        log(f"[leitura] {code}: {path.name} lidos={r.read} aceitos={len(r.variants)} rejeitados={len(r.rejections)} "
            f"({timings[f'leitura_{code}']} s)")
        if r.read != len(r.variants) + len(r.rejections):
            raise LayoutError(f"{code}: reconciliação falhou (lidos {r.read} ≠ aceitos {len(r.variants)} + rejeitados {len(r.rejections)})")
    missing = [code for code in EXPECTED_SOURCES if code not in results]
    return results, missing, unknown, timings, {code: path for code, (path, _) in found.items()}


def _offers(variant):
    return [{"condition": o.condition, "price": None if o.price is None else str(o.price), "price_status": o.price_status,
             "currency": o.currency, "blocks": list(o.blocks), "hidden": o.hidden, "availability": o.availability,
             "availability_raw": o.availability_raw, "stock_raw": o.stock_raw, "stock_reliable": o.stock_reliable,
             "sale_unit": o.sale_unit} for o in variant.offers]


def _own_structured(variant):
    structured = []
    for key, attr in (variant.raw.get("atributos_canonicos") or {}).items():
        text = attr.get("texto")
        if text in (None, "") or "conflit" in str(attr.get("status") or ""):
            continue
        structured.append((key, str(text), key, {"arquivo": "produtos.jsonl", "linha_jsonl": variant.flags.get("jsonl_line"),
                                                 "atributo": key, "observacao_id": attr.get("observacao_id"),
                                                 "status": attr.get("status"), "escopo": attr.get("escopo")}))
    return structured


def _external_structured(variant, aliases):
    structured = []
    for obs in variant.observations:
        if obs.state != "observado" or not obs.raw_name:
            continue
        key = obs.attribute if variant.flags.get("revised_package") else aliases.get(plain(obs.raw_name), "")
        if variant.flags.get("revised_package") and key in variant.flags.get("conflitos_atributos", []):
            continue
        structured.append((obs.raw_name, obs.raw_value, key, obs.evidence))
    return structured


def build_items(results, classifier, aliases):
    items = {}
    for code, result in results.items():
        for v in result.variants:
            if result.kind == "external" and not v.flags.get("revised_package"):
                v.domain, v.family, v.subtype, v.role, v.classification_rule = classifier.classify(v.title, v.category, code)
                v.subtype = refine_subtype(v.family, v.subtype, v.title)
                structured = _external_structured(v, aliases)
            elif result.kind == "external":
                # Preserve revised classification. Unknown namespaces stay unknown.
                structured = _external_structured(v, aliases)
            else:
                v.subtype = refine_subtype(v.family, v.subtype, v.title)
                structured = _own_structured(v)
            item = matching.Item(
                id=None, key=v.local_key, source=code, side=result.kind, title=v.title, brand=v.brand,
                manufacturer=v.manufacturer, manufacturer_status=v.manufacturer_status,
                codes=matching.code_candidates(v.title, v.model_candidates), ean=v.ean, ean_status=v.ean_status,
                family=v.family, subtype=v.subtype, role=v.role, domain=v.domain, flags=v.flags, structured=structured,
                description=v.description, offers=_offers(v))
            item.tokens = matching.tokens_of(f"{v.title} {v.brand}")
            if result.kind == "external" and v.model_candidates:
                item.flags["_refs"] = [matching.compact(m) for m in v.model_candidates if matching.compact(m)]   # mesmo dict de v.flags
            items[v.local_key] = item
    return items


def ean_conflicts(items):
    """Mesmo EAN válido em mais de uma variante: conflito registrado, nunca mesclado. Dígito inválido também é marcado."""
    groups = defaultdict(list)
    for item in items.values():
        if item.ean and item.ean_status == "valido":
            groups[item.ean].append(item)
    conflicts = []
    for ean, group in sorted(groups.items()):
        if len(group) < 2:
            continue
        keys = sorted(i.key for i in group)
        for i in group:
            i.flags["ean_conflito"] = [k for k in keys if k != i.key]
        conflicts.append({"ean": ean, "variantes": keys, "fontes": sorted({i.source for i in group}),
                          "tratamento": "conflito registrado; variantes mantidas separadas"})
    # mesma referência de fabricante em SKUs diferentes da mesma fonte (ex.: fita 10 m e 20 m com a mesma referência)
    refs = defaultdict(list)
    for item in items.values():
        if item.side == "external":
            for ref in item.flags.get("_refs", ()):
                refs[(item.source, ref)].append(item)
    for (source, ref), group in refs.items():
        if len(group) > 1:
            for i in group:
                i.flags["referencia_repetida"] = sorted(x.key for x in group if x.key != i.key)[:20]
    for item in items.values():
        item.flags.pop("_refs", None)
    return conflicts


def _excluded(item):
    return bool(item.flags.get("teste") or item.flags.get("fora_comercial"))


def analyze(directory, *, reviews=None, log=print):
    """Executa a análise completa. ``reviews``: {(chave_externa, chave_propria): (decisão, justificativa)}."""
    started = time.perf_counter()
    results, missing, unknown, timings, paths = read_sources(directory, log=log)
    analysis = Analysis(results=results, missing_sources=missing, unknown_files=unknown, timings=timings)
    if not results:
        return analysis
    package = next((paths[c] for c in ("portwell", "choice") if c in paths), None)
    rules_doc = package_rules(package) if package else None
    classifier = Classifier(rules_doc)
    aliases = {plain(k): v for k, v in ((rules_doc or {}).get("aliases") or {}).items()}
    package_profiles = {}
    if package:
        import json, zipfile
        with zipfile.ZipFile(package) as archive:
            member = next((n for n in archive.namelist() if n.endswith("perfil_comparacao.json")), None)
            package_profiles = json.loads(archive.read(member)) if member else {}

    step = time.perf_counter()
    items = build_items(results, classifier, aliases)
    analysis.items = items
    analysis.ean_conflicts = ean_conflicts(items)
    timings["classificacao"] = round(time.perf_counter() - step, 2)

    own = [i for i in items.values() if i.side == "own"]
    ext = [i for i in items.values() if i.side == "external"]
    own_active = [i for i in own if not _excluded(i)]
    ext_active = [i for i in ext if not _excluded(i)]
    own_families = {i.family for i in own_active if i.family}
    focus_domains = sorted({i.domain for i in own_active if i.domain})
    analysis.focus_domains = focus_domains

    inventory = defaultdict(Counter)
    for i in items.values():
        inventory[i.family or "__pendente__"][i.source] += 1
    families = {f: dict(c) for f, c in inventory.items() if f != "__pendente__"}
    analysis.profiles = technical.build_profile_matrix(families, package_profiles, aliases)
    analysis.versions = {"analise": ANALYSIS_VERSION, "adaptadores": RULE_VERSION, "classificacao": classifier.version,
                         "perfis": analysis.profiles["versao"], "pacote_regras": (rules_doc or {}).get("versao", ""),
                         "categorias_fabricantes": classifier.manufacturer_version}

    valid_reviews, no_equivalent = {}, {}
    for keys, review in (reviews or {}).items():
        if not isinstance(review, dict):
            continue  # legacy decisions without versioned evidence require revalidation
        if review.get("versions") != analysis.versions:
            continue
        snapshots = review.get("snapshots") or {}
        item_level = keys[1] == matching.NO_EQUIVALENT
        sources = {key.split(":", 1)[0] for key in (keys[:1] if item_level else keys)}
        if not all(code in results and snapshots.get(code) == results[code].sha256 for code in sources):
            continue
        if item_level:
            if review["decision"] == "rejeitado":   # revisão do item inteiro: nenhum item próprio equivalente
                no_equivalent[keys[0]] = review["justification"]
        else:
            valid_reviews[keys] = (review["decision"], review["justification"])
    reviews = valid_reviews
    log(f"[revisões] válidas para esta execução: pares={len(valid_reviews)} itens sem equivalente={len(no_equivalent)}")

    own_index = matching.Index(own_active)
    ext_index = matching.Index(ext_active)
    evaluator = matching.Evaluator(analysis.profiles, reviews or {})
    evaluated = {}

    def run_pair(e, o, keys, score, direction):
        pair_key = (e.key, o.key)
        if pair_key in evaluated:
            evaluated[pair_key]["retrieval"] = sorted(set(evaluated[pair_key]["retrieval"]) | keys)
            evaluated[pair_key]["directions"] = sorted(set(evaluated[pair_key]["directions"]) | {direction})
            return
        outcome = evaluator.evaluate(e, o, keys)
        evaluated[pair_key] = {"external_key": e.key, "own_key": o.key, "external_source": e.source, "own_source": o.source,
                               "family": o.family, "external_family": e.family, "retrieval": sorted(keys),
                               "directions": [direction], "score": round(score, 4), **outcome}

    step = time.perf_counter()
    for n, e in enumerate(ext_active, 1):
        hits, scores = matching.retrieve(e, own_index, own_families=own_families)
        for i, keys in hits.items():
            run_pair(e, own_index.items[i], keys, scores.get(i, 1.0), "externo_para_proprio")
        if n % 10000 == 0:
            log(f"[busca] externo→próprio {n}/{len(ext_active)} pares={len(evaluated)} ({time.perf_counter() - step:.0f} s)")
    timings["busca_externo_para_proprio"] = round(time.perf_counter() - step, 2)
    step = time.perf_counter()
    for o in own_active:
        hits, scores = matching.retrieve(o, ext_index, own_families={i.family for i in ext_active if i.family})
        for i, keys in hits.items():
            run_pair(ext_index.items[i], o, keys, scores.get(i, 1.0), "proprio_para_externo")
    timings["busca_proprio_para_externo"] = round(time.perf_counter() - step, 2)
    for (ext_key, own_key) in (reviews or {}):
        if ext_key in items and own_key in items and (ext_key, own_key) not in evaluated:
            run_pair(items[ext_key], items[own_key], {"revisao_humana"}, 1.0, "revisao")
    log(f"[busca] pares avaliados={len(evaluated)} ({timings['busca_externo_para_proprio'] + timings['busca_proprio_para_externo']:.0f} s)")

    # ranking e retenção: os KEEP_PER_SIDE melhores de cada lado (decisão, depois pontuação), mais todo par revisado
    for pair in evaluated.values():
        pair["rank_key"] = (matching.DECISION_RANK.get(pair["decision"], 0), pair["score"])
    by_ext, by_own = defaultdict(list), defaultdict(list)
    for pair in evaluated.values():
        by_ext[pair["external_key"]].append(pair)
        by_own[pair["own_key"]].append(pair)
    keep = set()
    for groups in (by_ext, by_own):
        for group in groups.values():
            group.sort(key=lambda p: p["rank_key"], reverse=True)
            for rank, pair in enumerate(group, 1):
                if rank <= KEEP_PER_SIDE or pair["source"] == "revisao":
                    keep.add((pair["external_key"], pair["own_key"]))
    for group in by_ext.values():
        for rank, pair in enumerate(group, 1):
            pair["rank"] = rank

    step = time.perf_counter()
    pairs = []
    for key in keep:
        pair = evaluated[key]
        e, o = items[pair["external_key"]], items[pair["own_key"]]
        own_units = {x.get("sale_unit") for x in o.offers if x.get("sale_unit")}
        ext_units = {x.get("sale_unit") for x in e.offers if x.get("sale_unit")}
        pair["price"] = matching.price_comparison(o.offers, e.offers, technically_eligible=pair["decision"] in TECH_ELIGIBLE,
                                                  unit_ok=not (own_units and ext_units and not own_units & ext_units))
        pair["price"]["preco_proprio_oculto"] = any(x.get("hidden") for x in o.offers)
        pair.pop("rank_key", None)
        pairs.append(pair)
    pairs.sort(key=lambda p: (p["external_key"], p["rank"]))
    analysis.pairs = pairs
    discarded = len(evaluated) - len(pairs)
    timings["precos"] = round(time.perf_counter() - step, 2)

    # cobertura: TODOS os registros aceitos (inclusive excluídos, com motivo) nos dois sentidos
    kept_by_ext, kept_by_own = defaultdict(list), defaultdict(list)
    for pair in pairs:
        kept_by_ext[pair["external_key"]].append(pair)
        kept_by_own[pair["own_key"]].append(pair)
    coverage = []
    for e in ext:
        all_pairs = by_ext.get(e.key, [])
        state, reason, counterpart = matching.external_state(e, all_pairs, own_families, set(focus_domains),
                                                             no_equivalent.get(e.key))
        coverage.append(_coverage_row(e, "externo", state, reason, counterpart, all_pairs, kept_by_ext.get(e.key, [])))
    for o in own:
        all_pairs = by_own.get(o.key, [])
        state, reason, counterpart = matching.own_state(o, all_pairs)
        coverage.append(_coverage_row(o, "proprio", state, reason, counterpart, all_pairs, kept_by_own.get(o.key, [])))
    analysis.coverage = coverage
    analysis.matrix = family_matrix(coverage)
    analysis.requirement_queue = requirement_queue(analysis.profiles, coverage, pairs)
    timings["pares_descartados_apos_ranking"] = discarded
    step = time.perf_counter()
    analysis.issues = quality.build_issues(analysis)
    analysis.quality = quality.summarize(analysis.issues, analysis)
    timings["dados_a_verificar"] = round(time.perf_counter() - step, 2)
    timings["total"] = round(time.perf_counter() - started, 2)
    return analysis


def _coverage_row(item, direction, state, reason, counterpart, all_pairs, kept):
    decisions = Counter(p["decision"] for p in all_pairs)
    excluded = state == "excluido"
    indicators = {
        "pesquisado": not excluded,
        "classificacao_pendente": not item.family,
        "com_candidato": any(p["decision"] in POSITIVE for p in all_pairs),
        "confirmado": any(p["decision"] in TECH_ELIGIBLE for p in all_pairs),
        "inconclusivo": state == "inconclusivo",
        "sem_candidato": not all_pairs and not excluded,
        "elegivel_preco": any((p.get("price") or {}).get("comparavel") for p in kept),
        "pares_avaliados": len(all_pairs),
        "decisoes": dict(decisions),
    }
    best = max(all_pairs, key=lambda p: (matching.DECISION_RANK.get(p["decision"], 0), p["score"]), default=None)
    return {"key": item.key, "direction": direction, "source": item.source, "family": item.family, "domain": item.domain,
            "state": state, "reason": reason, "by_counterpart": counterpart, "pairs": len(kept), "indicators": indicators,
            "best_pair": None if best is None else {"external_key": best["external_key"], "own_key": best["own_key"],
                                                     "decision": best["decision"], "reason": best["reason"]},
            "title": item.title}


MATRIX_COLUMNS = ("total", "classificacao_pendente", "pesquisados", "com_candidato", "confirmados", "inconclusivos",
                  "sem_candidato", "elegiveis_preco")


def family_matrix(coverage):
    cells = defaultdict(lambda: dict.fromkeys(MATRIX_COLUMNS, 0) | {"estados": Counter()})
    for row in coverage:
        cell = cells[(row["direction"], row["source"], row["family"] or "(classificação pendente)")]
        ind = row["indicators"]
        cell["total"] += 1
        cell["classificacao_pendente"] += ind["classificacao_pendente"]
        cell["pesquisados"] += ind["pesquisado"]
        cell["com_candidato"] += ind["com_candidato"]
        cell["confirmados"] += ind["confirmado"]
        cell["inconclusivos"] += ind["inconclusivo"]
        cell["sem_candidato"] += ind["sem_candidato"]
        cell["elegiveis_preco"] += ind["elegivel_preco"]
        cell["estados"][row["state"]] += 1
    return [{"direction": d, "source": s, "family": f, **{k: v for k, v in c.items() if k != "estados"}, "estados": dict(c["estados"])}
            for (d, s, f), c in sorted(cells.items())]


def requirement_queue(profiles, coverage, pairs):
    """Famílias sem regra técnica confiável (perfil pendente) ou com requisito obrigatório frequentemente ausente."""
    affected = Counter(row["family"] for row in coverage if row["family"])
    missing = defaultdict(Counter)
    for pair in pairs:
        for code in pair.get("codes") or []:
            if code.startswith("requisito_ausente:"):
                missing[pair["family"]][code.split(":", 1)[1]] += 1
    queue = []
    for family, profile in sorted(profiles["perfis"].items()):
        if profile.get("status") == "pendente" or missing.get(family):
            queue.append({"family": family, "status_perfil": profile.get("status"), "origem": profile.get("origem"),
                          "registros": affected.get(family, 0), "fontes": profile.get("fontes"),
                          "campos_sem_extrator": profile.get("campos_sem_extrator", []),
                          "requisitos_ausentes_frequentes": dict(missing.get(family, Counter()).most_common(5)),
                          "acao": "definir requisitos obrigatórios/impeditivos e homologar o perfil"
                          if profile.get("status") == "pendente" else "completar dados ou extrator dos requisitos ausentes"})
    return queue
