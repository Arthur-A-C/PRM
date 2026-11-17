"""Conservative Radar-to-catalog matching; absence of a name match never proves novelty.

The official catalog keeps the *internal* SKU in ``record_key`` and usually carries the manufacturer
code only inside the title (``... 6es7545 5da00 0ab0 siemens``). Matching therefore looks for the
Radar code as a token-aligned sequence inside catalog titles, besides exact code fields.
"""
import re
from difflib import SequenceMatcher
from sqlalchemy import Integer, case, func, literal, or_, select

from app.models.refined_catalog import RefinedCatalogItem
from app.services.radar_equivalence import EQUIVALENCE_CLASS, LEVEL_RANK, LEVELS, Comparator, product_family, summary
from app.services.refined_catalog import plain
from app.services.refined_catalog_database import database_manifest, source_registry

# Product lines/families that are not orderable codes, matched against the compact upper-case value.
FAMILY_PATTERNS = tuple(re.compile(p) for p in (
    r"S7\d{3,4}",                               # SIMATIC S7-200/300/400/1200/1500
    r"ET200[A-Z]{0,3}",                         # ET 200SP / ET 200MP
    r"LOGO\d?",                                 # LOGO! 8
    r"G1[12]0[A-Z]?|V20|S1[12]0",               # SINAMICS G110/G120/V20/S120
    r"(CFW|SSW|SCW|MVW)\d{2,3}",                # WEG lines (CFW500, SSW07)
    r"POWERFLEX\d{1,3}|MICROLOGIX\d{3,4}|COMPACTLOGIX\d{0,4}|CONTROLLOGIX\d{0,4}|PANELVIEW\d{0,4}",
    r"MICROMASTER\d{3}|SIMATIC|SINAMICS|SIRIUS",
))
# Ratings and dimensions ("65X36MM", "1200A/5A", "24VCC") describe the product, they do not identify it.
NOT_A_CODE = re.compile(r"\d+(?:[.,]\d+)?(?:X\d+(?:[.,]\d+)?){1,2}(?:MM|CM|M)?|(?:\d+(?:[.,]\d+)?(?:V|VAC|VCC|VDC|VCA|KV|KVA|A|MA|W|KW|CV|HP|HZ|RPM|PSI|BAR|NM|MM|CM|M|KG)?)(?:[/-]\d+(?:[.,]\d+)?(?:V|VAC|VCC|VDC|VCA|KV|KVA|A|MA|W|KW|CV|HP|HZ|RPM|PSI|BAR|NM|MM|CM|M|KG)?)*", re.I)
# Componentes e especificações citados no título ("Core i5-1235U", "N5100", "128GB", "IP68") descrevem o produto e se
# repetem em itens de marcas diferentes: não identificam o produto (busca real 04/11: mini PC de outra marca com o
# mesmo processador virou "já cadastrado"; tablet com "128GB" virou "possível duplicidade").
COMPONENT_SPEC = re.compile(r"(?:INTEL)?(?:CORE)?I[3579]-?\d{4,5}[A-Z]{0,3}|(?:CELERON|PENTIUM|ATOM)?[NJ]\d{4}[A-Z]?|"
                            r"RYZEN\d?-?\d{4}[A-Z]{0,2}|\d+(?:[.,]\d+)?(?:GB|TB|MB)(?:RAM|SSD|HDD|EMMC|DDR\d)?|IP\d{2}K?|"
                            r"DDR\d|USB\d(?:\.\d)?", re.I)
CODE_FIELDS = ("record_key", "sku", "external_code", "part_number", "mpn", "model_claimed", "model")
STOPWORDS = frozenset(("para", "com", "sem", "tipo", "modelo", "serie", "linha", "produto", "industrial",
                       "automacao", "unidade", "peca", "novo", "nova", "original"))


def _value(item, *keys):
    for key in keys:
        value = item.get(key)
        if value not in (None, ""): return str(value)
    return ""


def _compact(value):
    return "".join(ch for ch in plain(value) if ch.isalnum())


def is_family_code(value):
    compact = _compact(value).upper()
    return bool(compact) and any(pattern.fullmatch(compact) for pattern in FAMILY_PATTERNS)


def family_in_title(code, title):
    """Family group ("ET200SP", "COMPACTLOGIX5380") formed by one or two title tokens that contain ``code``."""
    target = _compact(code).upper()
    tokens = [_compact(t).upper() for t in plain(title).split()]
    for index, token in enumerate(tokens):
        for group in (token, token + (tokens[index + 1] if index + 1 < len(tokens) else "")):
            if target and target in group and any(p.fullmatch(group) for p in FAMILY_PATTERNS):
                return group
    return ""


def identifier_strength(code, title=""):
    """'strong' | 'short' | 'family' | '' for a manufacturer-code candidate (title disambiguates families)."""
    compact = _compact(code)
    squeezed = re.sub(r"\s+", "", str(code))
    if not compact or (NOT_A_CODE.fullmatch(squeezed) and not squeezed.isdigit()): return ""
    if COMPONENT_SPEC.fullmatch(squeezed): return ""
    if is_family_code(code): return "family"
    transitions = len(re.findall(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", compact))
    if transitions and ((len(compact) >= 8) or (len(compact) >= 7 and transitions >= 2)): return "strong"
    return "family" if title and family_in_title(code, title) else "short"


def code_in_title(code, title):
    """True when the compact code equals a run of consecutive title tokens (no partial-token hits)."""
    target = _compact(code)
    if len(target) < 4: return False
    tokens = plain(title).split()
    for start in range(len(tokens)):
        acc = ""
        for token in tokens[start:]:
            acc += token
            if acc == target: return True
            if len(acc) >= len(target) or not target.startswith(acc): break
    return False


def _product_code(product):
    part, model = product.get("part_number") or "", product.get("model") or ""
    title = product.get("title") or ""
    for code in (part, model):
        strength = identifier_strength(code, title)
        if strength in {"strong", "short"}: return code, strength
    code = part or model
    return code, identifier_strength(code, title)


def _related_entry(row):
    score, exact_part, exact_model, item, textual, analysis = row
    level = "identity" if exact_part else analysis["level"]
    entry = {"item_id": item.get("item_id"), "name": _value(item, "title_original", "name", "title_search"),
             "source_id": item.get("source_id"), "score": round(score, 4), "level": level, "level_label": LEVELS[level],
             "similarity": analysis.get("similarity"), "coverage": analysis.get("coverage"),
             "profile_label": analysis.get("profile_label"), "attributes": analysis.get("attributes", []),
             "blockers": analysis.get("blockers", []), "missing": analysis.get("missing", []),
             "required_missing": analysis.get("required_missing", []), "attention": analysis.get("attention", [])}
    if exact_part:
        entry["identity"] = "Fabricante e part number coincidem (evidência forte de identidade)."
    elif exact_model:
        entry["identity"] = "Modelo ou código curto coincidem; requer conferência."
    return entry


def classify(product, candidates):
    """Identidade (fabricante + part number) primeiro; depois equivalência funcional ponderada por categoria
    (``radar_equivalence``). Semelhança de texto só ordena vizinhos: nunca, sozinha, declara equivalência."""
    code, strength = _product_code(product)
    target = _compact(code)
    model = plain(product.get("model", ""))
    brand = plain(product.get("brand") or product.get("manufacturer") or "")
    title = plain(product.get("title", ""))
    comparator = Comparator(product)
    ranked = []
    for item in candidates:
        item_codes = {_compact(item.get(key)) for key in CODE_FIELDS if item.get(key)} - {""}
        item_part = plain(_value(item, "record_key", "external_code", "part_number"))
        item_model = plain(_value(item, "model_claimed", "model"))
        item_brand = plain(_value(item, "brand_claimed", "brand"))
        item_title = plain(_value(item, "title_original", "name", "title_search"))
        item_titles = [t for t in (_value(item, "title_original", "name"), _value(item, "title_search")) if t]
        brand_matches = not brand or not item_brand or brand == item_brand
        catalog_code = _compact(item_part)
        code_visible_in_title = bool(len(catalog_code) >= 5 and not catalog_code.isdigit()
                                     and catalog_code in _compact(title))
        orderable = strength in {"strong", "short"}
        code_equal = bool(target and orderable and target in item_codes)
        code_in_catalog_title = bool(target and orderable and any(code_in_title(code, t) for t in item_titles))
        exact_part = brand_matches and (code_equal or code_visible_in_title
                                        or (code_in_catalog_title and strength == "strong"))
        exact_model = brand_matches and ((bool(model and item_model and model == item_model) and strength != "family")
                                         or (code_in_catalog_title and strength == "short"))
        textual = SequenceMatcher(None, title, item_title).ratio() if title and item_title else 0
        analysis = comparator.compare(item)
        weighted = analysis["similarity"]
        if exact_part: score = 1
        elif exact_model: score = .94
        elif analysis["level"] == "functional_equivalence": score = min(.89, weighted)
        elif weighted is not None: score = min(.77, weighted * .77)     # abaixo de qualquer equivalência funcional
        else: score = min(.5, textual * .5)                              # sem atributos comparáveis: só vizinhança
        ranked.append((score, exact_part, exact_model, item, textual, analysis))
    # Identidade > modelo > nível técnico > similaridade ponderada > cobertura; variantes do mesmo código (identidade)
    # desempatam pelo título mais próximo.
    def order(row):
        score, exact_part, exact_model, _, textual, analysis = row
        if exact_part: return (1, 0, LEVEL_RANK["identity"], textual, 0, 0)
        level = analysis.get("rank_level") or analysis["level"]
        return (0, int(exact_model), LEVEL_RANK[level], analysis["evidence"], analysis["similarity"] or 0, textual)
    ranked.sort(key=order, reverse=True)
    related = [_related_entry(row) for row in ranked[:5]]
    best = ranked[0] if ranked else None
    closest = next((row for row in ranked if row[5]["level"] in {"possible_equivalence", "technical_similarity", "incompatible",
                                                                  "same_category"}), None)
    note = summary(closest[5], _value(closest[3], "title_original", "name", "title_search")) if closest else ""
    if best and best[1]: status, reason = "registered", "Marca e código do fabricante coincidem com produto da nossa base."
    elif best and best[2]:
        status, reason = "possible_duplicate", "Código curto ou modelo coincidem; requer conferência antes de tratar como o mesmo produto."
        if best[5]["blockers"]:
            reason += " Atenção: " + " ".join(best[5]["blockers"])
    elif best and best[5]["level"] == "functional_equivalence":
        status, reason = "equivalent", summary(best[5], _value(best[3], "title_original", "name", "title_search"))
    elif strength == "family":
        status, reason = "undetermined", f"Identificado apenas pela família/linha ({code}); sem o código do fabricante não é possível afirmar novidade."
    elif strength == "short" and not brand:
        status, reason = "undetermined", "Sem marca e com código curto ou ambíguo; não é possível afirmar novidade."
    elif strength in {"strong", "short"}:
        status, reason = "potential_novelty", "Identificador forte encontrado e nenhum correspondente suficiente na nossa base."
    else: status, reason = "undetermined", "Dados insuficientes para afirmar cadastro, equivalência ou novidade."
    if note and status in {"potential_novelty", "undetermined"}:
        reason += " " + note
    # Classe de equivalência do produto (seção "Produtos equivalentes encontrados"): melhor item nosso não idêntico.
    technical = next((row for row in ranked if not row[1]), None)
    equivalence = None if (best and best[1]) or not technical else EQUIVALENCE_CLASS.get(technical[5]["level"])
    return {"status": status, "score": round(best[0] if best else 0, 4), "justification": reason, "related": related,
            "equivalence": equivalence}


def catalog_scope(db, organization_id):
    """(run_id, own source ids) of the published snapshot, cached in the session (one search = one cycle)."""
    cache = db.info.setdefault("radar_catalog_scope", {})
    if organization_id not in cache:
        manifest = database_manifest(db, organization_id)
        if not manifest:
            cache[organization_id] = None
        else:
            sources = source_registry(manifest)
            cache[organization_id] = (manifest["run_id"], [k for k, v in sources.items() if v.get("kind") == "own"])
    return cache[organization_id]


def _title_terms(product):
    words = [w for w in plain(product.get("title", "")).split() if len(w) >= 4 and not w.isdigit() and w not in STOPWORDS]
    brand = plain(product.get("brand") or product.get("manufacturer") or "")
    return list(dict.fromkeys(([brand] if len(brand) >= 3 else []) + words))[:6]


def catalog_candidates(db, organization_id, product, limit=30, family_limit=100):
    """Code hits first (bounded), then the best-ranked textual neighbours; deterministic order."""
    scope = catalog_scope(db, organization_id)
    if not scope or not scope[1]: return []
    run_id, own = scope
    base = (RefinedCatalogItem.run_id == run_id, RefinedCatalogItem.source_id.in_(own))
    rows, seen = [], set()

    def add(result):
        for item_id, payload in result:
            if item_id not in seen:
                seen.add(item_id); rows.append(payload)

    codes = sorted({_compact(product.get(k)) for k in ("part_number", "model") if product.get(k)
                    and identifier_strength(product.get(k), product.get("title") or "") in {"strong", "short"}})
    codes = [c for c in codes if len(c) >= 4]
    if codes:
        squeezed = func.replace(RefinedCatalogItem.title_search, " ", "")
        key = func.lower(RefinedCatalogItem.record_key)
        for separator in (" ", "-", ".", "/", "_"):   # portable (PostgreSQL and SQLite) code compaction
            key = func.replace(key, separator, "")
        conditions = [squeezed.contains(c, autoescape=True) for c in codes] + [key.in_(codes)]
        add(db.execute(select(RefinedCatalogItem.item_id, RefinedCatalogItem.payload).where(*base, or_(*conditions))
                       .order_by(func.length(RefinedCatalogItem.title_search), RefinedCatalogItem.item_id).limit(50)))
    terms = _title_terms(product)
    hits = sum((case((RefinedCatalogItem.title_search.contains(t, autoescape=True), 1), else_=0) for t in terms),
               literal(0, Integer))
    if terms:
        add(db.execute(select(RefinedCatalogItem.item_id, RefinedCatalogItem.payload).where(*base, hits > 0)
                       .order_by(hits.desc(), func.length(RefinedCatalogItem.title_search), RefinedCatalogItem.item_id)
                       .limit(limit)))
    # Itens da MESMA família do classificador, mesmo com título diferente (ex.: monitor 15" de outra linha), para que a
    # comparação ponderada encontre o equivalente técnico e não só o vizinho textual.
    family = product_family(product)
    if family != "unknown":
        add(db.execute(select(RefinedCatalogItem.item_id, RefinedCatalogItem.payload)
                       .where(*base, RefinedCatalogItem.family_id == family)
                       .order_by(hits.desc(), func.length(RefinedCatalogItem.title_search), RefinedCatalogItem.item_id)
                       .limit(family_limit)))
    return rows
