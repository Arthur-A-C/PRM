"""Perfil de mercado do Radar: o que a organização comercializa, derivado SOMENTE do catálogo próprio publicado.

Determinístico e sem IA. Nada é inventado: marcas vêm de nomes que aparecem literalmente nos títulos, segmentos das
famílias do classificador ou das categorias reais da loja, frases de tipo do início dos títulos (antes do código).
O perfil alimenta a geração de consultas e a classificação de novidade/ranking das descobertas.
"""
import copy
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone

from sqlalchemy import select

from app.models.product_radar import RadarMarketProfile
from app.models.refined_catalog import RefinedCatalogItem
from app.services.radar_compare import catalog_scope
from app.services.radar_equivalence import (ADJACENT, PROFILES, anchor_phrase, anchor_terms, compose_query, item_family,
                                            item_features, product_family)
from app.services.radar_extract import infer_brand
from app.services.refined_catalog import plain
from app.services.refined_catalog_database import database_manifest

PROFILE_VERSION = 4
MAX_ANCHORS = 5          # arquétipos técnicos por segmento (o rodízio entre execuções percorre todos)
STRATEGIES = {"mixed": "Equivalentes e novidades", "equivalents": "Somente equivalentes", "discovery": "Somente novidades"}
EQUIVALENCE_SHARE = 0.625   # misto: 5 de 8 consultas buscam equivalentes; 3 continuam descobrindo novidades
MIN_SEGMENT_ITEMS = 3
MAX_SEGMENTS = 40
STOPWORDS = frozenset("""a o as os de da do das dos e em no na nos nas para por com sem ou um uma ate ao aos
tipo modelo kit novo nova original unidade peca pecas serie linha versao produto produtos marca para nao suporta
cor pequeno grande sim max type chaves ligar manual""".split())
# Siglas técnicas legítimas em títulos; demais palavras em CAIXA ALTA com 3+ letras costumam ser linha/marca própria.
ACRONYMS = frozenset({"PC", "PCS", "IHM", "HMI", "CLP", "PLC", "UPS", "DIN", "POE", "LED", "AC", "DC", "IO", "IP", "USB",
                      "CNC", "RFID", "NR", "CFTV", "SSD", "RAM", "CPU", "TFT", "LCD", "VESA", "ATX", "ITX", "PID", "BMS",
                      "DDR", "CAN", "VDC", "VAC", "VCC", "VCA", "RACK", "EXP", "KIT", "NAF", "HDMI", "LAN", "WIFI", "GPS",
                      "LTE", "NVME", "IOT", "PRO", "VGA", "DVI", "COM", "PNP", "NPN", "OSSD", "AWG", "PVC", "ABS", "TCP",
                      "RTU", "SSR", "EMC", "NBR", "IEC", "ATEX", "INOX", "MAX", "MINI", "DUAL", "PLUS", "SATA"})
TECH_TOKEN = re.compile(r"^(?:ip\d{2}k?|rs\d{3}|m\d{2}|cat\d[a-z]?|[a-z]{3,})$")   # ip65, rs485, m20, cat6 ou palavra
CATEGORY_SPLIT = re.compile(r"(?<!\\),\s*")
# Palavras que qualificam mas não definem o tipo de produto (não bastam para dizer que já vendemos a categoria).
GENERIC = frozenset({"industrial", "industriais", "profissional", "digital", "automacao", "eletrico", "eletrica",
                     "eletronico", "eletronica", "compacto", "compacta", "inteligente", "universal"})


def _now():
    return datetime.now(timezone.utc)


def _type_words(title):
    head = re.split(r"\s[–—-]\s|[,(;:|]", title or "", maxsplit=1)[0]
    kept = []
    letters = [w for w in re.findall(r"[A-Za-zÀ-ÿ]{3,}", title or "")]
    shouting = bool(letters) and sum(w.isupper() for w in letters) / len(letters) >= 0.6   # título todo em CAIXA ALTA
    for raw in head.split():
        if re.search(r"\d", raw):
            if not kept: continue   # código no início ("XAPR2502 BOTOEIRA 22MM…"): o tipo vem depois dele
            break
        word = raw.strip(".'\"”“")
        if not shouting and len(word) >= 3 and word.isupper() and word.upper() not in ACRONYMS:
            continue   # linha/marca própria (VISION, WEBS, KEL): não descreve o tipo de produto
        if len(word) >= 4 and any(ch.isupper() for ch in word[1:]) and not word.isupper() and word.upper() not in ACRONYMS:
            continue   # CamelCase (OneRugged, PowerEdge): nome de linha/marca
        kept.append(word)
    words = plain(" ".join(kept)).split()[:5]
    while words and words[-1] in STOPWORDS:
        words.pop()
    return words


def type_phrase(title):
    """Início descritivo do título: 'Box PC Industrial Fanless WEBS-BD12 – ...' -> 'box pc industrial fanless'."""
    words = _type_words(title)
    return " ".join(words) if len(words) >= 2 else ""


def head_words(title):
    """Núcleo do tipo de produto (até 2 palavras significativas): 'IHM MT8071IP WEG' -> ['ihm']."""
    return [w for w in _type_words(title) if w not in STOPWORDS and w not in GENERIC][:2]


def caps_names(title):
    """Palavras em CAIXA ALTA (3+ letras, sem dígitos, fora das siglas técnicas): linhas/marcas citadas no título."""
    return {plain(w) for w in re.findall(r"[A-Za-zÀ-ÿ]{3,}", title or "") if w.isupper() and w.upper() not in ACRONYMS}


def _category_paths(value):
    parts = [p.replace("\\,", ",").strip() for p in CATEGORY_SPLIT.split(value or "") if p.strip()]
    return sorted(parts, key=lambda p: p.count(">"), reverse=True)


def _segment_of(payload, families):
    family = (payload.get("classification") or {}).get("family_id") or "unknown"
    paths = _category_paths(payload.get("category_original", ""))
    if family != "unknown":
        return f"family:{family}", families.get(family, {}).get("label") or family, paths
    if paths:
        levels = [x.strip() for x in paths[0].split(">")]
        key_levels = levels[:2]
        return "cat:" + "/".join(plain(x).replace(" ", "-") for x in key_levels), key_levels[-1], paths
    return "", "", paths


def build_profile(db, organization_id):
    """Lê os itens PRÓPRIOS do snapshot publicado da organização e devolve o perfil (não grava)."""
    scope = catalog_scope(db, organization_id)
    if not scope or not scope[1]:
        return None
    run_id, own = scope
    manifest = database_manifest(db, organization_id) or {}
    families = manifest.get("families") or {}
    # Rótulos das NOSSAS lojas (fontes "own"): o buscador pode devolver páginas delas; não são concorrentes.
    registry = manifest.get("source_registry") or {}
    own_labels = sorted(({re.sub(r"[^a-z0-9]", "", plain(str(v.get(k) or ""))) for v in registry.values()
                          if v.get("kind") == "own" for k in ("name", "code")}
                         | {re.sub(r"[^a-z0-9]", "", plain(key)) for key, v in registry.items() if v.get("kind") == "own"}) - {""})
    rows = db.scalars(select(RefinedCatalogItem.payload).where(
        RefinedCatalogItem.run_id == run_id, RefinedCatalogItem.source_id.in_(own)))
    groups, global_df, total = defaultdict(list), Counter(), 0
    anchors = defaultdict(dict)   # segmento -> combinação de atributos críticos -> itens nossos com ela
    type_vocabulary = Counter()   # núcleo dos tipos de TODO o catálogo (independe do teto de segmentos)
    labels = {}
    for payload in rows:
        total += 1
        type_vocabulary.update(set(head_words(payload.get("title_original") or "")))
        key, label, paths = _segment_of(payload, families)
        title = payload.get("title_original") or payload.get("title_search") or ""
        observations = payload.get("attribute_observations") or []
        title_tokens = set(plain(title).split())
        # Características técnicas também aparecem só nos valores de atributos (ex.: "Trilho DIN", "PoE").
        attr_tokens = {w for o in observations for w in plain(str(o.get("raw_value") or "")).split()} - title_tokens
        global_df.update(title_tokens | attr_tokens)
        if key:
            labels.setdefault(key, label)
            groups[key].append((title, title_tokens, attr_tokens, paths, observations))
            family = item_family(payload)
            if family in PROFILES:
                terms = anchor_terms(family, item_features(payload, family))
                if len(terms) >= 2 or (len(terms) == 1 and family in ("hmi", "box_pc")):
                    slot = anchors[key].setdefault(terms, {"family": family, "count": 0, "phrases": Counter()})
                    slot["count"] += 1
                    phrase = type_phrase(title)
                    if phrase: slot["phrases"][phrase] += 1
    segments, brands = [], Counter()
    for key, items in groups.items():
        if len(items) < MIN_SEGMENT_ITEMS:
            continue
        phrases, df, attributes, categories, seg_brands = Counter(), Counter(), Counter(), Counter(), Counter()
        vocabulary, names, attr_df = set(), Counter(), Counter()
        for title, tokens, attr_tokens, paths, observations in items:
            attr_df.update(attr_tokens)
            names.update(caps_names(title))
            for path in paths: vocabulary.update(plain(path).split())
            phrase = type_phrase(title)
            if phrase: phrases[phrase] += 1
            df.update(tokens)
            if paths: categories[paths[0]] += 1
            brand = infer_brand(title)
            if brand: seg_brands[brand] += 1
            for obs in observations:
                label = obs.get("canonical_label") or obs.get("raw_name")
                if label and "escopo não informado" not in label: attributes[label] += 1
                vocabulary.update(plain(str(obs.get("raw_value") or "")).split())
        line_names = {n for n, c in names.items() if c >= 2}
        for name in line_names: seg_brands[name.upper()] += names[name]
        brands.update(seg_brands)
        top_phrases = [p for p, n in phrases.most_common(4) if n >= 2 or len(items) < 8][:3]
        phrase_words = {w for p in top_phrases for w in p.split()}
        modifiers = []
        # Títulos primeiro (descrevem o produto como a loja o vende); atributos só completam as vagas.
        for counter in (df, attr_df):
            for token, count in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])):   # empate: ordem alfabética (determinística)
                if len(modifiers) == 6 or count < max(2, len(items) * 0.08): break
                if token in modifiers or token in STOPWORDS or token in phrase_words or not TECH_TOKEN.match(token): continue
                if token in line_names or any(token in plain(b).split() for b in seg_brands): continue
                if token not in vocabulary: continue   # só termos que também descrevem atributos/categorias reais
                if count / max(1, global_df[token]) < 0.35: continue   # pouco distintivo do segmento
                modifiers.append(token)
        segments.append({"key": key, "label": labels[key], "count": len(items), "share": round(len(items) / max(1, total), 4),
                         "phrases": top_phrases, "modifiers": modifiers,
                         "attributes": [a for a, _ in attributes.most_common(8)],
                         "categories": [c for c, _ in categories.most_common(4)],
                         "brands": [b for b, _ in seg_brands.most_common(6)],
                         "examples": [t[:120] for t, *_ in items[:3]],
                         "anchors": anchors.get(key) or {}, "_size": len(items)})
    # Arquétipos de equivalência depois de conhecer as marcas/linhas citadas no catálogo (nunca entram nas consultas).
    banned = banned_words(brands, segments)
    for segment in segments:
        segment["anchors"] = _segment_anchors(segment.pop("anchors"), segment["phrases"], segment.pop("_size"), banned)
    segments.sort(key=lambda s: s["count"], reverse=True)
    segments = [s for s in segments if s["phrases"]][:MAX_SEGMENTS]
    return {"version": PROFILE_VERSION, "run_id": run_id, "catalog_items": total, "segments": segments,
            "brands": [b for b, _ in brands.most_common(40)], "generated_at": _now().isoformat(),
            "type_vocabulary": sorted(w for w, n in type_vocabulary.items() if n >= 2)[:3000], "own_labels": own_labels}


def banned_words(brands, segments):
    """Palavras de marcas/linhas que nunca entram nas consultas, exceto palavras de tipo de produto.

    Títulos em caixa alta fazem "MONITOR" parecer nome de linha; mas uma palavra que abre uma frase de tipo
    ("monitor industrial") ou aparece nas frases de 2+ segmentos ("rele de monitor de tensao") descreve o produto."""
    heads, spread = set(), Counter()
    for segment in segments:
        words = set()
        for phrase in segment.get("phrases") or []:
            parts = plain(phrase).split()
            if parts: heads.add(parts[0])
            words.update(parts)
        spread.update(words)
    type_words = heads | {w for w, n in spread.items() if n >= 2}
    return {plain(word) for brand in brands for word in str(brand).split()} - type_words


def _segment_anchors(found, top_phrases, size, banned=()):
    """Arquétipos técnicos mais vendidos do segmento: frase de tipo + atributos críticos (sem marca, linha, cor ou código)."""
    out, seen = [], set()
    for terms, slot in sorted(found.items(), key=lambda kv: (-kv[1]["count"], -len(kv[0]), kv[0])):
        if slot["count"] < 2 and size >= 8: continue
        phrase = (sorted(slot["phrases"].items(), key=lambda kv: (-kv[1], kv[0]))[0][0] if slot["phrases"]
                  else (top_phrases[0] if top_phrases else ""))
        phrase = anchor_phrase(phrase, banned)
        if len(phrase.split()) < 1: continue
        query = compose_query(phrase, terms)
        if query in seen or query == phrase: continue
        seen.add(query)
        out.append({"query": query, "family": slot["family"], "count": slot["count"],
                    "attributes": [{"code": code, "term": term} for code, term in terms]})
        if len(out) == MAX_ANCHORS: break
    return out


def get_profile(db, organization_id):
    return db.scalar(select(RadarMarketProfile).where(RadarMarketProfile.organization_id == organization_id))


def refresh_profile(db, organization_id, user_id=None, force=False):
    """Recria o perfil quando não existe, quando o snapshot publicado mudou ou quando ``force``; mantém exclusões."""
    current = get_profile(db, organization_id)
    scope = catalog_scope(db, organization_id)
    if current and not force and scope and current.run_id == scope[0] and current.data.get("version") == PROFILE_VERSION:
        return current
    data = build_profile(db, organization_id)
    if data is None:
        return current
    if current is None:
        current = RadarMarketProfile(organization_id=organization_id, excluded=[], query_cursor=0)
        db.add(current)
    keys = {s["key"] for s in data["segments"]}
    current.run_id, current.data, current.generated_at = data["run_id"], data, _now()
    current.excluded = [k for k in (current.excluded or []) if k in keys]
    if user_id: current.updated_by_id = user_id
    db.flush()
    return current


def active_segments(profile, selected=None):
    excluded = set(profile.excluded or [])
    segments = [s for s in (profile.data or {}).get("segments", []) if s["key"] not in excluded]
    if selected:
        segments = [s for s in segments if s["key"] in set(selected)]
    return segments


def segment_queries(segment):
    """Consultas de um segmento, da mais genérica para a mais específica; sem marcas nem códigos próprios."""
    out = []
    phrases, modifiers = segment.get("phrases") or [], segment.get("modifiers") or []
    for index, phrase in enumerate(phrases):
        out.append(phrase)
        for modifier in modifiers[:4] if index == 0 else modifiers[:1]:
            if modifier not in phrase.split():
                out.append(f"{phrase} {modifier}")
        out.append(f"{phrase} preço")
    return list(dict.fromkeys(out))


def _interleave(lists):
    sequence, depth = [], max((len(q) for _, q in lists), default=0)
    for level in range(depth):
        for key, queries in lists:
            if level < len(queries):
                sequence.append({"segment": key, **queries[level]})
    return sequence


def _rotate(sequence, cursor, count):
    if not sequence or count <= 0: return [], cursor
    start = (cursor or 0) % len(sequence)
    chosen = (sequence[start:] + sequence[:start])[:count]
    return chosen, (start + len(chosen)) % len(sequence)


def equivalence_queries(segment):
    return [{"query": a["query"], "kind": "equivalence", "anchor": {"count": a["count"], "family": a["family"],
             "attributes": [x["term"] for x in a["attributes"]]}} for a in segment.get("anchors") or []]


def generate_queries(profile, max_queries, selected=None, strategy="mixed"):
    """Plano de consultas: EQUIVALÊNCIA (arquétipos técnicos dos itens que vendemos, sem marca) e DESCOBERTA (tipos
    e características do segmento). Intercala segmentos (maiores primeiro) e gira entre execuções, com cursores
    independentes para cada tipo de consulta."""
    segments = active_segments(profile, selected)
    discovery = _interleave([(s["key"], [{"query": q, "kind": "discovery"} for q in segment_queries(s)]) for s in segments])
    equivalence = _interleave([(s["key"], equivalence_queries(s)) for s in segments])
    if strategy == "discovery" or not equivalence:
        wanted_eq = 0
    elif strategy == "equivalents" or not discovery:
        wanted_eq = max_queries
    else:
        wanted_eq = max(1, min(max_queries - 1, round(max_queries * EQUIVALENCE_SHARE)))
    data = dict(profile.data or {})
    eq_chosen, data["equivalence_cursor"] = _rotate(equivalence, data.get("equivalence_cursor", 0), min(wanted_eq, len(equivalence)))
    disc_chosen, profile.query_cursor = _rotate(discovery, profile.query_cursor, max_queries - len(eq_chosen))
    if eq_chosen: profile.data = data
    # Alterna os dois tipos para que o teto de produtos não seja consumido por um só.
    chosen, a, b = [], list(eq_chosen), list(disc_chosen)
    while a or b:
        if a: chosen.append(a.pop(0))
        if a: chosen.append(a.pop(0))
        if b: chosen.append(b.pop(0))
    return chosen[:max_queries]


def match_segment(product, profile, hint=None):
    """Segmento do nosso mercado mais aderente ao produto encontrado: (chave, aderência 0-1, categoria conhecida?)."""
    text = set(plain(" ".join(str(product.get(k) or "") for k in ("title", "category"))).split())
    head = head_words(product.get("title", ""))
    best = (None, 0.0)
    for segment in (profile.data or {}).get("segments", []):
        # Melhor frase de tipo do segmento (não a soma de todas) + rótulo curto ("IHM", "Switch", "CLP e I/O").
        scores = []
        for phrase in segment["phrases"]:
            words = set(phrase.split()) - STOPWORDS - GENERIC
            if words: scores.append(len(words & text) / len(words))
        label = set(plain(segment.get("label", "")).split()) - STOPWORDS - GENERIC
        score = max(scores, default=0.0)
        if label and (label & set(head)): score = max(score, 0.6)
        score += 0.05 * len(set(segment["modifiers"]) & text) + (0.1 if segment["key"] == hint else 0)
        if score > best[1]: best = (segment["key"], min(1.0, score))
    # Categoria conhecida = o núcleo do tipo do produto (sem qualificadores genéricos como "industrial") aparece entre
    # os tipos de TODO o nosso catálogo. Ex.: "câmera termográfica" ≠ "switch ethernet"; "inversor" é conhecido.
    vocabulary = set((profile.data or {}).get("type_vocabulary") or
                     {x for s in profile.data.get("segments", []) for p in s["phrases"] for x in p.split()})
    known = any(w in vocabulary for w in head)
    key = best[0] if best[1] >= 0.34 else None     # sem aderência mínima, nenhum segmento é atribuído
    return key, round(best[1], 3), known


# ------------------------------------------------------------------ pesquisa restrita aos segmentos escolhidos
def segment_group(segment):
    """Grupo de exibição: raiz da categoria real mais frequente do segmento na loja (ex.: "Pcs Industriais")."""
    paths = segment.get("categories") or []
    root = paths[0].split(">")[0].strip() if paths else ""
    return root or "Outros"


def segment_families(segment):
    """Famílias técnicas que o segmento representa: a da chave ("family:box_pc") e as dos arquétipos do segmento."""
    key = segment.get("key") or ""
    families = {key.split(":", 1)[1]} if key.startswith("family:") else set()
    return families | {a.get("family") for a in segment.get("anchors") or [] if a.get("family")}


def segment_options(profile):
    """Segmentos ativos do catálogo da organização para o diálogo de pesquisa (sempre do perfil real, nunca fixos)."""
    return [{"key": s["key"], "label": s["label"], "count": s["count"], "group": segment_group(s),
             "equivalence_ready": bool(s.get("anchors")), "examples": (s.get("examples") or [])[:2]}
            for s in active_segments(profile)]


def _mixed_equivalence_share(quota, has_eq, has_disc, flip):
    if quota <= 0 or not has_eq: return 0
    if not has_disc: return quota
    if quota == 1: return 1 if flip == 0 else 0          # 1 consulta: alterna equivalência/novidade entre execuções
    return min(quota - 1, math.floor(quota * EQUIVALENCE_SHARE + 0.5))


def plan_queries(profile, budget, selected, strategy="mixed"):
    """Plano de consultas SOMENTE dos segmentos escolhidos, distribuído de forma equilibrada.

    - Cotas: rodízio sobre os segmentos (ordem por tamanho, deslocada a cada execução); se o orçamento é menor que o
      número de segmentos, só os primeiros da vez recebem consulta (os demais ficam em ``uncovered``).
    - Dentro do segmento: arquétipos de equivalência e/ou consultas de tipo, com cursores próprios por segmento
      (rodízio preservado entre execuções).
    - Função pura: não grava nada (a prévia não gasta requests nem gira cursores). ``apply_plan`` confirma."""
    by_key = {seg["key"]: seg for seg in active_segments(profile)}
    chosen = sorted({k: by_key[k] for k in selected if k in by_key}.values(), key=lambda seg: (-seg["count"], seg["key"]))
    data = profile.data or {}
    cursors = copy.deepcopy(data.get("segment_cursors") or {})
    count = len(chosen)
    start = (data.get("segment_rotation") or 0) % count if count else 0
    order = chosen[start:] + chosen[:start]
    pools = {}
    for seg in chosen:
        eq = [{"segment": seg["key"], **q} for q in equivalence_queries(seg)]
        disc = [{"segment": seg["key"], "query": q, "kind": "discovery"} for q in segment_queries(seg)]
        pools[seg["key"]] = (eq, disc)
    capacity = {}
    for seg in chosen:
        eq, disc = pools[seg["key"]]
        capacity[seg["key"]] = (len(disc) if strategy == "discovery" or (strategy == "equivalents" and not eq)
                                else len(eq) if strategy == "equivalents" else len(eq) + len(disc))
    quotas = {seg["key"]: 0 for seg in chosen}
    remaining = budget
    while remaining > 0 and any(quotas[k] < capacity[k] for k in quotas):
        for seg in order:
            if remaining <= 0: break
            if quotas[seg["key"]] < capacity[seg["key"]]:
                quotas[seg["key"]] += 1; remaining -= 1
    used, per_segment, summary = set(), {}, []
    for seg in chosen:
        key, quota = seg["key"], quotas[seg["key"]]
        eq, disc = pools[key]
        state = cursors.setdefault(key, {"equivalence": 0, "discovery": 0, "flip": 0})
        fallback = strategy == "equivalents" and not eq
        if strategy == "discovery" or fallback: want_eq = 0
        elif strategy == "equivalents": want_eq = quota
        else: want_eq = _mixed_equivalence_share(quota, bool(eq), bool(disc), state.get("flip", 0))
        want_eq = max(0, min(want_eq, len(eq), quota))     # nunca mais consultas que a cota do segmento
        picked = []
        for kind, pool, want in (("equivalence", eq, want_eq), ("discovery", disc, quota - want_eq)):
            taken, cursor = [], state.get(kind, 0)
            for step in range(len(pool)):
                if len(taken) >= want: break
                item = pool[(cursor + step) % len(pool)]
                if item["query"] in used: continue
                taken.append(item); used.add(item["query"])
            if pool and want:
                state[kind] = (cursor + max(1, len(taken))) % len(pool)
            picked.append(taken)
        if strategy == "mixed" and quota == 1: state["flip"] = 1 - state.get("flip", 0)
        a, b, mixed = list(picked[0]), list(picked[1]), []
        while a or b:
            if a: mixed.append(a.pop(0))
            if a: mixed.append(a.pop(0))
            if b: mixed.append(b.pop(0))
        per_segment[key] = mixed
        summary.append({"key": key, "label": seg["label"], "count": seg["count"], "group": segment_group(seg),
                        "queries": len(mixed), "equivalence": len(picked[0]), "discovery": len(picked[1]),
                        "equivalence_ready": bool(eq), "fallback": fallback, "examples": [q["query"] for q in mixed]})
    queries, lists = [], [per_segment[seg["key"]] for seg in order]
    while any(lists):
        for items in lists:
            if items: queries.append(items.pop(0))
    rotation = (start + budget) % count if count else 0
    fingerprint = hashlib.sha256(json.dumps({"q": [(q["segment"], q["query"], q["kind"]) for q in queries],
                                             "s": sorted(quotas), "t": strategy, "b": budget},
                                            ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:24]
    return {"queries": queries, "segments": summary, "uncovered": [x["label"] for x in summary if not x["queries"]],
            "strategy": strategy, "budget": budget, "total": len(queries), "cursors": cursors, "rotation": rotation,
            "plan_id": fingerprint}


def apply_plan(profile, plan):
    """Confirma o plano: grava os cursores de rodízio por segmento (chamado só quando a pesquisa é criada)."""
    data = dict(profile.data or {})
    data["segment_cursors"], data["segment_rotation"] = plan["cursors"], plan["rotation"]
    profile.data = data


def segment_fit(product, profile, selected, hint=None):
    """O produto encontrado está dentro dos segmentos escolhidos? "in", "ambiguous" ou "out" (claramente fora).

    Fora = família técnica identificada e diferente das famílias dos segmentos escolhidos, ou aderência forte a OUTRO
    segmento do nosso catálogo. Sem evidência suficiente, o produto fica como "ambiguous" (mantido e sinalizado)."""
    segments = {seg["key"]: seg for seg in (profile.data or {}).get("segments", [])}
    chosen = [segments[k] for k in selected if k in segments]
    families = set().union(*(segment_families(seg) for seg in chosen)) if chosen else set()
    family = product_family(product)
    known = family != "unknown"
    fam_in = known and bool(families) and (family in families or any(frozenset((family, f)) in ADJACENT for f in families))
    fam_out = known and bool(families) and not fam_in
    key, adherence, _ = match_segment(product, profile, hint)
    key_in, key_out = key in set(selected), bool(key) and key not in set(selected) and adherence >= 0.6
    if fam_in or (key_in and not fam_out): return "in"
    if fam_out and not key_in: return "out"
    if key_out and not known: return "out"
    if key_out and not families: return "out"
    return "ambiguous"
