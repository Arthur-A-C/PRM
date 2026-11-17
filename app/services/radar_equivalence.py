"""Comparação técnica ponderada por categoria (Radar 2.0).

Compara um produto encontrado pelo Radar com itens do NOSSO catálogo usando pesos que dependem da categoria do produto:
o que define o equipamento (tipo, função, tecnologia central) pesa mais que conectores e acessórios. Regras:

* Identidade exata (fabricante + part number) continua sendo decidida em ``radar_compare``; aqui só se mede equivalência
  funcional e similaridade técnica.
* Atributo ausente em qualquer dos lados NÃO entra na conta (nem como igual, nem como diferente) e aparece como
  "não comparado". Valores conflitantes na mesma fonte também ficam de fora. Nada é inventado: todo valor tem fonte
  (especificação estruturada, título ou descrição publicada).
* Diferença em atributo marcado como impeditivo (ex.: touch × sem touch numa IHM, CA × CC na alimentação, secundário
  5 A × 1 A num TC) impede a equivalência mesmo com pontuação geral alta.
* Os dados do catálogo são apenas lidos.

Pesos e perfis estão documentados em ``docs/RADAR_COMPARACAO.md``.
"""
import json
import re
import unicodedata
from decimal import Decimal
from functools import lru_cache

from app.services.refined_catalog import POLICY, classify as classify_family, plain

TIER_WEIGHTS = {"critical": 5.0, "relevant": 2.0, "secondary": 0.5}
TIER_LABELS = {"critical": "Crítico", "relevant": "Relevante", "secondary": "Secundário"}
FAMILY_WEIGHT = 8.0        # "Tipo e família do equipamento": sempre crítico e o maior peso individual
EQUIVALENCE_MIN_SIMILARITY = 0.75
EQUIVALENCE_MIN_CRITICAL_COVERAGE = 0.5
SIMILARITY_MIN = 0.5

LEVELS = {
    "identity": "Identidade exata",
    "functional_equivalence": "Equivalência funcional",
    "possible_equivalence": "Possível equivalência (validar)",
    "technical_similarity": "Similaridade técnica",
    "same_category": "Mesma categoria (dados técnicos insuficientes)",
    "incompatible": "Incompatível",
    "low_similarity": "Baixa similaridade",
    "different_function": "Função principal diferente",
    "insufficient": "Dados insuficientes",
}
LEVEL_RANK = {"identity": 9, "functional_equivalence": 7, "possible_equivalence": 6, "technical_similarity": 5,
              "same_category": 4, "incompatible": 3, "low_similarity": 2, "insufficient": 1, "different_function": 0}
# Classe de equivalência do PRODUTO encontrado (melhor item nosso): é o que a seção "Produtos equivalentes encontrados"
# mostra. "possible" = nada diverge nos atributos críticos comparados, mas falta dado para confirmar.
EQUIVALENCE_CLASS = {"functional_equivalence": "confirmed", "possible_equivalence": "possible",
                     "incompatible": "incompatible"}
EQUIVALENCE_LABELS = {"confirmed": "Equivalência confirmada", "possible": "Possível equivalência",
                      "incompatible": "Incompatibilidade técnica"}
POSSIBLE_MIN_MATCH = 0.75     # 220 × 230 V ou IP66 × IP65 não derrubam a possível equivalência

ATTRIBUTE_LABELS = {
    "family": "Tipo/família do equipamento", "function.subtype": "Função principal",
    "environment.temperature": "Temperatura de operação", "environment.hazardous": "Área classificada (Ex/ATEX)",
    "display.size": "Tamanho da tela", "display.touch": "Touchscreen", "display.touch_tech": "Tecnologia de toque",
    "display.resolution": "Resolução", "display.outputs": "Saídas/entradas de vídeo", "protection.ip": "Grau de proteção",
    "compute.architecture": "Arquitetura", "compute.cpu": "Processador", "compute.ram": "Memória RAM",
    "compute.storage": "Armazenamento", "compute.os": "Sistema operacional", "compute.fanless": "Sem ventoinha (fanless)",
    "ports.usb": "Portas USB", "ports.hdmi": "Portas HDMI", "ports.serial": "Portas seriais", "network.ports": "Portas de rede",
    "communication.protocols": "Protocolos", "communication.interfaces": "Interfaces de comunicação",
    "electrical.supply": "Alimentação", "electrical.supply_kind": "Tipo de alimentação (CA/CC)",
    "electrical.voltage_output": "Tensão de saída", "electrical.power": "Potência", "electrical.apparent_power": "Potência (VA)",
    "electrical.phases": "Fases", "electrical.current": "Corrente nominal", "electrical.contacts": "Contatos",
    "electrical.poles": "Polos", "breaker.curve": "Curva de disparo",
    "ct.primary": "Corrente primária", "ct.secondary": "Corrente secundária", "ct.accuracy": "Classe de exatidão",
    "ct.window": "Janela/abertura",
    "mechanical.diameter": "Diâmetro de furação", "signaling.positions": "Posições", "signaling.return": "Retorno/fixa",
    "signaling.key": "Acionamento por chave", "physical.material": "Material", "enclosure.holes": "Furos",
    "network.managed": "Gerenciável", "network.port_total": "Total de portas", "network.poe": "PoE",
    "network.sfp": "Portas SFP (fibra)", "network.speed": "Velocidade de rede", "io.digital_in": "Entradas digitais",
    "io.digital_out": "Saídas digitais", "installation.mounting": "Montagem", "sensor.output": "Saída do sensor",
}

# ------------------------------------------------------------------ perfis por categoria
# Cada perfil diz o que é crítico, relevante e secundário PARA AQUELA CATEGORIA e quais diferenças impedem equivalência.
# Atributos fora do perfil não entram na conta da categoria (ex.: alimentação não é considerada numa chave seletora,
# em que a tensão publicada costuma ser a capacidade do contato).
_TOUCH_DISPLAY = {"critical": ["display.touch", "display.touch_tech", "display.size"]}
PROFILES = {
    "hmi": {"label": "IHM", "critical": ["function.subtype"] + _TOUCH_DISPLAY["critical"],
            "relevant": ["display.resolution", "communication.protocols", "electrical.supply", "electrical.supply_kind",
                         "protection.ip", "installation.mounting"],
            "secondary": ["ports.usb", "ports.hdmi", "display.outputs", "network.ports", "ports.serial",
                          "communication.interfaces", "physical.material", "compute.os"],
            "blockers": ["function.subtype", "display.touch", "electrical.supply_kind"]},
    "panel_pc": {"label": "Painel PC", "critical": ["display.touch", "display.touch_tech", "display.size",
                                                    "compute.architecture", "compute.cpu"],
                 "relevant": ["compute.ram", "compute.storage", "compute.os", "compute.fanless", "protection.ip",
                              "electrical.supply", "electrical.supply_kind", "display.resolution"],
                 "secondary": ["ports.usb", "ports.hdmi", "display.outputs", "ports.serial", "network.ports",
                               "installation.mounting", "physical.material"],
                 "blockers": ["display.touch", "compute.architecture", "electrical.supply_kind"]},
    "monitor": {"label": "Monitor industrial", **_TOUCH_DISPLAY,
                "relevant": ["display.resolution", "display.outputs", "protection.ip", "electrical.supply",
                             "electrical.supply_kind", "installation.mounting"],
                "secondary": ["ports.usb", "ports.hdmi", "physical.material"],
                "blockers": ["display.touch", "electrical.supply_kind"]},
    "tablet": {"label": "Tablet industrial", "critical": ["display.size", "compute.os", "compute.architecture"],
               "relevant": ["compute.ram", "compute.storage", "protection.ip", "display.touch_tech", "compute.cpu"],
               "secondary": ["ports.usb", "ports.hdmi", "communication.interfaces"],
               "blockers": ["compute.os", "compute.architecture"]},
    "box_pc": {"label": "Computador industrial (Box PC)",
               "critical": ["function.subtype", "compute.architecture", "compute.cpu"],
               "relevant": ["compute.ram", "compute.storage", "compute.os", "compute.fanless", "electrical.supply",
                            "electrical.supply_kind", "installation.mounting", "network.ports"],
               "secondary": ["ports.usb", "ports.hdmi", "display.outputs", "ports.serial", "physical.material"],
               "blockers": ["function.subtype", "compute.architecture"]},
    "plc": {"label": "CLP e I/O", "critical": ["function.subtype", "communication.protocols"],
            "relevant": ["io.digital_in", "io.digital_out", "electrical.supply", "electrical.supply_kind", "ports.serial",
                         "communication.interfaces"],
            "secondary": ["ports.usb", "ports.hdmi", "network.ports", "installation.mounting", "protection.ip"],
            "blockers": ["function.subtype", "electrical.supply_kind"]},
    "switch": {"label": "Switch", "critical": ["network.managed", "network.port_total", "network.speed"],
               "relevant": ["network.poe", "network.sfp", "installation.mounting", "electrical.supply",
                            "electrical.supply_kind", "protection.ip"],
               "secondary": ["ports.serial", "ports.usb", "physical.material"],
               "blockers": []},
    "gateway": {"label": "Gateway/conversor", "critical": ["function.subtype", "communication.protocols",
                                                           "communication.interfaces"],
                "relevant": ["ports.serial", "network.ports", "electrical.supply", "electrical.supply_kind",
                             "installation.mounting"],
                "secondary": ["ports.usb", "ports.hdmi", "protection.ip", "physical.material"],
                "blockers": ["function.subtype"]},
    "ups": {"label": "UPS/nobreak", "critical": ["function.subtype", "electrical.apparent_power", "electrical.power"],
            "relevant": ["electrical.supply", "electrical.phases", "installation.mounting"],
            "secondary": ["ports.usb", "communication.interfaces"],
            "blockers": ["electrical.phases"]},
    "power_supply": {"label": "Fonte de alimentação", "critical": ["electrical.voltage_output", "electrical.power"],
                     "relevant": ["electrical.supply", "electrical.supply_kind", "installation.mounting", "electrical.phases"],
                     "secondary": ["protection.ip", "physical.material"],
                     "blockers": ["electrical.voltage_output"]},
    "current_transformer": {"label": "Transformador de corrente",
                            "critical": ["function.subtype", "ct.secondary", "ct.primary"],
                            "relevant": ["ct.accuracy", "ct.window", "protection.ip"],
                            "secondary": ["physical.material"],
                            "blockers": ["function.subtype", "ct.secondary"]},
    "signaling": {"label": "Comando e sinalização", "critical": ["function.subtype", "mechanical.diameter",
                                                                 "signaling.positions", "signaling.return", "signaling.key"],
                  "relevant": ["electrical.contacts", "physical.material", "electrical.supply", "electrical.supply_kind"],
                  "secondary": ["protection.ip"],
                  "blockers": ["function.subtype", "mechanical.diameter", "signaling.positions"]},
    "enclosure": {"label": "Estrutura e montagem", "critical": ["function.subtype", "enclosure.holes", "mechanical.diameter"],
                  "relevant": ["physical.material", "protection.ip"],
                  "secondary": [],
                  "blockers": ["function.subtype", "mechanical.diameter"]},
    "drive": {"label": "Acionamentos", "critical": ["function.subtype", "electrical.power", "electrical.supply",
                                                    "electrical.phases"],
              "relevant": ["communication.protocols", "electrical.supply_kind", "protection.ip"],
              "secondary": ["ports.serial", "ports.usb", "installation.mounting"],
              "blockers": ["function.subtype", "electrical.supply_kind"]},
    "sensor": {"label": "Sensores", "critical": ["function.subtype", "sensor.output"],
               "relevant": ["mechanical.diameter", "electrical.supply", "electrical.supply_kind", "protection.ip"],
               "secondary": ["physical.material", "installation.mounting"],
               "blockers": ["function.subtype", "sensor.output"]},
    "monitoring_relay": {"label": "Relé de monitoramento", "critical": ["function.subtype", "electrical.supply",
                                                                        "electrical.supply_kind"],
                         "relevant": ["electrical.phases", "electrical.current", "installation.mounting"],
                         "secondary": ["electrical.contacts", "protection.ip"],
                         "blockers": ["function.subtype", "electrical.supply", "electrical.supply_kind", "electrical.phases"]},
    "safety_relay": {"label": "Relé de segurança", "critical": ["electrical.supply", "electrical.supply_kind"],
                     "relevant": ["electrical.contacts", "installation.mounting"],
                     "secondary": ["protection.ip"],
                     "blockers": ["electrical.supply_kind"]},
    "machine_safety": {"label": "Segurança de máquinas", "critical": ["function.subtype"],
                       "relevant": ["electrical.contacts", "electrical.supply", "protection.ip"],
                       "secondary": ["physical.material"],
                       "blockers": ["function.subtype"]},
    "contactor": {"label": "Contator", "critical": ["electrical.current", "electrical.supply", "electrical.supply_kind"],
                  "relevant": ["electrical.contacts", "electrical.poles"],
                  "secondary": ["installation.mounting"],
                  "blockers": ["electrical.supply_kind"]},
    "circuit_breaker": {"label": "Disjuntor", "critical": ["electrical.current", "electrical.poles", "breaker.curve"],
                        "relevant": ["installation.mounting"],
                        "secondary": [],
                        "blockers": ["electrical.poles"]},
    "contact_block": {"label": "Bloco de contato", "critical": ["electrical.contacts"],
                      "relevant": ["installation.mounting"], "secondary": [], "blockers": ["electrical.contacts"]},
    "cabling": {"label": "Conexões e cabos", "critical": ["function.subtype"],
                "relevant": ["mechanical.diameter", "physical.material", "protection.ip"], "secondary": [],
                "blockers": ["function.subtype"]},
}
# Sem estes atributos informados NOS DOIS lados não se afirma equivalência funcional (no máximo, similaridade técnica).
REQUIRED = {
    "hmi": ["display.size", "display.touch"], "panel_pc": ["display.size", "compute.cpu"],
    "monitor": ["display.size", "display.touch"], "tablet": ["display.size", "compute.os"], "box_pc": ["compute.cpu"],
    "plc": ["function.subtype"], "switch": ["network.port_total", "network.managed"],
    "gateway": ["function.subtype", "communication.protocols"], "ups": ["electrical.apparent_power"],
    "power_supply": ["electrical.voltage_output", "electrical.power"], "current_transformer": ["ct.primary", "ct.secondary", "ct.accuracy", "ct.window"],
    "signaling": ["function.subtype", "mechanical.diameter"], "enclosure": ["enclosure.holes", "mechanical.diameter"],
    "drive": ["function.subtype", "electrical.power"], "sensor": ["function.subtype"],
    "monitoring_relay": ["function.subtype", "electrical.supply"], "safety_relay": ["electrical.supply"],
    "machine_safety": ["function.subtype"], "contactor": ["electrical.current", "electrical.supply"],
    "circuit_breaker": ["electrical.current", "electrical.poles"], "contact_block": ["electrical.contacts"],
    "cabling": ["function.subtype"],
}
# Obrigatórios que dependem da função: numa seletora, posições e retorno/fixa definem o comando.
REQUIRED_BY_SUBTYPE = {"seletora": ["signaling.positions", "signaling.return"], "joystick": ["signaling.positions"]}
# Famílias que podem substituir uma à outra em parte da aplicação (pontuam metade no critério de família).
ADJACENT = {frozenset(("hmi", "panel_pc")), frozenset(("monitor", "panel_pc")), frozenset(("plc", "gateway"))}
# Sem família identificada no produto encontrado, "possível equivalência" exige ao menos um atributo que DEFINE a
# função: só tela touch do mesmo tamanho não faz de um kit de tela sensível ao toque um painel PC (busca real 04/11).
_COMPUTE = frozenset(("compute.architecture", "compute.cpu", "compute.ram", "compute.storage", "compute.os"))
DEFINING = {"panel_pc": _COMPUTE, "box_pc": _COMPUTE}

SUBTYPES = {   # (valor, padrão) na ordem de prioridade; texto já normalizado (sem acentos, minúsculo)
    "signaling": [("emergencia", r"emergencia|cogumelo"), ("seletora", r"seletor|seletora|comutador"),
                  ("joystick", r"joystick"), ("coluna_luminosa", r"coluna luminosa|torre luminosa|sinalizador de torre"),
                  ("sirene", r"sirene|buzzer|campainha"), ("sinaleiro", r"sinaleiro|sinalizador|indicador luminoso"),
                  ("botao_touch", r"botao touch"), ("botao", r"botao|pulsador|pulso|push ?button")],
    "current_transformer": [("rogowski", r"rogowski|flexivel"), ("bipartido", r"bipartido|split|nucleo dividido|nucleo aberto"),
                            ("janela", r"janela|nucleo fechado|fechado|toroidal"), ("barra", r"\bbarra\b")],
    "enclosure": [("caixa_botoeira", r"botoeira|caixa de comando"), ("braco", r"\bbraco\b|suporte articulado"),
                  ("gabinete", r"gabinete|quadro de comando|caixa hermetica|caixa de passagem")],
    "plc": [("io_remoto", r"i ?o remot|e ?s remot|io remoto|remote i ?o"),
            ("expansao", r"expans|modulo de (?:entrada|saida|e s|i o)|modulo (?:digital|analogico)|\bacessorio"),
            ("cpu", r"\bcpu\b|controlador logico|\bclp\b|\bplc\b")],
    "drive": [("soft_starter", r"soft ?starter|partida suave"), ("servo_motor", r"servo ?motor"),
              ("servo_drive", r"servo ?drive|servoacionamento|servo driver"), ("inversor", r"inversor|conversor de frequencia|\bvfd\b")],
    "gateway": [("conversor_midia", r"conversor de midia|media converter"), ("servidor_serial", r"servidor serial|serial server|device server"),
                ("roteador_modem", r"\bmodem\b|roteador|router"), ("gateway", r"gateway|conversor de protocolo")],
    "sensor": [("encoder", r"encoder"), ("indutivo", r"indutiv"), ("capacitivo", r"capacitiv"),
               ("qualidade_ar", r"particula|poeira|pm ?2[.,]?5|qualidade do ar|\bco2\b"),
               ("fotoeletrico", r"fotoeletric|fotocelula|optico"), ("ultrassonico", r"ultrassonic|ultra sonic"),
               ("magnetico", r"magnetic|\breed\b"), ("temperatura", r"temperatura|pt ?100|termopar"),
               ("pressao", r"pressao|pressostato")],
    "monitoring_relay": [("tensao", r"tensao|voltage"), ("corrente", r"corrente|current"),
                         ("fase", r"falta de fase|sequencia de fase|assimetria"), ("frequencia", r"frequencia")],
    "machine_safety": [("cortina_luz", r"cortina de luz"), ("scanner", r"scanner"),
                       ("intertravamento", r"chave de seguranca|intertravamento|fechadura")],
    "ups": [("online", r"online|on line|dupla conversao"), ("interativo", r"interativ|line interactive")],
    "box_pc": [("servidor_rack", r"\brack\b|servidor")],
    "hmi": [("ihm_clp", r"clp integrado|controlador logico programavel|\bcom clp\b|\+ ?clp\b|ihm ?\+ ?plc|plc integrado")],
    "cabling": [("prensa_cabo", r"prensa ?cabo"), ("conector", r"conector"), ("borne", r"\bborne|terminal"), ("cabo", r"\bcabo\b")],
}
MULTI_SUBTYPE = {"monitoring_relay"}    # um relé pode monitorar tensão E corrente
# Tipo declarado pelo próprio título quando nenhum marcador de variante aparece (ex.: IHM sem CLP integrado).
DEFAULT_SUBTYPE = {"hmi": "ihm", "box_pc": "computador_box"}
SUBTYPE_COMPAT = {frozenset(("bipartido", "rogowski"))}   # ambos instalam sem desligar o cabo

# Famílias complementares (o classificador do catálogo não tem padrão para elas); aplicadas igualmente aos dois lados.
EXTRA_FAMILIES = [
    ("monitoring_relay", "Relé de monitoramento", r"\brele (?:monitor|de monitoramento|supervisor|de tensao|de falta de fase|"
                                                 r"de sequencia de fase)|\bmonitor de tensao|reles de monitoramento"),
    ("tablet", "Tablet industrial", r"\btablet\b"),
    ("enclosure", "Estrutura e montagem", r"\bcaixa (?:de |para )?botoeira|\bbotoeira\b"),
    ("signaling", "Comando e sinalização", r"\bcomutador\b|\bseletor\b|\bchave seletora\b"),
]
# "Plaqueta para chave seletora", "Cabo de programação para IHM", "Alicate para transformador de corrente": o produto
# é o que vem ANTES de "para"; o tipo citado depois é só a aplicação (acessório não vira equivalente do equipamento).
FOR_PATTERN = re.compile(r"^(?P<head>(?:\S+\s+){1,5}?)(?:para|p/|p)\s+\S")


@lru_cache(maxsize=1)
def _policy():
    return {"families": json.loads(POLICY.read_text(encoding="utf-8"))["families"]}


@lru_cache(maxsize=1)
def family_labels():
    labels = {f["id"]: f["label"] for f in _policy()["families"]}
    labels.update({key: label for key, label, _ in EXTRA_FAMILIES})
    return labels


def _extra_family(*texts):
    text = " ".join(plain(t) for t in texts if t)
    for key, _, pattern in EXTRA_FAMILIES:
        if re.search(pattern, text): return key
    return "unknown"


def accessory_head(title):
    """Parte do título antes de "para" quando ela nomeia OUTRO produto; "" quando não há essa construção."""
    match = FOR_PATTERN.match(plain(title))
    if not match or re.search(r"botoeira", match.group("head")): return ""   # "caixa para botoeira" é o próprio produto
    return match.group("head").strip()


def title_family(title, category=""):
    """Família pelo classificador do catálogo + famílias complementares; acessórios "X para Y" ficam com a família de X."""
    head = accessory_head(title)
    if head:
        family = classify_family(head, "", _policy())["family_id"]
        return family if family != "unknown" else _extra_family(head)
    family = classify_family(title or "", category or "", _policy())["family_id"]
    return family if family != "unknown" else _extra_family(title, category)


def product_family(product):
    """Família do produto encontrado, pelo mesmo classificador determinístico do catálogo (título e categoria)."""
    return title_family(product.get("title") or "", product.get("category") or "")


def item_family(item):
    title = item.get("title_original") or item.get("name") or item.get("title_search") or ""
    if accessory_head(title):
        return title_family(title)
    family = ((item.get("classification") or {}).get("family_id")) or "unknown"
    if family != "unknown": return family
    return title_family(title, item.get("category_original") or item.get("category") or "")


# ------------------------------------------------------------------ normalização de texto e números
def _norm_keep_quotes(value):
    """Minúsculo e sem acentos, preservando símbolos técnicos (", /, ~, -, +, x, ., ,); Ø vira "diametro"."""
    raw = str(value or "")
    raw = re.sub(r"[″”“′]{1,2}|''", '"', raw)
    raw = raw.replace("Ø", " diametro ").replace("ø", " diametro ").replace("×", "x")
    text = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", text)


def _num(text):
    return Decimal(text.replace(",", "."))


def _strip_html(value):
    return re.sub(r"<[^>]+>", " ", str(value or "")).replace("&nbsp;", " ").replace("\\n", " ")


# ------------------------------------------------------------------ extratores (texto livre e valores estruturados)
# Cada extrator recebe texto normalizado e devolve lista de valores encontrados (vazia = não informado).
NUMBER = r"(\d+(?:[.,]\d+)?)"


def _x_display_size(text, structured=False):
    values = [_num(m) for m in re.findall(NUMBER + r'\s*(?:"|polegadas?\b|pol\b|inch(?:es)?\b|in\b)', text)]
    if structured and not values:
        values = [_num(m) for m in re.findall(r"^\s*" + NUMBER + r"\s*$", text)]
    return [v.normalize() for v in values if Decimal("2") <= v <= Decimal("40")]


def _x_touch(text, structured=False):
    if re.search(r"sem (?:tela )?touch|nao touch|sem tela sensivel|\bnao\b.*touch", text) or (structured and re.fullmatch(r"\s*(?:nao|sem|nenhum)\s*", text)):
        return [False]
    if re.search(r"touch|sensivel ao toque|resistiv|capacitiv|\bpcap\b", text) or (structured and re.fullmatch(r"\s*sim\s*", text)):
        return [True]
    return []


def _x_touch_tech(text, structured=False):
    found = []
    if re.search(r"resistiv", text): found.append("resistivo")
    if re.search(r"capacitiv|\bpcap\b|projetad", text): found.append("capacitivo")
    return found


def _x_resolution(text, structured=False):
    return sorted({f"{int(a)}x{int(b)}" for a, b in re.findall(r"\b(\d{3,4})\s*[x*]\s*(\d{3,4})\b", text)
                   if 320 <= int(a) <= 8000 and 200 <= int(b) <= 5000})


def _x_ip(text, structured=False):
    return sorted({"IP" + a.upper() + b.upper() for a, b in re.findall(r"\bip\s?-?([0-6x])([0-9x]k?)\b", text)})


ARM = r"\barm\b|cortex|rockchip|\brk\d{4}|i\.?mx ?\d|allwinner|raspberry|jetson|\borin\b|qualcomm|mediatek|snapdragon"
X86 = r"\bintel\b|\bamd\b|celeron|pentium|\batom\b|core ?i[3579]\b|core ?ultra|ryzen|xeon|\bx86\b|\bn100\b|\bn97\b"


def _x_arch(text, structured=False):
    found = []
    if re.search(X86, text): found.append("x86")
    if re.search(ARM, text): found.append("arm")
    return found


CPU_PATTERNS = (
    (r"\bcore ?(i[3579])[\s-]*(\d{4,5}[a-z]{0,2}\d?)\b", lambda m: (f"core {m[0]}", f"core {m[0]}-{m[1]}")),
    (r"\bcore ?ultra ?(\d)[\s-]*(\d{3}[a-z]{0,2})\b", lambda m: (f"core ultra {m[0]}", f"core ultra {m[0]} {m[1]}")),
    (r"\b(celeron|pentium|atom)(?: [a-z]+)? ?([a-z]?\d{3,4}[a-z]{0,2})\b", lambda m: (m[0], f"{m[0]} {m[1]}")),
    (r"\bintel ?(n\d{2,3})\b|\b(n100|n97|n200)\b", lambda m: ("intel n", "intel " + (m[0] or m[1]))),
    (r"\bryzen ?(\d) ?(\d{4}[a-z]{0,2})\b", lambda m: (f"ryzen {m[0]}", f"ryzen {m[0]} {m[1]}")),
    (r"\b(rk\d{4})\b", lambda m: ("rockchip", m)),
    (r"\b(cortex[\s-]?a\d{1,2})\b", lambda m: ("cortex", m.replace(" ", "-"))),
    (r"\b(i\.?mx ?\d[a-z]*)\b", lambda m: ("i.mx", m.replace(".", "").replace(" ", ""))),
)


def _x_cpu(text, structured=False):
    found = []
    for pattern, build in CPU_PATTERNS:
        for match in re.findall(pattern, text):
            series, model = build(match)
            found.append((series, model))
    return sorted(set(found))


def _gb(amount, unit):
    value = _num(amount) * (1000 if unit.lower().startswith("t") else 1)
    return value.normalize()


def _x_ram(text, structured=False):
    if structured:
        match = re.search(NUMBER + r"\s*(gb|tb)\b", text)
        return [_gb(*match.groups())] if match else []
    values = re.findall(NUMBER + r"\s*(gb)\s*(?:de\s*)?(?:memoria\s*)?(?:ram|ddr\d?l?|lpddr\d?)\b", text)
    values += re.findall(r"(?:\bram|memoria(?: ram)?|ddr\d?l?)\s*(?:de\s*)?" + NUMBER + r"\s*(gb)\b", text)
    return sorted({_gb(a, u) for a, u in values})


def _x_storage(text, structured=False):
    if structured:
        match = re.search(NUMBER + r"\s*(gb|tb)\b", text)
        return [_gb(*match.groups())] if match else []
    kinds = r"(?:ssd|hd|hdd|emmc|msata|nvme|m\.2)"
    values = re.findall(NUMBER + r"\s*(gb|tb)\s*(?:de\s*)?" + kinds + r"\b", text)
    values += re.findall(r"\b" + kinds + r"\s*(?:de\s*)?" + NUMBER + r"\s*(gb|tb)\b", text)
    return sorted({_gb(a, u) for a, u in values})


def _x_os(text, structured=False):
    if re.search(r"sem sistema operacional|sem so\b", text): return [frozenset({"sem_so"})]
    found = set()
    if re.search(r"windows ?ce|wince", text): found.add("windows_ce")
    if re.search(r"windows(?! ?ce)", text): found.add("windows")
    if re.search(r"linux|ubuntu|debian|yocto", text): found.add("linux")
    if re.search(r"android", text): found.add("android")
    return [frozenset(found)] if found else []


def _x_fanless(text, structured=False):
    if re.search(r"fanless|sem ventoinha|sem cooler|sem ventilacao ativa|refrigeracao passiva", text): return [True]
    if structured and re.search(r"\bnao\b", text): return [False]
    return []


def _port_counts(text, token):
    """Quantidades explícitas ("4x USB", "4 portas USB", "USB x4"); grupos de uma mesma lista são somados."""
    hits = [(m.start(), int(m.group(1))) for m in re.finditer(r"\b(\d{1,2})\s*x?\s*(?:portas?\s*)?(?:de\s*)?" + token, text)]
    hits += [(m.start(), int(m.group(1))) for m in re.finditer(token + r"(?:\s*\d\.\d)?\s*x\s*(\d{1,2})\b", text)]
    if not hits: return []
    hits.sort()
    groups, current = [], [hits[0]]
    for hit in hits[1:]:
        if hit[0] - current[-1][0] <= 45: current.append(hit)
        else: groups.append(current); current = [hit]
    groups.append(current)
    if any(len(g) > 3 for g in groups): return ["conflict"]       # listas longas costumam misturar alternativas
    return sorted({sum(n for _, n in g) for g in groups})


def _x_usb(text, structured=False): return _port_counts(text, r"usb")
def _x_hdmi(text, structured=False): return _port_counts(text, r"hdmi")
def _x_serial(text, structured=False): return _port_counts(text, r"(?:com\b|seriais\b|serial\b|rs-?232\b|rs-?485\b)")
def _x_lan(text, structured=False): return _port_counts(text, r"(?:rj-?45|lan\b|ethernet\b|gbe\b)")


def _x_video(text, structured=False):
    found = set()
    for value, pattern in (("hdmi", r"hdmi"), ("displayport", r"displayport|\bdp\b"), ("vga", r"\bvga\b"),
                           ("dvi", r"\bdvi"), ("usb-c", r"usb-?c\b")):
        if re.search(pattern, text): found.add(value)
    return [frozenset(found)] if found else []


PROTOCOLS = (("modbus_rtu", r"modbus[\s/-]*rtu"), ("modbus_tcp", r"modbus[\s/-]*tcp"), ("profinet", r"profinet"),
             ("profibus", r"profibus"), ("ethernet_ip", r"ethernet ?/ ?ip\b|ethernetip"), ("ethercat", r"ethercat"),
             ("canopen", r"canopen"), ("devicenet", r"devicenet"), ("io_link", r"io-?link"), ("opc_ua", r"opc[\s-]*ua"),
             ("mqtt", r"\bmqtt\b"), ("bacnet", r"bacnet"), ("hart", r"\bhart\b"), ("cc_link", r"cc-?link"))
INTERFACES = (("rs232", r"rs[\s-]*232"), ("rs485", r"rs[\s-]*485|rs[\s-]*232\s*/\s*(?:422\s*/\s*)?485"),
              ("rs422", r"rs[\s-]*422|rs[\s-]*232\s*/\s*422"), ("can", r"\bcan(?:bus)?\b"),
              ("ethernet", r"ethernet(?! ?/ ?ip)|rj-?45"), ("wifi", r"wi-?fi|wireless|802\.11"),
              ("celular", r"\b4g\b|\blte\b|\b5g\b|\b3g\b"), ("bluetooth", r"bluetooth"), ("zigbee", r"zigbee"),
              ("lora", r"\blora"))


def _x_protocols(text, structured=False):
    found = {key for key, pattern in PROTOCOLS if re.search(pattern, text)}
    if not found and re.search(r"\bmodbus\b", text): found.add("modbus")
    return [frozenset(found)] if found else []


def _x_interfaces(text, structured=False):
    found = {key for key, pattern in INTERFACES if re.search(pattern, text)}
    return [frozenset(found)] if found else []


KIND = {"cc": "DC", "dc": "DC", "vcc": "DC", "vdc": "DC", "ca": "AC", "ac": "AC", "vca": "AC", "vac": "AC"}
VOLT = (r"(?:(ac|dc|ca|cc)\s*)?" + NUMBER + r"\s*(?:v\s*)?(?:(?:~|-|a|ate|to|/)\s*" + NUMBER + r")?\s*"
        r"(?:v|volts?)\s*(cc|ca|dc|ac|vcc|vca|vdc|vac)?(?:\s*/\s*(cc|ca|ac|dc))?\b")


def _voltages(text):
    found = []
    for prefix, low, high, suffix, extra in re.findall(VOLT, text):
        lo, hi = _num(low), _num(high) if high else _num(low)
        if lo > hi: lo, hi = hi, lo
        if not (Decimal("1") <= lo and hi <= Decimal("1000")): continue
        kinds = {KIND[k] for k in (prefix, suffix, extra) if k}
        kind = "ACDC" if kinds == {"AC", "DC"} else (kinds.pop() if kinds else None)
        found.append((lo.normalize(), hi.normalize(), kind))
    return found


SUPPLY_CONTEXT = r"(?:aliment|tensao de entrada|tensao nominal|entrada|input|power supply|\bfonte\b|tensao de trabalho|bobina)"


def _x_supply(text, structured=False):
    if structured: return sorted(set(_voltages(text)), key=str)
    # Em texto livre só vale tensão anunciada como alimentação (evita capacidade de contato, tensão de saída etc.).
    found = []
    for match in re.finditer(SUPPLY_CONTEXT + r"[^.;|]{0,30}", text):
        found += _voltages(match.group(0))
    return sorted(set(found), key=str)


def _x_supply_title(text, structured=False):
    """No título, a tensão citada é a nominal do produto (ex.: "Relé Monitor de Tensão 220Vca")."""
    return sorted(set(_voltages(text)), key=str)


def _x_power(text, structured=False):
    values = []
    for amount, unit in re.findall(NUMBER + r"\s*(kw|w|cv|hp)\b", text):
        factor = {"w": 1, "kw": 1000, "cv": Decimal("735.5"), "hp": Decimal("745.7")}[unit]
        values.append((_num(amount) * Decimal(factor)).quantize(Decimal("1")))
    return sorted(set(values))


def _x_apparent_power(text, structured=False):
    return sorted({(_num(a) * (1000 if u == "kva" else 1)).quantize(Decimal("1"))
                   for a, u in re.findall(NUMBER + r"\s*(kva|va)\b", text)})


def _x_phases(text, structured=False):
    found = set()
    if re.search(r"monofasic|\bmono\b|1 ?fase\b|1f\b", text): found.add(1)
    if re.search(r"bifasic|2 ?fases\b", text): found.add(2)
    if re.search(r"trifasic|\btri\b|3 ?fases\b|3f\b", text): found.add(3)
    if structured and not found:
        match = re.fullmatch(r"\s*(\d)\s*", text)
        if match: found.add(int(match.group(1)))
    return sorted(found)


def _x_current(text, structured=False):
    return sorted({_num(a).normalize() for a in re.findall(NUMBER + r"\s*a\b(?!\s*/)", text) if _num(a) > 0})


def _x_contacts(text, structured=False):
    # "na" também é preposição: em texto livre exige quantidade ("2NA", "1NA+1NF") ou a forma por extenso.
    pairs = re.findall(r"\b(\d)?\s*(na|nf)\b" if structured else r"\b(\d)\s*(na|nf)\b", text)
    words = re.findall(r"normalmente (abert|fechad)", text)
    if not pairs and not words: return []
    if pairs and all(n for n, _ in pairs):
        return [("counts", sum(int(n) for n, k in pairs if k == "na"), sum(int(n) for n, k in pairs if k == "nf"))]
    kinds = {k.upper() for _, k in pairs} | {"NA" if w == "abert" else "NF" for w in words}
    return [("kinds", frozenset(kinds))]


def _x_poles(text, structured=False):
    match = re.search(r"\b(\d)\s*(?:polos?|p)\b|\b(mono|bi|tri|tetra)polar", text)
    if not match: return []
    return [int(match.group(1))] if match.group(1) else [{"mono": 1, "bi": 2, "tri": 3, "tetra": 4}[match.group(2)]]


def _x_curve(text, structured=False):
    return sorted(set(c.upper() for c in re.findall(r"\bcurva\s*([bcdkz])\b", text)))


def _x_ct(text, structured=False):
    return [(int(p), _num(s).normalize()) for p, s in re.findall(r"\b(\d{2,5})\s*[/:-]\s*(5|1)(?![\d,.])\s*a?\b", text)]


def _x_ct_primary(text, structured=False):
    if structured:
        match = re.search(r"(\d{1,5})\s*a\b", text)
        return [int(match.group(1))] if match else []
    return sorted({p for p, _ in _x_ct(text)})


def _x_ct_secondary(text, structured=False):
    if structured:
        if re.search(r"333\s*mv", text): return ["333mV"]
        match = re.search(r"\b(5|1)\s*a\b", text)
        return [match.group(1) + "A"] if match else []
    values = {str(s) + "A" for _, s in _x_ct(text)}
    if re.search(r"333\s*mv", text): values.add("333mV")
    return sorted(values)


def _x_ct_accuracy(text, structured=False):
    pattern = r"^\s*(\d+(?:[.,]\d+)?)\b" if structured else r"\bclasse\s*(?:de\s*(?:exatidao|precisao)\s*)?(\d+(?:[.,]\d+)?)\b"
    return sorted({_num(v) for v in re.findall(pattern, text)})


def _x_ct_window(text, structured=False):
    pattern = r"(\d{1,3}(?:[.,]\d+)?)\s*mm" if structured else r"(?:janela|abertura)\s*(?:de\s*)?(\d{1,3}(?:[.,]\d+)?)\s*mm"
    return sorted({_num(v) for v in re.findall(pattern, text)})


def _x_temperature(text, structured=False):
    """Faixa de operação em °C ("-20°C a 60°C", "-10 ~ +70 ºC"); exige a unidade para não confundir com outras faixas."""
    found = set()
    for lo, hi in re.findall(r"(-?\d{1,3})\s*o?\s*c?\s*(?:a|~|ate|to|\.\.\.?)\s*\+?(-?\d{1,3})\s*o?\s*c\b", text):
        lo, hi = int(lo), int(hi)
        if -60 <= lo <= 40 and 30 <= hi <= 150 and lo < hi: found.add((lo, hi))
    return sorted(found)


def _x_hazardous(text, structured=False):
    pattern = r"\batex\b|\biecex\b|\bex ?(?:d|de|e|i|ia|ib|ic|n|na|nc|p|t|tb|tc)\b|area classificada|\bzona [0-2]\b|\bzone [0-2]\b"
    return [True] if re.search(pattern, text) else []


def _x_diameter(text, structured=False):
    values = re.findall(r"(?:diametro|furo|furacao)?\s*\b(12|16|22|22\.5|30|40|60|70)\s*mm\b", text)
    values += re.findall(r"\bm(8|12|18|30)\b", text)        # rosca de sensores (M12, M18)
    return sorted({_num(v).normalize() for v in values})


def _x_positions(text, structured=False):
    return sorted({int(n) for n in re.findall(r"\b([2-4])\s*posic", text)})


def _x_return(text, structured=False):
    found = set()
    if re.search(r"retorno|mola|momentane|pulso|impulso|pulsador", text): found.add("retorno")
    if re.search(r"\bfix[ao]s?\b|retentiv|trava\b|mantid", text): found.add("fixa")
    return sorted(found)


def _x_key(text, structured=False):
    if structured:
        if re.fullmatch(r"\s*sim\s*", text): return [True]
        if re.fullmatch(r"\s*nao\s*", text): return [False]
    if re.search(r"com chave|mecanismo de chave|chave removivel|desbloqueio por chave|\bcom trava\b", text): return [True]
    return []


MATERIALS = (("aluminio", r"aluminio"), ("inox", r"\binox|aco inoxidavel"), ("aco", r"\baco\b(?! inox)"),
             ("zamak", r"zamak"), ("policarbonato", r"policarbonato"), ("plastico", r"plastic|termoplast|nylon|poliamida|\babs\b"),
             ("metal", r"metalic|\bmetal\b"))
METALS = {"aluminio", "inox", "aco", "zamak", "metal"}


def _x_material(text, structured=False):
    found = [key for key, pattern in MATERIALS if re.search(pattern, text)]
    specific = [f for f in found if f != "metal"]
    return specific or found


def _x_holes(text, structured=False):
    return sorted({int(n) for n in re.findall(r"\b(\d{1,2})\s*furos?\b", text)})


def _x_managed(text, structured=False):
    if re.search(r"nao gerenciavel|unmanaged|nao gerenciado", text): return [False]
    if re.search(r"gerenciavel|gerenciado|managed|\bl2\+?\b|\bl3\b", text): return [True]
    return []


def _x_port_total(text, structured=False):
    if structured:
        match = re.fullmatch(r"\s*(\d{1,2})\s*", text)
        return [int(match.group(1))] if match else []
    return sorted({int(n) for n in re.findall(r"\b(\d{1,2})\s*(?:portas?|ports?)\b", text)})


def _x_poe(text, structured=False): return [True] if re.search(r"\bpoe\b", text) else []
def _x_sfp(text, structured=False): return [True] if re.search(r"\bsfp", text) else []


def _x_speed(text, structured=False):
    if re.search(r"\b10 ?g(?:be|bps|base)?\b|10gbase|sfp\+", text): return ["10G"]
    if re.search(r"giga|gigabit|1000 ?mbps|10/100/1000|\bgbe\b|1000base", text): return ["1G"]
    if re.search(r"10/100\b|fast ethernet|100 ?mbps|10/100m", text): return ["100M"]
    return []


def _x_io(kind):
    words = r"(?:entradas?\s*digita(?:is|l)|\bdi\b|\bed\b)" if kind == "in" else r"(?:saidas?\s*digita(?:is|l)|\bdo\b|\bsd\b)"

    def extract(text, structured=False):
        if structured:
            match = re.fullmatch(r"\s*(\d{1,3})\s*x?\s*", text)
            return [int(match.group(1))] if match else []
        return sorted({int(n) for n in re.findall(r"\b(\d{1,3})\s*" + words, text)})
    return extract


MOUNTINGS = (("din", r"trilho\s*din|din\s*rail|\bdin\b"), ("painel", r"montagem frontal|\bpainel\b|panel mount|embutir"),
             ("vesa", r"vesa"), ("rack", r"\brack\b"), ("parede", r"parede|wall"), ("open_frame", r"open ?frame"),
             ("atx", r"\batx\b"))


def _x_mounting(text, structured=False):
    found = {key for key, pattern in MOUNTINGS if re.search(pattern, text)}
    return [frozenset(found)] if found else []


def _x_sensor_output(text, structured=False):
    found = set()
    if re.search(r"\bpnp\b", text): found.add("pnp")
    if re.search(r"\bnpn\b", text): found.add("npn")
    if re.search(r"4 ?(?:a|-|~)\s*20 ?ma", text): found.add("4-20mA")
    if re.search(r"0 ?(?:a|-|~)\s*10 ?v", text): found.add("0-10V")
    if re.search(r"io-?link", text): found.add("io-link")
    return [frozenset(found)] if found else []


EXTRACTORS = {
    "display.size": _x_display_size, "display.touch": _x_touch, "display.touch_tech": _x_touch_tech,
    "display.resolution": _x_resolution, "display.outputs": _x_video, "protection.ip": _x_ip,
    "compute.architecture": _x_arch, "compute.cpu": _x_cpu, "compute.ram": _x_ram, "compute.storage": _x_storage,
    "compute.os": _x_os, "compute.fanless": _x_fanless, "ports.usb": _x_usb, "ports.hdmi": _x_hdmi,
    "ports.serial": _x_serial, "network.ports": _x_lan, "communication.protocols": _x_protocols,
    "communication.interfaces": _x_interfaces, "electrical.supply": _x_supply, "electrical.voltage_output": None,
    "electrical.power": _x_power, "electrical.apparent_power": _x_apparent_power, "electrical.phases": _x_phases,
    "electrical.current": _x_current, "electrical.contacts": _x_contacts, "electrical.poles": _x_poles,
    "breaker.curve": _x_curve, "ct.primary": _x_ct_primary, "ct.secondary": _x_ct_secondary,
    "mechanical.diameter": _x_diameter, "ct.accuracy": _x_ct_accuracy, "ct.window": _x_ct_window, "signaling.positions": _x_positions, "signaling.return": _x_return,
    "signaling.key": _x_key, "physical.material": _x_material, "enclosure.holes": _x_holes,
    "network.managed": _x_managed, "network.port_total": _x_port_total, "network.poe": _x_poe, "network.sfp": _x_sfp,
    "network.speed": _x_speed, "io.digital_in": _x_io("in"), "io.digital_out": _x_io("out"),
    "installation.mounting": _x_mounting, "sensor.output": _x_sensor_output,
    "environment.temperature": _x_temperature, "environment.hazardous": _x_hazardous,
}
# Ambiente de uso: lidos em toda família (fora dos pesos). Diferenças viram "atenção" e impedem afirmar intercambialidade.
ENVIRONMENT_CODES = ["protection.ip", "environment.temperature", "environment.hazardous"]
# Atributos que, em texto livre, só são aceitos no título (na descrição costumam aparecer em outro contexto).
TITLE_ONLY = {"function.subtype", "electrical.current", "signaling.positions", "enclosure.holes", "network.port_total",
              "electrical.poles", "mechanical.diameter"}

# Nomes de atributos estruturados (catálogo e especificações publicadas) → atributo da comparação.
CODE_MAP = {
    "display.size": ["display.size"], "display.touch": ["display.touch", "display.touch_tech"],
    "display.resolution": ["display.resolution"], "display.outputs": ["display.outputs", "ports.hdmi"],
    "protection.ip": ["protection.ip"], "compute.cpu.model": ["compute.cpu", "compute.architecture"],
    "compute.ram": ["compute.ram"], "compute.storage": ["compute.storage"], "compute.os": ["compute.os"],
    "ports.usb": ["ports.usb"], "ports.serial": ["ports.serial", "communication.interfaces"],
    "network.ports": ["network.ports", "network.speed", "network.sfp"],
    "communication.protocol": ["communication.protocols", "communication.interfaces"],
    "communication.interface": ["communication.interfaces"],
    "electrical.supply": ["electrical.supply", "electrical.supply_kind"],
    "electrical.supply.type": ["electrical.supply", "electrical.supply_kind"],
    "electrical.voltage.input": ["electrical.supply", "electrical.supply_kind"],
    "electrical.voltage.nominal": ["electrical.supply", "electrical.supply_kind"],
    "electrical.voltage.coil": ["electrical.supply", "electrical.supply_kind"],
    "electrical.voltage.output": ["electrical.voltage_output"],
    "electrical.power": ["electrical.power", "electrical.apparent_power"], "electrical.phases": ["electrical.phases"],
    "electrical.current.nominal": ["electrical.current"], "electrical.contacts": ["electrical.contacts"],
    "electrical.poles": ["electrical.poles"], "physical.diameter": ["mechanical.diameter"],
    "physical.material": ["physical.material"], "installation.mounting": ["installation.mounting"],
    "io.digital.input": ["io.digital_in"], "io.digital.output": ["io.digital_out"],
}
NAME_MAP = {
    "tamanho da tela": ["display.size"], "tela": ["display.size", "display.touch", "display.touch_tech"],
    "polegadas": ["display.size"], "tipo de touch": ["display.touch", "display.touch_tech"],
    "touch": ["display.touch", "display.touch_tech"], "touchscreen": ["display.touch", "display.touch_tech"],
    "resolucao": ["display.resolution"], "resolucao da tela": ["display.resolution"],
    "grau de protecao": ["protection.ip"], "protecao ip": ["protection.ip"], "grau de protecao ip": ["protection.ip"],
    "processador": ["compute.cpu", "compute.architecture"], "cpu": ["compute.cpu", "compute.architecture"],
    "memoria ram": ["compute.ram"], "ram": ["compute.ram"], "armazenamento": ["compute.storage"],
    "sistema operacional": ["compute.os"], "portas usb": ["ports.usb"], "usb": ["ports.usb"],
    "saidas de video": ["display.outputs", "ports.hdmi"], "video": ["display.outputs", "ports.hdmi"],
    "hdmi": ["ports.hdmi"], "portas seriais": ["ports.serial"], "portas com": ["ports.serial"], "com": ["ports.serial"],
    "portas de rede": ["network.ports"], "lan": ["network.ports"], "ethernet": ["network.ports"],
    "protocolo": ["communication.protocols"], "protocolos": ["communication.protocols"],
    "protocolo de comunicacao": ["communication.protocols"], "protocolos de comunicacao": ["communication.protocols"],
    "interface": ["communication.interfaces"], "interfaces de comunicacao": ["communication.interfaces"],
    "alimentacao": ["electrical.supply", "electrical.supply_kind"], "tensao de alimentacao": ["electrical.supply", "electrical.supply_kind"],
    "tipo de alimentacao": ["electrical.supply", "electrical.supply_kind"], "tensao": ["electrical.supply", "electrical.supply_kind"],
    "tensao de entrada": ["electrical.supply", "electrical.supply_kind"], "tensao nominal": ["electrical.supply", "electrical.supply_kind"],
    "tensao de saida": ["electrical.voltage_output"], "potencia": ["electrical.power", "electrical.apparent_power"],
    "fases": ["electrical.phases"], "numero de fases": ["electrical.phases"], "quantidade de fases": ["electrical.phases"],
    "corrente nominal": ["electrical.current"], "primario": ["ct.primary"], "corrente primaria": ["ct.primary"],
    "secundario": ["ct.secondary"], "corrente secundaria": ["ct.secondary"], "relacao": ["ct.primary", "ct.secondary"],
    "relacao de transformacao": ["ct.primary", "ct.secondary"], "nucleo": ["function.subtype"],
    "tipo de nucleo": ["function.subtype"], "contatos": ["electrical.contacts"], "contato": ["electrical.contacts"],
    "diametro": ["mechanical.diameter"], "diametro de furacao": ["mechanical.diameter"],
    "operacao": ["signaling.positions", "signaling.return"], "com chave": ["signaling.key"],
    "material": ["physical.material"], "tipo": ["function.subtype"], "classe de precisao": ["ct.accuracy"],
    "classe de exatidao": ["ct.accuracy"], "tamanho da abertura": ["ct.window"], "janela": ["ct.window"], "gerenciamento": ["network.managed"],
    "total de portas": ["network.port_total"], "tipo de portas": ["network.sfp"], "montagem": ["installation.mounting"],
    "tipo de montagem": ["installation.mounting"], "instalacao": ["installation.mounting"],
    "entradas digitais": ["io.digital_in"], "entrada digital": ["io.digital_in"], "saidas digitais": ["io.digital_out"],
    "saida digital": ["io.digital_out"], "curva": ["breaker.curve"], "curva de disparo": ["breaker.curve"],
    "polos": ["electrical.poles"], "numero de polos": ["electrical.poles"], "saida": ["sensor.output"],
    "interface saida": ["sensor.output"], "furos": ["enclosure.holes"],
    "temperatura de operacao": ["environment.temperature"], "temperatura operacional": ["environment.temperature"],
    "temperatura de trabalho": ["environment.temperature"], "temperatura ambiente": ["environment.temperature"],
    "temperatura": ["environment.temperature"], "certificacao": ["environment.hazardous"],
    "area classificada": ["environment.hazardous"], "certificacao ex": ["environment.hazardous"],
}
# Para estes atributos o valor estruturado já vem "limpo" (sem palavra-chave de contexto).
STRUCTURED_SUPPLY = {"electrical.supply", "electrical.supply_kind"}


WIRELESS = r"wireless|sem fio|enocean|zigbee|bluetooth|radiofrequencia"


def _subtype_values(family, text, title=False):
    rules = SUBTYPES.get(family) or []
    found = [value for value, pattern in rules if re.search(pattern, text)]
    if not found and title and family in DEFAULT_SUBTYPE:
        found = [DEFAULT_SUBTYPE[family]]       # o título declara o tipo (ex.: "IHM 7"" sem CLP integrado)
    if not found: return []
    if family in MULTI_SUBTYPE: return [frozenset(found)]
    if family == "signaling" and re.search(WIRELESS, text):
        return [found[0] + "_sem_fio"]          # transmissor sem fio não substitui contato com fio
    return [found[0]]


def _extract(code, text, family, structured=False, title=False):
    if code == "function.subtype":
        return _subtype_values(family, text, title=title)
    if code in ("electrical.supply", "electrical.supply_kind"):
        if family == "power_supply" and not structured:
            values = [v for v in _voltages(text) if v[2] in ("AC", "ACDC") or v[0] != v[1]]   # entrada: CA ou faixa
        else:
            values = _x_supply(text, True) if (structured or title) else _x_supply(text, False)
        if code == "electrical.supply_kind":
            return sorted({v[2] for v in values if v[2]})
        return values
    if code == "electrical.voltage_output":
        if structured: return sorted({v[0] for v in _voltages(text) if v[0] == v[1]})
        if family == "power_supply":      # no título de fonte, a tensão CC fixa é a de saída
            return sorted({v[0] for v in _voltages(text) if v[2] == "DC" and v[0] == v[1]})
        return []
    extractor = EXTRACTORS.get(code)
    return extractor(text, structured) if extractor else []


def _reduce(code, values):
    """Um valor por atributo; valores distintos na mesma fonte = conflito (não comparado)."""
    values = [v for v in values if v is not None]
    if not values: return None
    if "conflict" in values: return "conflict"
    if code == "compute.cpu":
        models = {v[1] for v in values}
        return values[0] if len(models) == 1 else "conflict"
    if code == "display.touch_tech" and len(set(values)) > 1: return "conflict"
    if code == "physical.material":
        unique = set(values)
        return values[0] if len(unique) == 1 else "conflict"
    if code == "electrical.supply":
        unique = {(lo, hi) for lo, hi, _ in values}
        if len(unique) == 1: return values[0]
        lo, hi = min(v[0] for v in values), max(v[1] for v in values)
        kinds = {v[2] for v in values if v[2]}
        # "9~36V" e "36 V" (limite citado) descrevem a mesma faixa.
        if all(lo <= v[0] and v[1] <= hi for v in values) and any(v[0] == lo and v[1] == hi for v in values):
            return (lo, hi, ("ACDC" if kinds == {"AC", "DC"} else next(iter(kinds)) if kinds else None))
        # "24Vcc | Mín. 18V~24V Máx. 24V~30V": só um valor declara CA/CC; os demais são limiares de ajuste.
        typed = {v for v in values if v[2]}
        if len(typed) == 1 and len(values) > 1:
            return typed.pop()
        return "conflict"
    if code == "signaling.return" and len(set(values)) > 1: return "conflict"
    if code == "protection.ip":      # "IP65/IP69K": o item atende os dois; vale o mais alto
        return max(values, key=lambda v: (v[2], v[3], v.endswith("K")))
    if code == "function.subtype" and isinstance(values[0], frozenset):
        return frozenset().union(*values)
    unique = list(dict.fromkeys(values))
    return unique[0] if len(unique) == 1 else "conflict"


def features(*, family, structured=(), title="", description="", category=""):
    """Atributos normalizados do perfil da família, com a fonte. ``structured``: [(nome/código, valor)].

    Prioridade: valor estruturado > título > descrição. Só são extraídos atributos do perfil da família."""
    profile = PROFILES.get(family) or {}
    codes = profile.get("critical", []) + profile.get("relevant", []) + profile.get("secondary", [])
    codes += [code for code in ENVIRONMENT_CODES if code not in codes]
    result, by_code = {}, {}
    for name, value, code_hint in structured:
        targets = CODE_MAP.get(code_hint or "") or NAME_MAP.get(plain(re.sub(r"^atr[_\s]+", "", name or "", flags=re.I)
                                                                       .replace("_", " ")), [])
        for code in targets:
            if code in codes:
                by_code.setdefault(code, []).append(str(value))
    title_text, description_text = _norm_keep_quotes(title), _norm_keep_quotes(_strip_html(description))
    subtype_text = _norm_keep_quotes(f"{title} {category}")
    layers = [("especificação", by_code), ("título", title_text), ("descrição", description_text)]
    for code in codes:
        for source, content in layers:
            if source == "especificação":
                values = [v for raw in content.get(code) or [] for v in _extract(code, _norm_keep_quotes(raw), family,
                                                                                  structured=True)]
            else:
                if not content or (source == "descrição" and code in TITLE_ONLY): continue
                text = subtype_text if source == "título" and code == "function.subtype" else content
                values = _extract(code, text, family, title=(source == "título"))
            reduced = _reduce(code, values)
            if reduced is None: continue
            result[code] = {"value": reduced, "source": source} if reduced != "conflict" else {"value": None,
                                                                                               "source": source,
                                                                                               "conflict": True}
            break
    subtype = result.get("function.subtype") or {}
    if (family == "signaling" and isinstance(subtype.get("value"), str) and not subtype["value"].endswith("_sem_fio")
            and re.search(WIRELESS, title_text)):
        subtype["value"] += "_sem_fio"          # o tipo estruturado ("Seletora") não diz que o item é sem fio; o título diz
    supply = result.get("electrical.supply") or {}
    if "electrical.supply_kind" in codes and supply.get("value") and supply["value"][2]:
        # CA/CC vem da MESMA tensão escolhida como alimentação (evita misturar com tensões citadas em outro contexto).
        result["electrical.supply_kind"] = {"value": supply["value"][2], "source": supply["source"]}
    return result


def product_features(product, family):
    """Atributos do produto encontrado lidos com o perfil ``family``."""
    specs = [(k, v, None) for k, v in (product.get("specifications") or {}).items() if isinstance(v, (str, int, float))]
    return features(family=family, structured=specs, title=product.get("title") or "",
                    description=product.get("description") or "", category=product.get("category") or "")


_ITEM_CACHE, _ITEM_CACHE_MAX = {}, 20000


def item_features(item, family):
    """Atributos de um item do nosso catálogo (observações estruturadas, título e descrição), só leitura.

    Itens publicados têm ``normalized_hash`` (muda quando o conteúdo muda): a extração é reaproveitada entre produtos."""
    key = (item.get("item_id"), item.get("normalized_hash"), family) if item.get("normalized_hash") else None
    if key and key in _ITEM_CACHE:
        return _ITEM_CACHE[key]
    result = _item_features(item, family)
    if key:
        if len(_ITEM_CACHE) >= _ITEM_CACHE_MAX:
            _ITEM_CACHE.clear()
        _ITEM_CACHE[key] = result
    return result


def _item_features(item, family):
    structured =[(o.get("raw_name") or o.get("canonical_label") or "", o.get("raw_value") or o.get("normalized_value") or "",
                   o.get("attribute_code")) for o in item.get("attribute_observations") or []
                  if o.get("knowledge_state", "known") == "known" and (o.get("raw_value") or o.get("normalized_value"))]
    return features(family=family, structured=structured,
                    title=item.get("title_original") or item.get("name") or item.get("title_search") or "",
                    description=item.get("description_original") or item.get("description") or "",
                    category=item.get("category_original") or item.get("category") or "")


# ------------------------------------------------------------------ comparação de valores
def _ratio(a, b):
    a, b = Decimal(a), Decimal(b)
    if a == b: return Decimal(1)
    if not a or not b: return Decimal(0)
    return min(a, b) / max(a, b)


def _set_match(ours, theirs):
    if ours == theirs: return 1.0
    if not (ours & theirs): return 0.0
    return 0.75 if (ours <= theirs or theirs <= ours) else 0.5


def match_value(code, ours, theirs):
    """1 = igual, 0,5–0,75 = compatível/próximo, 0 = diferente."""
    if code == "display.size":
        diff = abs(Decimal(ours) - Decimal(theirs))
        return 1.0 if diff <= Decimal("0.15") else 0.5 if _ratio(ours, theirs) >= Decimal("0.9") else 0.0
    if code in ("compute.ram", "compute.storage"):
        return 1.0 if ours == theirs else 0.5 if _ratio(ours, theirs) >= Decimal("0.5") else 0.0
    if code in ("electrical.power", "electrical.apparent_power"):
        ratio = _ratio(ours, theirs)
        return 1.0 if ratio >= Decimal("0.95") else 0.5 if ratio >= Decimal("0.75") else 0.0
    if code == "compute.cpu":
        return 1.0 if ours[1] == theirs[1] else 0.5 if ours[0] == theirs[0] else 0.0
    if code == "protection.ip":
        if ours == theirs: return 1.0
        a, b = ours[2:4], theirs[2:4]
        if "X" in a + b: return 0.5
        return 0.75 if (b[0] >= a[0] and b[1] >= a[1]) else 0.5 if a[0] == b[0] else 0.0
    if code == "electrical.supply":
        lo1, hi1, kind1 = ours; lo2, hi2, kind2 = theirs
        if kind1 and kind2 and kind1 != kind2 and "ACDC" not in (kind1, kind2): return 0.0      # CA × CC
        if (lo1, hi1) == (lo2, hi2): return 1.0
        if lo2 <= lo1 and hi1 <= hi2: return 1.0       # o encontrado aceita toda a nossa faixa
        if lo1 <= lo2 and hi2 <= hi1: return 0.75
        if lo1 <= hi2 and lo2 <= hi1: return 0.5
        # Nominais de uma mesma rede (220 × 230 V) diferem menos de 5%: compatíveis, não iguais.
        return 0.75 if lo1 == hi1 and lo2 == hi2 and _ratio(lo1, lo2) >= Decimal("0.95") else 0.0
    if code == "electrical.supply_kind":
        return 1.0 if ours == theirs or "ACDC" in (ours, theirs) else 0.0
    if code == "electrical.contacts":
        if ours == theirs: return 1.0
        kinds = lambda v: v[1] if v[0] == "kinds" else frozenset(k for k, n in (("NA", v[1]), ("NF", v[2])) if n)
        return 0.5 if kinds(ours) == kinds(theirs) else 0.0
    if code == "physical.material":
        if ours == theirs: return 1.0
        if {ours, theirs} <= METALS: return 0.75 if "metal" in (ours, theirs) else 0.5   # "metálico" × alumínio: compatível
        return 0.5 if {ours, theirs} == {"plastico", "policarbonato"} else 0.0
    if code == "function.subtype":
        if isinstance(ours, frozenset) or isinstance(theirs, frozenset):
            ours = ours if isinstance(ours, frozenset) else frozenset([ours])
            theirs = theirs if isinstance(theirs, frozenset) else frozenset([theirs])
            return _set_match(ours, theirs)
        return 1.0 if ours == theirs else 0.5 if frozenset((ours, theirs)) in SUBTYPE_COMPAT else 0.0
    if isinstance(ours, frozenset) and isinstance(theirs, frozenset):
        return _set_match(ours, theirs)
    return 1.0 if ours == theirs else 0.0


def _fmt(value):
    return format(Decimal(value).normalize(), "f").replace(".", ",") if isinstance(value, Decimal) else str(value)


UNITS = {"display.size": '"', "compute.ram": " GB", "compute.storage": " GB", "electrical.power": " W",
         "electrical.apparent_power": " VA", "electrical.current": " A", "ct.primary": " A", "mechanical.diameter": " mm",
         "ct.window": " mm", "electrical.voltage_output": " V"}


VALUE_LABELS = {
    # função principal
    "seletora": "Seletora", "emergencia": "Botão de emergência", "botao": "Botão", "botao_touch": "Botão touch",
    "sinaleiro": "Sinaleiro", "coluna_luminosa": "Coluna luminosa", "sirene": "Sirene", "joystick": "Joystick",
    "bipartido": "Bipartido", "janela": "Janela (núcleo fechado)", "rogowski": "Rogowski/flexível", "barra": "Barra",
    "caixa_botoeira": "Caixa de botoeira", "braco": "Braço de suporte", "gabinete": "Gabinete", "io_remoto": "I/O remoto",
    "expansao": "Módulo de expansão", "cpu": "CPU", "soft_starter": "Soft starter", "servo_motor": "Servomotor",
    "servo_drive": "Servo drive", "inversor": "Inversor de frequência", "conversor_midia": "Conversor de mídia",
    "servidor_serial": "Servidor serial", "roteador_modem": "Roteador/modem", "gateway": "Gateway", "encoder": "Encoder",
    "indutivo": "Indutivo", "capacitivo": "Capacitivo", "fotoeletrico": "Fotoelétrico", "ultrassonico": "Ultrassônico",
    "magnetico": "Magnético", "temperatura": "Temperatura", "pressao": "Pressão", "tensao": "Tensão", "corrente": "Corrente",
    "fase": "Fase", "frequencia": "Frequência", "cortina_luz": "Cortina de luz", "scanner": "Scanner de segurança",
    "intertravamento": "Intertravamento", "online": "Online (dupla conversão)", "interativo": "Interativo",
    "servidor_rack": "Servidor rack", "computador_box": "Box PC", "ihm": "IHM", "ihm_clp": "IHM com CLP integrado",
    "prensa_cabo": "Prensa-cabo", "conector": "Conector", "borne": "Borne/terminal", "cabo": "Cabo",
    # valores
    "fixa": "Fixa", "retorno": "Com retorno", "resistivo": "Resistivo",
    "plastico": "Plástico", "aluminio": "Alumínio", "inox": "Inox", "aco": "Aço", "zamak": "Zamak", "metal": "Metálico",
    "policarbonato": "Policarbonato", "windows": "Windows", "windows_ce": "Windows CE", "linux": "Linux",
    "android": "Android", "sem_so": "Sem sistema operacional", "hdmi": "HDMI", "displayport": "DisplayPort", "vga": "VGA",
    "dvi": "DVI", "usb-c": "USB-C", "modbus": "Modbus", "modbus_rtu": "Modbus RTU", "modbus_tcp": "Modbus TCP",
    "profinet": "PROFINET", "profibus": "PROFIBUS", "ethernet_ip": "EtherNet/IP", "ethercat": "EtherCAT",
    "canopen": "CANopen", "devicenet": "DeviceNet", "io_link": "IO-Link", "opc_ua": "OPC UA", "mqtt": "MQTT",
    "bacnet": "BACnet", "hart": "HART", "cc_link": "CC-Link", "rs232": "RS-232", "rs485": "RS-485", "rs422": "RS-422",
    "can": "CAN", "ethernet": "Ethernet", "wifi": "Wi-Fi", "celular": "Celular (4G/LTE)", "bluetooth": "Bluetooth",
    "zigbee": "Zigbee", "lora": "LoRa", "din": "Trilho DIN", "painel": "Painel", "vesa": "VESA", "rack": "Rack",
    "parede": "Parede", "open_frame": "Open frame", "atx": "ATX", "pnp": "PNP", "npn": "NPN", "arm": "ARM",
}


def _label(value):
    text = str(value)
    if text.endswith("_sem_fio"):
        return _label(text[:-len("_sem_fio")]) + " sem fio"
    return VALUE_LABELS.get(text, text.replace("_", " "))


def display(code, value):
    if value is None: return "não informado"
    if isinstance(value, bool): return "Sim" if value else "Não"
    if isinstance(value, frozenset): return ", ".join(sorted(_label(v) for v in value)) or "—"
    if isinstance(value, str) and code not in ("display.resolution", "protection.ip", "ct.secondary", "network.speed",
                                               "electrical.supply_kind"):
        return _label(value)
    if code in UNITS: return _fmt(value) + UNITS[code]
    if code == "compute.cpu":
        text = " ".join(w.capitalize() if w.isalpha() else w.upper() for w in value[1].split())
        return re.sub(r"\bI([3579])-", r"i\1-", text).replace("I.MX", "i.MX")
    if code == "ct.accuracy": return "Classe " + _fmt(value)
    if code == "electrical.supply":
        lo, hi, kind = value
        kind = {"AC": " CA", "DC": " CC", "ACDC": " CA/CC"}.get(kind, "")
        return (f"{_fmt(lo)} V" if lo == hi else f"{_fmt(lo)}–{_fmt(hi)} V") + kind
    if code == "electrical.supply_kind": return {"AC": "CA", "DC": "CC", "ACDC": "CA/CC"}.get(value, value)
    if code == "electrical.contacts":
        return (f"{value[1]}NA" * bool(value[1]) + ("+" if value[1] and value[2] else "") + f"{value[2]}NF" * bool(value[2])) \
            if value[0] == "counts" else "/".join(sorted(value[1]))
    if code == "electrical.phases": return {1: "Monofásico", 2: "Bifásico", 3: "Trifásico"}.get(value, str(value))
    return str(value).replace("_", " ")


def _result_label(match, blocker):
    if match >= 1: return "igual"
    if match > 0: return "compatível"
    return "impede equivalência" if blocker else "diferente"


def profile_for(product_family_id, item_family_id):
    family = product_family_id if product_family_id in PROFILES else item_family_id if item_family_id in PROFILES else None
    return family, (PROFILES.get(family) if family else None)


class Comparator:
    """Compara um produto encontrado com vários itens do catálogo, reaproveitando a extração de atributos."""

    def __init__(self, product):
        self.product = product
        self.family = product_family(product)
        self._product_cache = {}

    def product_attributes(self, family):
        if family not in self._product_cache:
            self._product_cache[family] = product_features(self.product, family) if family else {}
        return self._product_cache[family]

    def compare(self, item):
        i_family = item_family(item)
        family, _ = profile_for(self.family, i_family)
        return compare_features(self.family, self.product_attributes(family), i_family,
                                item_features(item, family) if family else {})


def compare(product, item):
    return Comparator(product).compare(item)


def compare_features(p_family, p_attrs, i_family, i_attrs):
    """Compara família e atributos do produto encontrado (p_*) com os de um item nosso (i_*)."""
    family, profile = profile_for(p_family, i_family)
    labels = family_labels()
    rows, blockers, missing = [], [], []
    weight_sum = match_sum = 0.0
    profile_weight = compared_weight = critical_weight = critical_compared = 0.0
    family_match = None
    if p_family != "unknown" and i_family != "unknown":
        family_match = 1.0 if p_family == i_family else 0.5 if frozenset((p_family, i_family)) in ADJACENT else 0.0
        weight_sum += FAMILY_WEIGHT; match_sum += FAMILY_WEIGHT * family_match
        rows.append({"code": "family", "label": ATTRIBUTE_LABELS["family"], "tier": "critical", "weight": FAMILY_WEIGHT,
                     "ours": labels.get(i_family, i_family), "theirs": labels.get(p_family, p_family),
                     "match": family_match, "result": _result_label(family_match, family_match == 0)})
        if family_match == 0:
            blockers.append(f"Função principal diferente: nosso item é {labels.get(i_family, i_family)}, "
                            f"o encontrado é {labels.get(p_family, p_family)}.")
    if profile and family_match != 0:
        for tier in ("critical", "relevant", "secondary"):
            for code in profile.get(tier, []):
                weight = TIER_WEIGHTS[tier]
                profile_weight += weight
                critical_weight += weight if tier == "critical" else 0
                ours, theirs = i_attrs.get(code), p_attrs.get(code)
                if not ours or not theirs or ours.get("conflict") or theirs.get("conflict"):
                    if tier != "secondary":
                        reason = "valores conflitantes na fonte" if (ours or {}).get("conflict") or (theirs or {}).get("conflict") \
                            else "não informado " + ("nos dois" if not ours and not theirs else "no nosso item" if not ours else "no produto encontrado")
                        missing.append({"code": code, "label": ATTRIBUTE_LABELS.get(code, code), "tier": tier,
                                        "ours": display(code, (ours or {}).get("value")),
                                        "theirs": display(code, (theirs or {}).get("value")), "reason": reason})
                    continue
                match = match_value(code, ours["value"], theirs["value"])
                blocker = match == 0 and code in profile.get("blockers", [])
                weight_sum += weight; match_sum += weight * match; compared_weight += weight
                critical_compared += weight if tier == "critical" else 0
                rows.append({"code": code, "label": ATTRIBUTE_LABELS.get(code, code), "tier": tier, "weight": weight,
                             "ours": display(code, ours["value"]), "theirs": display(code, theirs["value"]),
                             "ours_source": ours["source"], "theirs_source": theirs["source"],
                             "match": match, "result": _result_label(match, blocker)})
                if blocker:
                    blockers.append(f"{ATTRIBUTE_LABELS.get(code, code)}: nosso {display(code, ours['value'])} × "
                                    f"encontrado {display(code, theirs['value'])}.")
    similarity = round(match_sum / weight_sum, 4) if weight_sum else None
    coverage = round(compared_weight / profile_weight, 4) if profile_weight else 0.0
    critical_coverage = round(critical_compared / critical_weight, 4) if critical_weight else 0.0
    critical_rows = [r for r in rows if r["tier"] == "critical" and r["code"] != "family"]
    compared_codes = {r["code"] for r in rows}
    subtypes = {str(side.get("function.subtype", {}).get("value") or "").removesuffix("_sem_fio") for side in (p_attrs, i_attrs)}
    required = REQUIRED.get(family, []) + [code for subtype in subtypes for code in REQUIRED_BY_SUBTYPE.get(subtype, [])]
    required_missing = [code for code in dict.fromkeys(required) if code not in compared_codes]
    if family_match == 0:
        level = "different_function"
    elif blockers:
        level = "incompatible"
    elif (family_match == 1 and profile and critical_rows and all(r["match"] >= 1 for r in critical_rows)
          and not required_missing and critical_coverage >= EQUIVALENCE_MIN_CRITICAL_COVERAGE
          and (similarity or 0) >= EQUIVALENCE_MIN_SIMILARITY):
        level = "functional_equivalence"
    elif (profile and critical_rows and all(r["match"] >= POSSIBLE_MIN_MATCH for r in critical_rows)
          and (similarity or 0) >= EQUIVALENCE_MIN_SIMILARITY
          and (family_match == 1 or (family_match is None and len(critical_rows) >= 2
                                     and critical_coverage >= EQUIVALENCE_MIN_CRITICAL_COVERAGE
                                     and (family not in DEFINING or DEFINING[family] & compared_codes)))):
        # Nada diverge no que define o produto, mas falta dado (ou há só proximidade): candidato a validar, não descartado.
        level = "possible_equivalence"
    elif (similarity is not None and compared_weight and similarity >= SIMILARITY_MIN
          and (family_match or critical_coverage >= EQUIVALENCE_MIN_CRITICAL_COVERAGE)):
        # Item sem família identificada só é "similar" se os atributos críticos do perfil foram comparados.
        level = "technical_similarity"
    elif family_match and not compared_weight:
        level = "same_category"
    elif similarity is None:
        level = "insufficient"
    else:
        level = "low_similarity"
    attention = environment_notes(p_attrs, i_attrs) if family_match != 0 else []
    rank_level = level        # o par é escolhido pela correspondência técnica; o ambiente só qualifica o resultado
    if attention and level == "functional_equivalence":
        # Mesma função, mas não intercambiável no mesmo ambiente sem conferir: segue candidato, com validação pendente.
        level = "possible_equivalence"
    rows.sort(key=lambda r: (r["code"] != "family", ["critical", "relevant", "secondary"].index(r["tier"]), -r["weight"]))
    # evidence = soma dos pesos que coincidem: entre itens do mesmo nível, vence o que tem MAIS atributos confirmados.
    return {"level": level, "label": LEVELS[level], "similarity": similarity, "coverage": coverage,
            "evidence": round(match_sum, 3),
            "critical_coverage": critical_coverage, "profile": family, "profile_label": (profile or {}).get("label")
            or "Sem perfil técnico definido", "attributes": rows[:12], "blockers": blockers, "missing": missing[:8],
            "required_missing": [ATTRIBUTE_LABELS.get(code, code) for code in required_missing], "attention": attention,
            "rank_level": rank_level}


def _ip_lower(ours, theirs):
    """True quando o encontrado protege menos que o nosso em sólidos ou em líquidos (IPX não é comparado)."""
    a, b = ours[2:4], theirs[2:4]
    return any(x != "X" and y != "X" and y < x for x, y in zip(a, b))


def environment_notes(p_attrs, i_attrs):
    """Diferenças de ambiente de uso (grau de proteção, temperatura, área classificada) que pedem conferência."""
    value = lambda attrs, code: (attrs.get(code) or {}).get("value")
    notes = []
    ours, theirs = value(i_attrs, "protection.ip"), value(p_attrs, "protection.ip")
    if ours and theirs and _ip_lower(ours, theirs):
        notes.append(f"Grau de proteção inferior ao nosso ({ours} × {theirs}): confirmar o ambiente de instalação")
    ours, theirs = value(i_attrs, "environment.temperature"), value(p_attrs, "environment.temperature")
    if ours and theirs and (theirs[0] > ours[0] or theirs[1] < ours[1]):
        notes.append(f"Faixa de temperatura menor que a nossa ({ours[0]}~{ours[1]} °C × {theirs[0]}~{theirs[1]} °C)")
    if value(i_attrs, "environment.hazardous") and not value(p_attrs, "environment.hazardous"):
        notes.append("Nosso item é para área classificada (Ex/ATEX); o encontrado não informa certificação")
    return notes


def summary(comparison, name):
    """Frase curta e verificável para a justificativa da comparação."""
    level = comparison["level"]
    rows = comparison["attributes"]
    equal = [r["label"].lower() for r in rows if r["tier"] == "critical" and r["match"] >= 1 and r["code"] != "family"]
    diff_secondary = [r["label"] for r in rows if r["tier"] == "secondary" and r["match"] < 1]
    if level == "functional_equivalence":
        text = f"Equivalência funcional com “{name}” ({comparison['profile_label']}): " + ", ".join(equal) + " coincidem"
        if diff_secondary:
            text += "; diferenças só em atributos secundários (" + ", ".join(diff_secondary) + ")"
        return text + "."
    if level == "possible_equivalence":
        text = (f"Possível equivalência com “{name}” ({comparison['profile_label']}): "
                + (", ".join(equal) + " coincidem" if equal else "mesma categoria"))
        close = [r["label"].lower() for r in rows if r["tier"] == "critical" and 0 < r["match"] < 1]
        if close: text += "; " + ", ".join(close) + " próximos"
        pending = [m.lower() for m in comparison.get("required_missing") or []] or                   [m["label"].lower() for m in comparison.get("missing") or [] if m["tier"] == "critical"]
        if pending: text += "; validar " + ", ".join(pending)
        if comparison.get("attention"): text += "; atenção: " + "; ".join(n[0].lower() + n[1:] for n in comparison["attention"])
        return text + "."
    if level == "incompatible":
        return f"“{name}” é da mesma categoria, mas há incompatibilidade: " + " ".join(comparison["blockers"])
    if level == "technical_similarity":
        pct = round((comparison["similarity"] or 0) * 100)
        text = (f"Item mais próximo: “{name}” — similaridade técnica {pct}% com cobertura de "
                f"{round(comparison['coverage'] * 100)}% dos atributos do perfil {comparison['profile_label']}")
        differences = [r["label"].lower() for r in rows if r["tier"] == "critical" and r["match"] < 1]
        if differences:
            text += "; difere em " + ", ".join(differences)
        elif comparison.get("required_missing"):
            text += "; sem " + ", ".join(m.lower() for m in comparison["required_missing"]) + " não há como afirmar equivalência"
        return text + "."
    if level == "same_category":
        return f"Item da mesma categoria: “{name}”, sem atributos técnicos comuns suficientes para comparar."
    return ""


# ------------------------------------------------------------------ consultas de equivalência (busca orientada por pesos)
QUERY_SKIP_SUBTYPES = set(DEFAULT_SUBTYPE.values())    # "IHM"/"Box PC" já estão na frase de tipo
# Como as lojas escrevem a função na busca (o rótulo de tela pode ter explicações entre parênteses).
QUERY_SUBTYPES = {"janela": "janela", "rogowski": "rogowski flexível", "caixa_botoeira": "caixa botoeira",
                  "ihm_clp": "com clp integrado", "emergencia": "botão de emergência", "botao": "botão",
                  "io_remoto": "i/o remoto", "expansao": "módulo de expansão", "inversor": "inversor de frequência",
                  "online": "online", "servidor_rack": "rack"}
PHASE_WORDS = {1: "monofásico", 2: "bifásico", 3: "trifásico"}


def query_term(code, value):
    """Termo de busca para o valor de um atributo CRÍTICO (texto como as lojas anunciam); "" = não ajuda a buscar."""
    if value is None: return ""
    if code == "function.subtype":
        if isinstance(value, frozenset): return " e ".join(sorted(_label(v).lower() for v in value))
        if value in QUERY_SKIP_SUBTYPES: return ""
        if value.endswith("_sem_fio"): return query_term(code, value[:-len("_sem_fio")]) + " sem fio"
        return QUERY_SUBTYPES.get(value) or _label(value).lower()
    if code == "display.size": return f"{_fmt(value)} polegadas"
    if code == "display.touch": return "touch" if value else "sem touch"
    if code == "display.touch_tech": return f"touch {value}"
    if code == "compute.architecture": return "arm" if value == "arm" else ""
    if code == "compute.cpu": return value[1]
    if code == "mechanical.diameter": return f"{_fmt(value)}mm"
    if code == "signaling.positions": return f"{value} posições"
    if code == "signaling.return": return "com retorno" if value == "retorno" else "fixa"
    if code == "signaling.key": return "com chave" if value else ""
    if code == "enclosure.holes": return f"{value} furos"
    if code == "electrical.supply":
        lo, hi, kind = value
        return f"{_fmt(lo)}{ {'AC': 'vca', 'DC': 'vcc'}.get(kind, 'v') }" if lo == hi else ""
    if code == "network.managed": return "gerenciável" if value else "não gerenciável"
    if code == "network.port_total": return f"{value} portas"
    if code == "network.speed": return {"1G": "gigabit", "10G": "10g", "100M": "fast ethernet"}.get(value, "")
    if code in ("communication.protocols", "communication.interfaces", "sensor.output", "compute.os"):
        return " ".join(_label(v).lower() for v in sorted(value)[:2])
    if code == "electrical.power":
        return f"{_fmt(Decimal(value) / 1000)}kw" if Decimal(value) >= 1000 else f"{_fmt(value)}w"
    if code == "electrical.apparent_power": return f"{_fmt(value)}va"
    if code == "electrical.voltage_output": return f"{_fmt(value)}v"
    if code == "electrical.current": return f"{_fmt(value)}a"
    if code == "electrical.poles": return f"{value} polos"
    if code == "breaker.curve": return f"curva {str(value).lower()}"
    if code == "electrical.phases": return PHASE_WORDS.get(value, "")
    if code == "electrical.contacts": return display(code, value).lower()
    return ""


def anchor_terms(family, attrs):
    """Combinação dos atributos CRÍTICOS de um item nosso, na ordem de importância do perfil, como termos de busca.

    Atributos secundários (USB, HDMI, conectores) nunca entram: a busca procura a mesma FUNÇÃO de outro fabricante."""
    profile = PROFILES.get(family) or {}
    terms = []
    primary, secondary = (attrs.get("ct.primary") or {}).get("value"), (attrs.get("ct.secondary") or {}).get("value")
    for code in profile.get("critical", []):
        item = attrs.get(code) or {}
        if item.get("conflict") or item.get("value") is None: continue
        if code == "ct.primary" and secondary:
            terms.append(("ct.ratio", f"{primary}/{secondary.lower()}")); continue
        if code == "ct.secondary" and primary: continue
        term = query_term(code, item["value"])
        if code == "display.touch" and "display.touch_tech" in attrs and attrs["display.touch_tech"].get("value"):
            continue                       # "touch resistivo" já diz que tem touch
        if code == "signaling.return" and (attrs.get("function.subtype") or {}).get("value") in ("botao", "emergencia"):
            continue                       # botão de pulso/emergência: o retorno é implícito no tipo
        if term: terms.append((code, term))
    return tuple(terms)


COLORS = frozenset("verde vermelho vermelha azul amarelo amarela preto preta branco branca cinza laranja".split())
ACCESSORY_PHRASE = re.compile(r"^(kit|acessorio|acessorios|suporte|braco|cabo|tampa|plaqueta|etiqueta|adaptador|moldura|"
                              r"protetor|capa|base|chave reserva|refil|lampada)\b")


def anchor_phrase(phrase, banned=()):
    """Frase de tipo do arquétipo sem cor nem marca/linha; "" para acessórios (kit, suporte, cabo…)."""
    if ACCESSORY_PHRASE.match(plain(phrase)): return ""
    return " ".join(w for w in phrase.split() if plain(w) not in COLORS and plain(w) not in banned)


def compose_query(phrase, terms, max_words=9):
    """Frase de tipo + termos críticos, sem repetir palavras já presentes."""
    words = phrase.split()
    for _, term in terms:
        term_words = term.split()
        present = {plain(w) for w in words}
        if all(plain(w) in present for w in term_words) or len(words) + len(term_words) > max_words: continue
        words += term_words
    return " ".join(words)
