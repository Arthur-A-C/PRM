"""Busca em duas etapas (recuperação de candidatos → comparação do par), decisão técnica, preço e cobertura.

Recuperação: códigos de modelo (iguais ou prefixo), EAN válido (só recupera; nunca confirma sozinho), família/subtipo
e famílias relacionadas com termos ponderados por IDF. Sem produto cartesiano: cada variante só é comparada com os
candidatos recuperados. Similaridade textual ordena candidatos e nunca autoriza equivalência.
"""
from __future__ import annotations

import math
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from app.services.catalog_comparison import technical
from app.services.catalog_comparison.text import compact, plain
from app.services.radar_compare import COMPONENT_SPEC, identifier_strength

TOP_K = 5
CROSS_K = 3
MIN_SCORE = 0.22
CROSS_MIN_SCORE = 0.45
STOP = frozenset("""de da do das dos e em com para por sem a o as os um uma ao na no nas nos x tipo modelo linha industrial
industriais serie preco produto original novo nova kit""".split())
RELATED = [
    {"botao_comando", "botao_emergencia", "seletor", "cabecote_botao", "dispositivo_comando", "joystick"},
    {"computador_industrial", "placa_mae_industrial", "appliance_rede"},
    {"ihm", "ihm_clp", "monitor_industrial"},
    {"clp", "ihm_clp", "modulo_io", "remota_io", "clp_seguranca"},
    {"transformador_corrente", "bobina_rogowski", "transdutor_corrente", "transdutor_rogowski"},
    {"inversor_frequencia", "drive_servo", "soft_starter", "sistema_servo"},
    {"servomotor", "sistema_servo", "motor_passo", "motor_eletrico"},
    {"sensor", "sensor_proximidade", "sensor_medicao", "sensor_seguranca"},
    {"rele_monitoramento", "monitor_isolacao", "monitor_corrente_residual", "monitor_condicoes"},
    {"rele_seguranca", "clp_seguranca", "expansao_seguranca"},
    {"chave_seguranca", "fim_curso", "chave_emergencia", "chave_desalinhamento"},
    {"gateway", "conversor_comunicacao", "servidor_serial", "modulo_comunicacao", "roteador", "modem"},
    {"sinalizador", "coluna_luminosa", "sirene", "luminaria_painel"},
    {"cabo", "cabo_potencia"}, {"fonte_alimentacao", "nobreak"}, {"medidor_energia", "analisador_energia", "modulo_medicao"},
    {"botoeira", "involucro_painel"}, {"prensa_cabo", "entrada_cabo"},
]
RELATED_OF = defaultdict(set)
for group in RELATED:
    for fam in group:
        RELATED_OF[fam] |= group - {fam}

DECISION_RANK = {"mesmo_item_confirmado": 6, "alternativa_tecnica_validada": 5, "candidato_a_validar": 4,
                 "inconclusivo_por_dados": 3, "incompativel_por_requisito": 2, "rejeitado_em_revisao": 1}
DECISION_LABELS = {"mesmo_item_confirmado": "Mesmo item confirmado", "alternativa_tecnica_validada": "Alternativa técnica validada",
                   "candidato_a_validar": "Candidato a revisar", "incompativel_por_requisito": "Incompatível por requisito",
                   "inconclusivo_por_dados": "Inconclusivo por dados faltantes", "rejeitado_em_revisao": "Rejeitado em revisão"}
DECISION_RANK.update(revisao_por_conflito=3, similaridade_parcial=3)
DECISION_LABELS.update(revisao_por_conflito="Revisão necessária por conflito", similaridade_parcial="Similaridade parcial")
CORPORATE = re.compile(r"\b(ltda|srl|s r l|inc|gmbh|co|ltd|sa|s a|ag|corp|corporation|iot|electric|eletrica|automation|automacao)\b")


@dataclass
class Item:
    id: object
    key: str
    source: str
    side: str
    title: str
    brand: str
    manufacturer: str
    manufacturer_status: str
    codes: set
    ean: str
    ean_status: str
    family: str
    subtype: str
    role: str
    domain: str
    flags: dict
    structured: list
    description: str
    offers: list
    tokens: set = field(default_factory=set)


COMPATIBLE_WITH = re.compile(r"\b(?:compat[ií]ve(?:l|is) com|para uso com|substitui[cç][aã]o (?:de|do|da)|reposi[cç][aã]o (?:para|de)|"
                             r"aplic[aá]vel (?:a|em)|serve (?:no|na|em|para))\b.*$", re.I)


MEASURE = re.compile(r"(?:\d+(?:mm2|mm|awg|cm|mts|m|vca|vcc|vac|vdc|kv|v|ma|a|kw|kva|w|cv|hp|hz|rpm|nm|kg|g|pol|pinos|vias|polos|p)?x?)+")


def code_candidates(title, models=()):
    """Códigos candidatos (compactos). Campo de modelo da fonte: aceito se tiver ao menos 4 caracteres; tokens do título:
    só identificadores fortes (letras e dígitos). Texto depois de "compatível com" descreve outro produto e é ignorado.
    Processador, capacidade, IP e USB não identificam produto (COMPONENT_SPEC do Radar)."""
    found = set()
    for value in models:
        raw = str(value or "").strip()
        key = compact(raw)
        if len(key) < 4 or COMPONENT_SPEC.fullmatch(re.sub(r"\s+", "", raw)) or (key.isdigit() and len(key) < 6):
            continue
        if not re.search(r"[a-z]", key) and not key.isdigit():
            continue
        if MEASURE.fullmatch(key):                     # "1CV", "0,75KW", "4X10MM2": grandeza, não código
            continue
        found.add(key)
    head = COMPATIBLE_WITH.sub("", title or "")
    for raw in re.findall(r"[A-Za-z0-9][A-Za-z0-9./_-]{3,}[A-Za-z0-9]", head):
        if COMPONENT_SPEC.fullmatch(raw) or MEASURE.fullmatch(compact(raw)):
            continue
        key = compact(raw)
        if len(key) >= 5 and identifier_strength(raw, head) == "strong":
            found.add(key)
    return found


def tokens_of(text):
    return {t for t in plain(text).split() if len(t) >= 3 and t not in STOP and not t.isdigit()}


def brand_key(value):
    text = CORPORATE.sub(" ", plain(value))
    return " ".join(text.split())


class Index:
    """Índice invertido de termos e códigos de UM lado (próprio ou externo), com IDF do próprio lado."""

    def __init__(self, items):
        self.items = items
        self.by_code = defaultdict(set)
        self.by_ean = defaultdict(set)
        self.by_family = defaultdict(list)
        self.postings = defaultdict(set)
        df = Counter()
        for i, item in enumerate(items):
            for code in item.codes:
                self.by_code[code].add(i)
            if item.ean and item.ean_status == "valido":
                self.by_ean[item.ean].add(i)
            self.by_family[item.family].append(i)
            df.update(item.tokens)
            for token in item.tokens:
                self.postings[token].add(i)
        n = max(1, len(items))
        self.idf = {t: math.log((n + 1) / (c + 0.5)) for t, c in df.items()}
        self.weight = [sum(self.idf.get(t, 0) for t in item.tokens) or 1.0 for item in items]
        self.codes_sorted = sorted(self.by_code)

    def code_hits(self, codes):
        """Código igual = possível identidade; prefixo comum longo = mesma linha/plataforma (nunca identidade)."""
        hits = defaultdict(set)
        for code in codes:
            for i in self.by_code.get(code, ()):
                hits[i].add("codigo_modelo")
            if len(code) < 6:
                continue
            start = bisect_left(self.codes_sorted, code)
            for other in self.codes_sorted[start:start + 40]:
                if not other.startswith(code):
                    break
                if other != code and len(code) / len(other) >= 0.6:
                    for i in self.by_code[other]:
                        hits[i].add("prefixo_modelo")
            for size in range(max(6, int(len(code) * 0.6 + 0.999)), len(code)):
                for i in self.by_code.get(code[:size], ()):
                    hits[i].add("prefixo_modelo")
        return hits

    def text_hits(self, item, families, limit, min_score, max_postings=4000):
        scores = Counter()
        allowed = None if families is None else set(families)
        for token in item.tokens:
            posting = self.postings.get(token)
            if not posting or len(posting) > max_postings:
                continue
            w = self.idf.get(token, 0)
            for i in posting:
                if allowed is None or self.items[i].family in allowed:
                    scores[i] += w
        own_w = sum(self.idf.get(t, 0) for t in item.tokens) or 1.0
        ranked = []
        for i, s in scores.items():
            score = s / math.sqrt(own_w * self.weight[i])
            if score >= min_score:
                ranked.append((score, i))
        ranked.sort(reverse=True)
        return ranked[:limit]


def retrieve(item, index, *, own_families):
    """Candidatos do outro lado, com as chaves que os recuperaram."""
    hits = defaultdict(set)
    for i, keys in index.code_hits(item.codes).items():
        hits[i] |= keys
    if item.ean and item.ean_status == "valido":
        for i in index.by_ean.get(item.ean, ()):
            hits[i].add("ean")
    scores = {}
    if item.family:
        for score, i in index.text_hits(item, [item.family], TOP_K, MIN_SCORE):
            hits[i].add("familia+termos"); scores[i] = score
        related = RELATED_OF.get(item.family, set())
        if related:
            for score, i in index.text_hits(item, related, CROSS_K, MIN_SCORE + 0.1):
                hits[i].add("familia_relacionada+termos"); scores.setdefault(i, score)
    if not item.family or item.family not in own_families:
        # família pendente ou presente só no concorrente: segunda busca entre todas as famílias antes de sugerir lacuna
        for score, i in index.text_hits(item, None, CROSS_K, CROSS_MIN_SCORE):
            hits[i].add("busca_entre_familias"); scores.setdefault(i, score)
    return hits, scores


# ------------------------------------------------------------------------------------------------------ decisão
def manufacturer_confirmed(own, ext):
    own_m = brand_key(own.manufacturer) if own.manufacturer and own.manufacturer_status not in {"", "nao_confirmado"} else ""
    ext_m = brand_key(ext.brand or ext.manufacturer)
    if own_m and ext_m and own_m == ext_m:
        return True, f"fabricante {own.manufacturer} = {ext.brand}"
    if own.manufacturer and ext.brand and (brand_key(own.manufacturer) in brand_key(ext.brand) or brand_key(ext.brand) in brand_key(own.manufacturer)):
        return False, f"marcas semelhantes ({own.manufacturer} × {ext.brand}): alias de busca, não confirmação de fabricante"
    if not own.manufacturer:
        return False, "fabricante do item próprio não confirmado no pacote"
    if not ext_m:
        return False, "marca do concorrente ausente"
    return False, f"fabricantes diferentes ou não comprovados ({own.manufacturer} × {ext.brand})"


class Evaluator:
    def __init__(self, matrix, reviews):
        self.matrix = matrix["perfis"]
        self.reviews = reviews          # {(external_key, own_key): (decisão, justificativa)}
        self.cache = {}

    def feats(self, item, family, profile):
        key = (item.key, family)
        if key not in self.cache:
            self.cache[key] = technical.features(profile=profile, subtype=item.subtype, structured=item.structured,
                                                 title=item.title, description=item.description[:3000])
            for attr in item.flags.get("conflitos_atributos", []):
                for code in technical.PACKAGE_KEY_CODES.get(attr, []):
                    self.cache[key][code] = {"value": None, "conflict": True, "source": "pacote_revisado",
                                             "evidence": {"atributo": attr, "status": "conflito_na_fonte"}}
        return self.cache[key]

    def evaluate(self, ext, own, retrieval):
        """Decisão de UM par. Devolve dict com decisão, origem (regra|revisao), motivo legível, códigos de motivo
        (agregáveis no relatório), linhas por atributo e evidências de identidade."""
        profile = self.matrix.get(own.family) or {"status": "pendente", "obrigatorios": []}
        model_match = "codigo_modelo" in retrieval
        shared = sorted(ext.codes & own.codes)
        identity = {"codigos_iguais": shared, "chaves": sorted(retrieval)}
        confirmed, manufacturer_note = manufacturer_confirmed(own, ext)
        identity["fabricante"] = manufacturer_note
        if ext.ean and own.ean and ext.ean == own.ean:
            identity["ean"] = "EAN igual (não basta para identidade)"
        if "prefixo_modelo" in retrieval and not model_match:
            identity["linha"] = "códigos com prefixo comum: mesma linha/plataforma, não a mesma configuração"
        rows, blocking, missing, different, close = [], [], [], [], []
        profiled = profile.get("status") != "pendente" and bool(profile.get("obrigatorios"))
        if profiled:
            rows, blocking, missing, different, close = technical.compare(
                profile, self.feats(ext, own.family, profile), self.feats(own, own.family, profile))
        same_family = ext.family == own.family
        related = ext.family in RELATED_OF.get(own.family, set())
        review = self.reviews.get((ext.key, own.key))
        if review:
            decision = {"mesmo_item": "mesmo_item_confirmado", "alternativa_validada": "alternativa_tecnica_validada",
                        "rejeitado": "rejeitado_em_revisao"}[review[0]]
            return {"decision": decision, "source": "revisao", "reason": f"Revisão humana: {review[1]}",
                    "codes": ["revisao_humana"], "rows": rows, "identity": identity}
        if not ext.family and not model_match:
            decision, reasons, codes = "inconclusivo_por_dados", [
                f"classificação do concorrente pendente; candidato recuperado entre famílias (nosso: {own.family})"], ["classificacao_concorrente_pendente"]
        elif not same_family and not related and not model_match:
            decision, reasons, codes = "incompativel_por_requisito", [
                f"função/família diferente: nosso {own.family or 'pendente'} × concorrente {ext.family}"], ["familia_diferente"]
        elif ext.role and own.role and ext.role != own.role and {ext.role, own.role} & {"kit", "acessorio", "componente"} and not model_match:
            decision, reasons, codes = "incompativel_por_requisito", [f"papel comercial diferente: nosso {own.role} × concorrente {ext.role}"], ["papel_diferente"]
        elif blocking or different:
            decision, reasons = "incompativel_por_requisito", blocking + different
            codes = ["requisito_divergente:" + r.split(":")[0] for r in blocking + different]
            if model_match:
                identity["conflito"] = "código de modelo igual, mas requisito diverge: possível erro de cadastro ou variante diferente"
        elif model_match and confirmed and not missing and (not ext.flags.get("revised_package") or ext.flags.get("identity_variant_verified")):
            decision, reasons, codes = "mesmo_item_confirmado", [f"código {', '.join(shared)} e {manufacturer_note}, sem conflito material"], ["codigo_e_fabricante"]
        elif model_match:
            decision, codes = "candidato_a_validar", ["codigo_sem_fabricante_confirmado"]
            reasons = [f"código de modelo igual ({', '.join(shared)}); {manufacturer_note}"] + \
                ([f"atributos a confirmar: {', '.join(missing)}"] if missing else [])
        elif not profiled:
            decision, reasons, codes = "inconclusivo_por_dados", [
                f"perfil técnico pendente para a família {own.family}: requisitos ainda não definidos"], [f"perfil_pendente:{own.family}"]
        elif missing:
            decision, reasons = "inconclusivo_por_dados", [f"requisito obrigatório ausente ou conflitante: {', '.join(missing)}"]
            codes = ["requisito_ausente:" + m for m in missing]
        elif close:
            decision, reasons, codes = "candidato_a_validar", [f"valores próximos, validar: {', '.join(close)}"], ["valores_proximos"]
        elif not same_family:
            decision, reasons, codes = "candidato_a_validar", [
                f"famílias relacionadas ({ext.family} × {own.family}); requisitos explícitos atendidos"], ["familia_relacionada"]
        elif profile.get("status") == "homologado":
            decision, reasons, codes = "alternativa_tecnica_validada", ["requisitos explícitos do perfil homologado atendidos"], ["perfil_homologado_atendido"]
        else:
            decision, reasons, codes = "candidato_a_validar", [
                "requisitos explícitos do perfil proposto atendidos; perfil ainda não homologado, validar"], ["perfil_proposto_atendido"]
        if identity.get("linha") and decision in {"incompativel_por_requisito", "candidato_a_validar"}:
            reasons.append(identity["linha"])
        if ext.flags.get("revised_package"):
            if any(row["result"] == "conflitante" for row in rows) or (model_match and (blocking or different)):
                decision = "revisao_por_conflito"
            elif ext.family != own.family and model_match:
                decision, reasons = "revisao_por_conflito", ["Código coincidente em famílias diferentes; conferir identidade e variante"]
            elif ext.role in {"acessorio", "componente", "kit"} and ext.role != own.role:
                decision, reasons = "incompativel_por_requisito", ["Papel comercial distinto; não substituir acessório por equipamento"]
        return {"decision": decision, "source": "regra", "reason": "; ".join(reasons), "codes": codes, "rows": rows, "identity": identity}


# --------------------------------------------------------------------------------------------------------- preço
CONDITION_MATCH = {"regular": ("pix", "cartao", "atual"), "promocional": ("pix", "cartao", "atual")}


def price_comparison(own_offers, ext_offers, *, technically_eligible, unit_ok=True):
    """Diferença percentual só para par tecnicamente elegível e ofertas equivalentes. Positivo = nosso preço maior."""
    blocks = []
    if not technically_eligible:
        blocks.append("par_nao_elegivel_tecnicamente")
    own = next((o for o in own_offers if o.get("condition") == "regular" and o.get("price") is not None), None)
    if own is None:
        blocks.append("preco_proprio_ausente_ou_zero")
    comparable = [o for o in ext_offers if o.get("price") is not None]
    if not comparable:
        blocks.append("preco_concorrente_ausente_ou_zero")
    if not unit_ok:
        blocks.append("unidade_ou_embalagem_divergente")
    for offer in ([own] if own else []) + comparable:
        if not offer.get("currency"):
            blocks.append("moeda_nao_confirmada")
        blocks.extend(offer.get("blocks") or [])
        if offer.get("hidden"):
            blocks.append("preco_oculto_nao_comparavel")
        for field in ("sale_unit", "package_quantity", "observed_at", "region", "payment_terms"):
            if not offer.get(field):
                blocks.append(field + "_nao_confirmado")
        for field in ("freight_included", "taxes_included"):
            if offer.get(field) is None:
                blocks.append(field + "_nao_confirmado")
    blocks = list(dict.fromkeys(blocks))
    result = {"comparavel": False, "bloqueios": blocks, "delta_pct": None, "condicoes": [o.get("condition") for o in comparable]}
    if blocks:
        return result
    ext = next((o for o in comparable if o.get("condition") in CONDITION_MATCH["regular"]), None)
    if ext is None:
        result["bloqueios"] = ["condicao_incompativel"]
        return result
    if any(own.get(k) != ext.get(k) for k in ("sale_unit", "package_quantity", "region", "payment_terms", "freight_included", "taxes_included", "observed_at")):
        result["bloqueios"] = ["condicoes_comerciais_incompativeis"]
        return result
    own_price, ext_price = Decimal(str(own["price"])), Decimal(str(ext["price"]))
    if ext_price <= 0 or own["currency"] != ext["currency"]:
        result["bloqueios"] = ["moeda_ou_denominador_invalido"]
        return result
    delta = (Decimal(100) * (own_price / ext_price - 1)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    result.update(comparavel=True, delta_pct=str(delta), condicao_concorrente=ext.get("condition"))
    return result


# ------------------------------------------------------------------------------------------------------ cobertura
def best(decisions):
    return max(decisions, key=lambda d: DECISION_RANK.get(d, 0)) if decisions else None


EXTERNAL_STATES = ("coberto_mesmo_item", "coberto_alternativa", "candidato_a_validar", "inconclusivo", "possivel_lacuna_configuracao",
                   "possivel_lacuna_familia", "sem_candidato", "classificacao_pendente", "fora_de_foco", "excluido")
OWN_STATES = ("correspondencia_confirmada", "candidato_a_validar", "inconclusivo", "somente_incompativeis",
              "sem_correspondencia_nos_arquivos", "excluido")


NO_EQUIVALENT = "*"   # own_key de uma revisão humana do ITEM externo inteiro: "nenhum item próprio equivalente"


def external_state(item, pairs, own_families, focus_domains, no_equivalent=None):
    """Estado final único de uma variante externa + resultados separados por empresa própria.
    ``no_equivalent``: justificativa de uma revisão humana que concluiu que nenhum item próprio equivale ao externo
    (prevalece sobre candidatos e inconclusivos da regra, mas não sobre um par confirmado)."""
    if item.flags.get("teste") or item.flags.get("fora_comercial"):
        return "excluido", "registro de teste/fora das conclusões comerciais (preservado no histórico)", {}
    by_company = defaultdict(list)
    for p in pairs:
        by_company[p["own_source"]].append(p["decision"])
    counterpart = {company: best(decs) for company, decs in by_company.items()}
    overall = best([p["decision"] for p in pairs])
    counterpart["grupo"] = overall
    if overall in {"mesmo_item_confirmado"}:
        return "coberto_mesmo_item", "mesmo item confirmado em catálogo próprio", counterpart
    if overall == "alternativa_tecnica_validada":
        return "coberto_alternativa", "alternativa técnica validada", counterpart
    if no_equivalent:
        state = "possivel_lacuna_configuracao" if item.family and item.family in own_families else "possivel_lacuna_familia"
        return state, f"Revisão humana: sem equivalente no catálogo próprio — {no_equivalent}", counterpart
    if overall == "candidato_a_validar":
        return "candidato_a_validar", "há candidato próprio a revisar", counterpart
    if overall in {"inconclusivo_por_dados", "revisao_por_conflito", "similaridade_parcial"}:
        reason = next((p["reason"] for p in pairs if p["decision"] == "inconclusivo_por_dados"), "")
        return "inconclusivo", reason or "dados insuficientes para decidir", counterpart
    if item.family and item.domain and item.domain not in focus_domains and item.family not in own_families:
        return "fora_de_foco", f"domínio '{item.domain}' sem nenhum produto próprio comercial; busca entre famílias " \
                               f"{'só encontrou itens incompatíveis' if pairs else 'sem candidato'} (mantido na contagem geral)", counterpart
    if overall in {"incompativel_por_requisito", "rejeitado_em_revisao"}:
        if item.family and item.family in own_families:
            return "possivel_lacuna_configuracao", "candidatos da mesma família, todos incompatíveis por requisito (investigar)", counterpart
        return "possivel_lacuna_familia", "sem item próprio compatível; candidatos de outras famílias rejeitados (investigar)", counterpart
    if not item.family:
        return "classificacao_pendente", "família não identificada por nenhuma regra e nenhum candidato por código/termos", counterpart
    if item.domain and item.domain not in focus_domains:
        return "fora_de_foco", f"domínio '{item.domain}' sem nenhum produto próprio comercial (mantido na contagem geral)", counterpart
    if item.family not in own_families:
        return "possivel_lacuna_familia", f"família '{item.family}' ausente no catálogo próprio; busca entre famílias sem candidato (investigar, não é lacuna confirmada)", counterpart
    return "sem_candidato", "família presente no catálogo próprio, mas nenhum candidato recuperado por código ou termos (investigar)", counterpart


def own_state(item, pairs):
    if item.flags.get("teste") or item.flags.get("fora_comercial"):
        return "excluido", "fora do catálogo comercial padrão do pacote (registro de teste ou inelegível)", {}
    by_source = defaultdict(list)
    for p in pairs:
        by_source[p["external_source"]].append(p["decision"])
    counterpart = {source: best(decs) for source, decs in by_source.items()}
    overall = best([p["decision"] for p in pairs])
    counterpart["grupo"] = overall
    if overall in {"mesmo_item_confirmado", "alternativa_tecnica_validada"}:
        return "correspondencia_confirmada", "concorrente apresenta o mesmo item ou alternativa validada", counterpart
    if overall == "candidato_a_validar":
        return "candidato_a_validar", "há candidato concorrente a revisar", counterpart
    if overall == "inconclusivo_por_dados":
        return "inconclusivo", next((p["reason"] for p in pairs if p["decision"] == overall), "dados insuficientes"), counterpart
    if overall in {"incompativel_por_requisito", "rejeitado_em_revisao"}:
        return "somente_incompativeis", "candidatos concorrentes recuperados, todos incompatíveis", counterpart
    return "sem_correspondencia_nos_arquivos", "nenhuma correspondência nos arquivos recebidos (não comprova exclusividade no mercado)", counterpart
