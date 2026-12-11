"""Ficha comercial do fornecedor (referência: planilha PPRM03 - CARDS, aba "Analítico Geral").

Onde os dados ficam (sem migration: `suppliers.data` já é JSON):
- campos que JÁ existiam continuam nas mesmas chaves de `data`: país (`country`), site (`website`), e-mail (`email`),
  segmento/principal produto (`segment`), próxima ação com data (`next_action`/`next_action_date`), responsável
  (`responsible_user_id`) e contatos (tabela de contatos);
- os campos novos ficam em `data["commercial"]`, chave de sistema: a edição geral da ficha (PUT) não a apaga.

Regras (decididas a partir da planilha, sem inventar significado):
- vazio = ainda não avaliado (None). "Não informado" é um valor explícito, diferente de vazio;
- valor desconhecido na importação NUNCA vira "Não": fica vazio, com aviso e o texto original guardado em `original`;
- Classificação preserva o código da planilha (P, I, R, VIP…). A legenda não define essas siglas: nada é traduzido;
- Score do parceiro, Grau de importância e Fase são independentes: nenhum calcula o outro, nada aprova fornecedor;
- BU direcionada é só classificação comercial: não altera organização, responsável nem permissões;
- Programação: a planilha traz um número sem legenda (46327, que coincide com o número de série de data do Excel
  para 01/11/2026). Guardamos o texto original, sem impor tipo; a interpretação como data é só uma dica exibida.
"""
import json
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException

BUS = {"choice": "Choice", "sag": "SAG", "portwell": "Portwell", "multiplas": "Múltiplas BUs", "a_definir": "A definir"}
IMPORTANCE = {1: "Máxima prioridade", 2: "Alta importância", 3: "Importância média", 4: "Importância menor", 5: "Importância menor"}
POTENTIAL = {"alto": "Alto", "medio": "Médio", "verificar": "Verificar", "baixo": "Baixo"}
POTENTIAL_LEGEND = {"alto": "Alta demanda identificada no Brasil — NBO > 6 meses", "medio": "Demanda moderada ou nicho específico",
                    "verificar": "Aplicabilidade ainda não clara — requer análise aprofundada", "baixo": "Baixa aderência ao portfólio atual"}
TRISTATE = {"sim": "Sim", "nao": "Não", "nao_informado": "Não informado"}
GIRO = {"G": "G", "N": "N", "nao_informado": "Não informado"}
STATUS = {"novo": "Novo", "identificado": "Identificado", "inicio": "Início", "em_andamento": "Em andamento",
          "parado": "Parado", "pausado": "Pausado"}
STATUS_LEGEND = {"em_andamento": "Contato ativo, negociações em curso", "inicio": "Primeiro contato realizado, ainda sem proposta formal",
                 "identificado": "Empresa identificada, ainda sem contato formal", "novo": "Recém-adicionada ao pipeline — ação inicial necessária",
                 "parado": "Sem avanço — reavaliar abordagem ou descontinuar", "pausado": "Aguardando condições internas/externas para retomar"}
MATURITY = {"madura": "Madura", "scale_up": "Scale-up", "startup": "Startup", "emergente": "Emergente"}
# Códigos encontrados na planilha. A legenda não os define: exibidos como estão, sem significado inventado.
KNOWN_CLASSIFICATIONS = ("P", "I", "R", "VIP")
CLASSIFICATION = re.compile(r"^[A-Z0-9][A-Z0-9+\-]{0,9}$")
# Nomes de fase exatamente como aparecem na planilha (aba Analítico Geral e títulos da aba Plano de Ação). Só sugestões.
SHEET_PHASES = ("Fase 1 - Ação imediata (0–3 meses)", "Fase 2 - Próximos 6 meses", "Fase 3 - No semestre (prioridade complementar)",
                "Fase 5 - Potencial parceria vertical (reavaliar p/ parcerias mais profundas)")
SHEET_REGIONS = ("Europa",)
# Ações do Plano de Ação da planilha + pedidos da operação; viram tarefas do Planner só quando alguém clica.
ACTION_TEMPLATES = ("Enviar e-mail de apresentação da BU", "Solicitar catálogo", "Solicitar tabela de preços", "Agendar reunião",
                    "Solicitar cotação", "Verificar possibilidade de importação", "Classificar e avaliar potencial")
TEXT_LIMITS = {"region": 100, "source_event": 200, "source_ref": 50, "programming": 100, "phase": 200, "next_actions": 4000,
               "comments": 4000, "classification": 10, "responsible_label": 200}
COMMERCIAL_KEYS = ("country_code", "region", "target_bus", "source_event", "source_ref", "classification", "importance",
                   "giro_nicho", "software", "market_potential", "programming", "brazil_presence", "partner_score", "maturity",
                   "relationship_status", "phase", "next_actions", "comments", "responsible_label")
TOP_LEVEL = ("segment", "website", "email")     # campos que já existiam na ficha
# Mudanças registradas no histórico com antes/depois (as demais entram como "ficha comercial atualizada").
TRACKED = {"classification": "Classificação", "importance": "Grau de importância", "relationship_status": "Status do relacionamento",
           "phase": "Fase", "target_bus": "BU direcionada", "market_potential": "Potencial de mercado", "partner_score": "Score do parceiro",
           "country_code": "País", "region": "Região"}
LABELS = {"country_code": "País", "region": "Região", "target_bus": "BU direcionada", "source_event": "Fonte / evento",
          "source_ref": "Identificador da planilha", "classification": "Classificação", "importance": "Grau de importância",
          "giro_nicho": "Giro/Nicho", "software": "Software", "market_potential": "Potencial de mercado", "programming": "Programação",
          "brazil_presence": "Presença no Brasil", "partner_score": "Score do parceiro", "maturity": "Maturidade da empresa",
          "relationship_status": "Status do relacionamento", "phase": "Fase de atuação", "next_actions": "Próximas ações",
          "comments": "Comentários", "responsible_label": "Responsável (planilha)", "segment": "Principal produto / segmento",
          "website": "Website", "email": "E-mail"}
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[a-z]{2,}$", re.I)


def plain(value):
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().casefold()
    return " ".join(re.split(r"[^a-z0-9]+", text)).strip()


@lru_cache(maxsize=1)
def countries():
    path = Path(__file__).resolve().parent.parent / "data_ref" / "countries_pt_br.json"
    return json.loads(path.read_text(encoding="utf-8"))["countries"]


@lru_cache(maxsize=1)
def _country_index():
    index = {}
    for c in countries():
        for key in (c["code"], c["name"], c["en"]):
            index.setdefault(plain(key), c["code"])
    # Variações comuns de grafia (mesmo código ISO; nenhum código novo).
    for alias, code in (("eua", "US"), ("usa", "US"), ("estados unidos da america", "US"), ("reino unido", "GB"), ("inglaterra", "GB"),
                        ("uk", "GB"), ("holanda", "NL"), ("coreia", "KR"), ("coreia do sul", "KR"), ("south korea", "KR"),
                        ("taiwan", "TW"), ("china continental", "CN"), ("russia", "RU"), ("republica tcheca", "CZ"), ("tchequia", "CZ")):
        index.setdefault(alias, code)
    return index


def country_name(code):
    return next((c["name"] for c in countries() if c["code"] == code), "")


def match_country(value):
    """Texto livre (pt, en ou código ISO) -> código ISO; None se não reconhecido (nunca inventa)."""
    return _country_index().get(plain(value)) if value and str(value).strip() else None


# ------------------------------------------------------------------------------------- normalização dos valores

def parse_bus(value):
    """'SAG' -> ['sag']; 'Choice / Portwell' -> ['choice','portwell']; 'Ambíguo / Múltiplas BUs' -> ['multiplas']."""
    text = plain(value)
    if not text:
        return None
    if text in ("a definir", "definir", "tbd"):
        return ["a_definir"]
    if "multipl" in text or "ambigu" in text:
        return ["multiplas"]
    found = []
    for key, words in (("choice", ("choice", "choicetech", "choicetech com br")), ("sag", ("sag", "sag ind br")),
                       ("portwell", ("portwell", "portwell com br"))):
        if any(re.search(r"(^| )" + re.escape(w) + r"( |$)", text) for w in words):
            found.append(key)
    rest = re.sub(r"\b(choice|choicetech|sag|portwell|com|br|ind|e|and)\b", " ", text).strip()
    if not found or rest:
        return False
    return found


def parse_tristate(value):
    text = plain(value)
    if not text:
        return None
    if text in ("y", "yes", "s", "sim", "true", "verdadeiro", "1"):
        return "sim"
    if text in ("n", "no", "nao", "false", "falso", "0"):
        return "nao"
    if text in ("nao informado", "n i", "ni", "nd", "sem informacao"):
        return "nao_informado"
    return False


def parse_giro(value):
    text = plain(value)
    if not text:
        return None
    if text in ("g", "giro"):
        return "G"
    if text in ("n", "nicho"):
        return "N"
    if text in ("nao informado", "ni"):
        return "nao_informado"
    return False


def _choice(table, value):
    text = plain(value)
    if not text:
        return None
    for key, label in table.items():
        if text in (plain(key), plain(label)):
            return key
    return False


def parse_importance(value):
    text = str(value or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return False
    return int(number) if number.is_integer() and 1 <= number <= 5 else False


def parse_score(value):
    text = str(value or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return False
    if not 0 <= number <= 100:
        return False
    return int(number) if number.is_integer() else round(number, 2)


def parse_classification(value):
    text = str(value or "").strip().upper()
    if not text:
        return None
    return text if CLASSIFICATION.match(text) else False


def programming_hint(value):
    """Só uma dica de leitura (nunca aplicada): número no intervalo de datas de série do Excel."""
    text = str(value or "").strip()
    if re.fullmatch(r"\d{5}", text) and 36526 <= int(text) <= 73051:       # 2000-01-01 .. 2099-12-31
        day = date(1899, 12, 30) + timedelta(days=int(text))
        return f"Pode ser uma data do Excel: {day.strftime('%d/%m/%Y')} (não confirmado; o valor original é mantido)"
    return ""


IMPORT_PARSERS = {"target_bus": parse_bus, "classification": parse_classification, "importance": parse_importance,
                  "giro_nicho": parse_giro, "software": parse_tristate, "brazil_presence": parse_tristate,
                  "market_potential": lambda v: _choice(POTENTIAL, v), "relationship_status": lambda v: _choice(STATUS, v),
                  "maturity": lambda v: _choice(MATURITY, v), "partner_score": parse_score}


def from_sheet(values):
    """Valores da planilha (texto) -> (campos comerciais, avisos, originais não reconhecidos). Nunca levanta erro:
    o que não for reconhecido fica vazio, com aviso, e o texto original é guardado."""
    out, warnings, original = {}, [], {}
    for key, parser in IMPORT_PARSERS.items():
        raw = str(values.get(key) or "").strip()
        if not raw:
            continue
        parsed = parser(raw)
        if parsed is False:
            warnings.append(f"{LABELS[key]}: “{raw[:60]}” não reconhecido; o campo fica vazio e o texto original é guardado.")
            original[key] = raw[:200]
        else:
            out[key] = parsed
            if key == "classification" and parsed not in KNOWN_CLASSIFICATIONS:
                warnings.append(f"Classificação “{parsed}” não aparece na planilha de referência (sem legenda); mantida como código.")
    for key in ("region", "source_event", "source_ref", "programming", "phase", "next_actions", "comments", "responsible_label"):
        raw = str(values.get(key) or "").strip()
        if raw:
            out[key] = raw[:TEXT_LIMITS[key]]
    if values.get("country"):
        code = match_country(values["country"])
        if code:
            out["country_code"] = code
        else:
            warnings.append(f"País “{str(values['country'])[:60]}” não corresponde a um país ISO; o texto é mantido e o código fica vazio.")
    if original:
        out["original"] = original
    return out, warnings


# --------------------------------------------------------------------------------------------- edição manual

def validate_changes(body):
    """Valida as alterações enviadas pela ficha (PATCH parcial). Devolve (comercial, campos_existentes)."""
    commercial, top = {}, {}
    errors = []
    for key, value in body.items():
        if key in TOP_LEVEL:
            text = str(value or "").strip()
            if key == "email" and text and not EMAIL.match(text): errors.append("E-mail inválido.")
            if key == "website" and text:
                from app.services.suppliers import site_domain
                if not site_domain(text): errors.append("Website inválido.")
            top[key] = text[:4000]
            continue
        if key not in COMMERCIAL_KEYS:
            errors.append(f"Campo desconhecido: {key}"); continue
        if value in (None, "", []):
            commercial[key] = None; continue
        if key == "country_code":
            if not any(c["code"] == value for c in countries()): errors.append("País inválido (use a lista ISO).")
        elif key == "target_bus":
            if not isinstance(value, list) or any(v not in BUS for v in value): errors.append("BU direcionada inválida.")
            else:
                value = list(dict.fromkeys(value))
                if "a_definir" in value and len(value) > 1: errors.append("“A definir” não combina com outras BUs.")
        elif key == "importance":
            if value not in IMPORTANCE: errors.append("Grau de importância deve ser de 1 a 5.")
        elif key == "partner_score":
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 100: errors.append("Score do parceiro deve ficar entre 0 e 100.")
        elif key == "classification":
            value = parse_classification(value)
            if value is False: errors.append("Classificação: use o código (letras/números, até 10), por exemplo P, I, R ou VIP.")
        elif key in ("software", "brazil_presence"):
            if value not in TRISTATE: errors.append(f"{LABELS[key]} inválido.")
        elif key == "giro_nicho":
            if value not in GIRO: errors.append("Giro/Nicho inválido.")
        elif key == "market_potential":
            if value not in POTENTIAL: errors.append("Potencial de mercado inválido.")
        elif key == "relationship_status":
            if value not in STATUS: errors.append("Status do relacionamento inválido.")
        elif key == "maturity":
            if value not in MATURITY: errors.append("Maturidade inválida.")
        else:
            value = str(value).strip()
            if len(value) > TEXT_LIMITS[key]: errors.append(f"{LABELS[key]}: até {TEXT_LIMITS[key]} caracteres.")
        commercial[key] = value
    if errors:
        raise HTTPException(422, " ".join(errors))
    return commercial, top


def apply(supplier, actor, commercial, top, source="ficha"):
    """Grava as alterações e devolve o diff (para o histórico). Campos ausentes não mudam."""
    data = dict(supplier.data or {})
    current = dict(data.get("commercial") or {})
    changes = {}
    for key, value in commercial.items():
        before = current.get(key)
        if before != value:
            changes[key] = {"before": before, "after": value}
        if value is None:
            current.pop(key, None)
        else:
            current[key] = value
    for key, value in top.items():
        before = data.get(key) or ""
        if before != value:
            changes[key] = {"before": before, "after": value}
        data[key] = value
    if "country_code" in commercial:
        name = country_name(commercial["country_code"]) if commercial["country_code"] else ""
        if (data.get("country") or "") != name:
            data["country"] = name
    if changes:
        current["updated_at"] = datetime.now(timezone.utc).isoformat()
        current["updated_by"] = str(actor.id)
        current["updated_via"] = source
    data["commercial"] = current
    supplier.data = data
    return changes


def sync_country_text(data, previous):
    """Quando o país em texto muda por outro caminho (edição geral, IA), mantém o código ISO coerente."""
    if (data.get("country") or "") == (previous.get("country") or ""):
        return
    commercial = dict(data.get("commercial") or {})
    code = match_country(data.get("country"))
    if code: commercial["country_code"] = code
    else: commercial.pop("country_code", None)
    data["commercial"] = commercial


def history_payload(changes):
    tracked = {k: v for k, v in changes.items() if k in TRACKED}
    return {"changes": changes, "tracked": sorted(tracked), "fields": [LABELS.get(k, k) for k in changes]}


# --------------------------------------------------------------------------------------------- consulta

def matches(supplier, filters):
    c = (supplier.data or {}).get("commercial") or {}
    if filters.get("country_code") and c.get("country_code") != filters["country_code"]:
        return False
    if filters.get("region") and plain(c.get("region")) != plain(filters["region"]):
        return False
    if filters.get("bu") and filters["bu"] not in (c.get("target_bus") or []):
        return False
    if filters.get("importance") and str(c.get("importance") or "") != str(filters["importance"]):
        return False
    if filters.get("relationship_status") and c.get("relationship_status") != filters["relationship_status"]:
        return False
    if filters.get("classification") and (c.get("classification") or "") != filters["classification"].upper():
        return False
    # Fonte / evento de origem do contato (ex.: SPS, Computex 2025, Pesquisa). NO_SOURCE = sem fonte informada.
    wanted = filters.get("source_event")
    if wanted == NO_SOURCE and plain(c.get("source_event")):
        return False
    if wanted and wanted != NO_SOURCE and plain(c.get("source_event")) != plain(wanted):
        return False
    return True


NO_SOURCE = "__sem_fonte__"


def vocabulary(regions_in_use=(), phases_in_use=(), classifications_in_use=(), sources_in_use=()):
    return {"bus": BUS, "importance": {str(k): f"{k} — {v}" for k, v in IMPORTANCE.items()}, "potential": POTENTIAL,
            "potential_legend": POTENTIAL_LEGEND, "tristate": TRISTATE, "giro": GIRO, "status": STATUS, "status_legend": STATUS_LEGEND,
            "maturity": MATURITY, "classifications": sorted(set(KNOWN_CLASSIFICATIONS) | set(classifications_in_use)),
            "phases": list(dict.fromkeys([*SHEET_PHASES, *sorted(phases_in_use)])),
            "regions": sorted(set(SHEET_REGIONS) | {r for r in regions_in_use if r}, key=plain),
            # Fontes já usadas na organização, sem repetir grafias equivalentes ("SPS" e "sps" viram uma só).
            "sources": sorted({plain(s): s.strip() for s in sources_in_use if plain(s)}.values(), key=plain),
            "no_source": NO_SOURCE,
            "countries": [{"code": c["code"], "name": c["name"]} for c in countries()], "action_templates": ACTION_TEMPLATES,
            "labels": LABELS}


def export_values(data):
    """Valores da ficha comercial para a Central de Exportações (rótulos legíveis + códigos originais)."""
    c = data.get("commercial") or {}
    yes = lambda key, table: table.get(c.get(key), "") if c.get(key) else ""
    return {"country_code": c.get("country_code", ""), "region": c.get("region", ""),
            "target_bus": "; ".join(BUS.get(b, b) for b in c.get("target_bus") or []), "source_event": c.get("source_event", ""),
            "source_ref": c.get("source_ref", ""), "classification": c.get("classification", ""),
            "importance": c.get("importance") if c.get("importance") is not None else "", "giro_nicho": yes("giro_nicho", GIRO),
            "software": yes("software", TRISTATE), "market_potential": yes("market_potential", POTENTIAL),
            "programming": c.get("programming", ""), "brazil_presence": yes("brazil_presence", TRISTATE),
            "partner_score": c.get("partner_score") if c.get("partner_score") is not None else "",
            "maturity": yes("maturity", MATURITY), "relationship_status": yes("relationship_status", STATUS),
            "phase": c.get("phase", ""), "next_actions": c.get("next_actions", ""), "comments": c.get("comments", ""),
            "unrecognized": "; ".join(f"{LABELS.get(k, k)}: {v}" for k, v in ((c.get("source") or {}).get("original") or {}).items())}
