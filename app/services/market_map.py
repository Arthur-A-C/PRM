"""Mapa competitivo do Dashboard: presença dos nossos produtos em cada catálogo externo.

Fonte única: a execução PUBLICADA do Comparador de catálogos (``cmp_runs.counts``, já agregada por fonte × família ×
estado). Inclui todas as fontes externas que a execução contém — e-commerces concorrentes (Eco, Dimensional) e
catálogos oficiais de fabricantes coletados pelo Radar (SinceVision, BEA). Somente leitura, sem consulta pesada.

Cada registro externo tem um único estado final no Comparador; aqui os estados são agrupados em três parcelas:

* ``temos``    — igual ou equivalente no nosso catálogo: confirmado (mesmo item / alternativa validada) ou provável
                 (candidato encontrado pelas regras, ainda a validar por uma pessoa);
* ``lacuna``   — não temos: família presente sem configuração compatível, família ausente do nosso catálogo, ou área
                 fora do foco atual (domínio sem nenhum produto nosso);
* ``pendente`` — classificação inconclusiva: dados insuficientes, nenhum candidato recuperado ou família não identificada.

Registros de teste/fora do comercial (``excluido``) ficam fora das parcelas e são informados à parte.
"""
from __future__ import annotations

from collections import defaultdict

BUCKETS = ("temos", "lacuna", "pendente")
STATE_BUCKET = {
    "coberto_mesmo_item": ("temos", "confirmado"),
    "coberto_alternativa": ("temos", "confirmado"),
    "candidato_a_validar": ("temos", "a_validar"),
    "possivel_lacuna_configuracao": ("lacuna", "configuracao"),
    "possivel_lacuna_familia": ("lacuna", "familia"),
    "fora_de_foco": ("lacuna", "fora_do_foco"),
    "inconclusivo": ("pendente", "inconclusivo"),
    "sem_candidato": ("pendente", "sem_candidato"),
    "classificacao_pendente": ("pendente", "classificacao_pendente"),
}
BUCKET_STATES = {b: sorted(s for s, (bucket, _) in STATE_BUCKET.items() if bucket == b) for b in BUCKETS}
PARTS = {"temos": ("confirmado", "a_validar"), "lacuna": ("configuracao", "familia", "fora_do_foco"),
         "pendente": ("inconclusivo", "sem_candidato", "classificacao_pendente")}
PENDING_FAMILY = "(classificação pendente)"
OWN_CODES = ("portwell", "choice")
MANUFACTURERS = ("sincevision", "beasensors-asia")
NAMES = {"portwell": "Portwell", "choice": "Choice", "eco": "Eco Automação", "dimensional": "Dimensional",
         "sincevision": "SinceVision", "beasensors-asia": "BEA Sensors"}
SOURCE_ORDER = ("eco", "dimensional", "sincevision", "beasensors-asia")

# Rótulos legíveis para os identificadores de família do Comparador (sem acentos no vocabulário dos pacotes).
WORDS = {"acao": "ação", "acessorio": "acessório", "acessorios": "acessórios", "acionador": "acionador", "alimentacao": "alimentação",
         "analisador": "analisador", "aplicacao": "aplicação", "automacao": "automação", "botao": "botão", "camera": "câmera",
         "cientifica": "científica", "comunicacao": "comunicação", "condicoes": "condições", "conexao": "conexão",
         "configuracao": "configuração", "contato": "contato", "controlador": "controlador", "conversor": "conversor",
         "corrente": "corrente", "deslocamento": "deslocamento", "diferencial": "diferencial", "eletrica": "elétrica",
         "eletricas": "elétricas", "eletrico": "elétrico", "eletricos": "elétricos", "eletronica": "eletrônica",
         "eletronicos": "eletrônicos", "emergencia": "emergência", "energia": "energia", "estacao": "estação",
         "fluorescente": "fluorescente", "halogena": "halógena", "harmonico": "harmônico", "identificacao": "identificação",
         "iluminacao": "iluminação", "ilhos": "ilhós", "industria": "indústria", "infraestrutura": "infraestrutura",
         "instalacao": "instalação", "involucro": "invólucro", "isolacao": "isolação", "luminaria": "luminária",
         "maos": "mãos", "medicao": "medição", "memoria": "memória", "modulo": "módulo", "multimetros": "multímetros",
         "optica": "óptica", "optico": "óptico", "painel": "painel", "paineis": "painéis", "partida": "partida",
         "perfilometro": "perfilômetro", "pilhas": "pilhas", "placa": "placa", "porta": "porta", "potencia": "potência",
         "processador": "processador", "protecao": "proteção", "publica": "pública", "reativos": "reativos",
         "rele": "relé", "remota": "remota", "residenciais": "residenciais", "residual": "residual", "robo": "robô",
         "seguranca": "segurança", "sinalizacao": "sinalização", "tensao": "tensão", "transmissao": "transmissão",
         "ventilacao": "ventilação", "video": "vídeo", "visao": "visão", "rogowski": "Rogowski", "ihm": "IHM", "clp": "CLP",
         "automatica": "automática", "valvula": "válvula", "eletronico": "eletrônico", "metalico": "metálico", "plastico": "plástico", "trifasico": "trifásico", "monofasico": "monofásico", "fusivel": "fusível", "potenciometro": "potenciômetro", "lampada": "lâmpada", "calcado": "calçado", "cabeca": "cabeça", "respiratoria": "respiratória", "ergonomica": "ergonômica", "eletrica_": "elétrica", "termografica": "termográfica", "chuveiro": "chuveiro", "passagem": "passagem", "plugues": "plugues", "estrutural": "estrutural", "nobreak": "nobreak", "multimetro": "multímetro", "ultrassonico": "ultrassônico", "magnetico": "magnético", "eletroduto": "eletroduto", "perimetral": "perimetral", "cor": "cor", "borda": "borda", "io": "I/O", "cnc": "CNC", "ra": "RA", "ram": "RAM", "cftv": "CFTV", "led": "LED", "epi": "EPI", "agv": "AGV"}


def family_label(family_id: str) -> str:
    if not family_id or family_id == PENDING_FAMILY:
        return "Classificação pendente"
    words = [WORDS.get(w, w) for w in family_id.split("_")]
    text = " ".join(words)
    return text[:1].upper() + text[1:]


def _empty():
    return {"total": 0, **{b: 0 for b in BUCKETS}, "partes": {b: dict.fromkeys(PARTS[b], 0) for b in BUCKETS}, "excluidos": 0}


def _add(cell, states: dict):
    for state, n in (states or {}).items():
        n = int(n or 0)
        if state == "excluido":
            cell["excluidos"] += n
            continue
        bucket, part = STATE_BUCKET.get(state, ("pendente", "inconclusivo"))   # estado desconhecido nunca vira "temos"
        cell[bucket] += n
        cell["partes"][bucket][part] += n
        cell["total"] += n


def _percent(cell):
    total = cell["total"]
    cell["pct"] = {b: round(100 * cell[b] / total, 1) if total else 0.0 for b in BUCKETS}
    return cell


def _ordered(codes):
    return sorted(codes, key=lambda c: (SOURCE_ORDER.index(c) if c in SOURCE_ORDER else len(SOURCE_ORDER), c))


def build(run) -> dict | None:
    """Agrega a execução publicada; ``None`` quando não há execução (o Dashboard mantém a visão anterior)."""
    if run is None:
        return None
    counts = run.counts or {}
    sources_info = counts.get("fontes") or {}
    by_source = defaultdict(_empty)
    families = defaultdict(lambda: {"own": 0, "own_by_source": defaultdict(int), "ext": defaultdict(_empty)})
    for row in counts.get("matriz") or []:
        family = row.get("family") or PENDING_FAMILY
        states = row.get("estados") or {}
        if row.get("direction") == "proprio":
            active = sum(int(n or 0) for s, n in states.items() if s != "excluido")
            families[family]["own"] += active
            families[family]["own_by_source"][row.get("source")] += active
            continue
        if row.get("direction") != "externo":
            continue
        source = row.get("source")
        _add(by_source[source], states)
        _add(families[family]["ext"][source], states)
    external = _ordered(by_source)
    total = _empty()
    for code in external:
        for state_bucket in BUCKETS:
            total[state_bucket] += by_source[code][state_bucket]
            for part, n in by_source[code]["partes"][state_bucket].items():
                total["partes"][state_bucket][part] += n
        total["total"] += by_source[code]["total"]
        total["excluidos"] += by_source[code]["excluidos"]
    sources = []
    for code in external:
        info = sources_info.get(code) or {}
        sources.append({"code": code, "name": NAMES.get(code, code),
                        "origin": "fabricante" if code in MANUFACTURERS else "ecommerce",
                        "rejected": int(info.get("rejeitados") or 0), "read": int(info.get("lidos") or 0),
                        **_percent(by_source[code])})
    own_total = sum(f["own"] for fid, f in families.items() if fid != PENDING_FAMILY)
    family_rows = []
    for fid, f in families.items():
        ext = {code: _percent(cell) for code, cell in f["ext"].items()}
        if not f["own"] and not any(c["total"] for c in ext.values()):
            continue
        family_rows.append({"id": fid, "label": family_label(fid), "pending": fid == PENDING_FAMILY, "own": f["own"],
                            "own_by_source": dict(f["own_by_source"]), "ext": ext})
    family_rows.sort(key=lambda r: (r["pending"], -(r["own"] + sum(c["total"] for c in r["ext"].values())), r["label"]))
    finished = run.finished_at
    return {"run_id": str(run.id), "finished_at": finished.isoformat() if finished else None,
            "own_names": [NAMES[c] for c in OWN_CODES if c in sources_info],
            "own_total": own_total, "sources": sources, "all": _percent(total), "families": family_rows,
            "missing": [c for c in MANUFACTURERS if c not in sources_info],
            "bucket_states": BUCKET_STATES}


def for_organization(db, organization_id):
    from app.services.catalog_comparison.store import latest_run
    return build(latest_run(db, organization_id))
