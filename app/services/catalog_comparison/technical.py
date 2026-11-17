"""Atributos comparáveis e decisão técnica por par, com perfis versionados por família.

Reaproveita os extratores e comparadores tipados da equivalência ponderada do Radar 2.0 (tela, CPU, memória,
alimentação AC/DC, contatos NA/NF, TC, IP…) e acrescenta os que a especificação exige separados: furação × cabeça,
corrente de saída, tipo de memória/armazenamento, torque, rotação, flange, eixo e formação/comprimento de cabos.
Os dois lados do par passam pelo MESMO extrator; valores conflitantes não são comparados; nada é inventado.
"""
from __future__ import annotations

import json
import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from app.services import radar_equivalence as rq
from app.services.catalog_comparison.text import plain

ROOT = Path(__file__).resolve().parents[3]
PROFILES_FILE = ROOT / "config/catalog_comparison/perfis.json"
NUMBER = r"(\d+(?:[.,]\d+)?)"

LABELS = {**rq.ATTRIBUTE_LABELS,
          "mechanical.hole": "Furação (diâmetro de montagem)", "mechanical.head": "Diâmetro da cabeça",
          "mechanical.diameter_generic": "Diâmetro (sem escopo declarado)", "electrical.output_current": "Corrente de saída",
          "compute.ram_type": "Tecnologia de memória", "compute.storage_type": "Tipo de armazenamento",
          "motion.torque": "Torque", "motion.speed": "Rotação nominal", "motion.flange": "Flange",
          "motion.shaft_diameter": "Diâmetro do eixo", "cable.function": "Função do cabo",
          "cable.formation": "Formação (vias × seção)", "cable.length": "Comprimento comercial"}

# Chave canônica do pacote próprio -> código comparável (estruturado tem prioridade sobre título/descrição).
PACKAGE_KEY_CODES = {
    "cpu": ["compute.cpu", "compute.architecture"], "ram_capacidade": ["compute.ram"], "ram_tipo": ["compute.ram_type"],
    "armazenamento_capacidade": ["compute.storage"], "armazenamento_tipo": ["compute.storage_type"],
    "sistema_operacional": ["compute.os"], "tela_diagonal": ["display.size"], "tipo_de_touch": ["display.touch", "display.touch_tech"],
    "resolucao_tela": ["display.resolution"], "saidas_video": ["display.outputs"], "alimentacao_entrada": ["electrical.supply"],
    "tensao_saida": ["electrical.voltage_output"], "corrente_saida": ["electrical.output_current"], "corrente_nominal": ["electrical.current"],
    "potencia": ["electrical.power"], "fases": ["electrical.phases"], "protocolos": ["communication.protocols"],
    "interfaces_comunicacao": ["communication.interfaces"], "entradas_digitais": ["io.digital_in"], "saidas_digitais": ["io.digital_out"],
    "portas_ethernet": ["network.ports"], "total_de_portas": ["network.port_total"], "tipo_de_portas": ["network.sfp"],
    "velocidade": ["network.speed"], "primario_corrente": ["ct.primary"], "secundario_sinal": ["ct.secondary"],
    "classe_precisao": ["ct.accuracy"], "abertura_tc": ["ct.window"], "contatos": ["electrical.contacts"],
    "operacao": ["signaling.return", "signaling.positions"], "posicoes": ["signaling.positions"], "com_chave": ["signaling.key"],
    "diametro_furacao": ["mechanical.hole"], "diametro_cabeca": ["mechanical.head"], "diametro_generico": ["mechanical.diameter_generic"],
    "ip": ["protection.ip"], "material": ["physical.material"], "montagem": ["installation.mounting"], "torque": ["motion.torque"],
    "velocidade_nominal": ["motion.speed"], "flange": ["motion.flange"], "diametro_do_eixo": ["motion.shaft_diameter"],
    "tipo_de_saida": ["sensor.output"], "comprimento_cabo": ["cable.length"], "comprimento": ["cable.length"],
    "quantidade_de_furos": ["enclosure.holes"], "portas_seriais": ["ports.serial"], "portas_usb": ["ports.usb"],
}
# Rótulos das fontes (normalizados por ``plain``) -> códigos. Complementa o NAME_MAP do Radar e os aliases do pacote.
LABEL_CODES = {
    "diametro": ["mechanical.diameter_generic"], "diametro de furacao": ["mechanical.hole"], "furacao": ["mechanical.hole"],
    "diametro do furo": ["mechanical.hole"], "diametro de montagem": ["mechanical.hole"], "furo de montagem": ["mechanical.hole"],
    "diametro da cabeca": ["mechanical.head"], "cabeca": ["mechanical.head"], "diametro do atuador": ["mechanical.head"],
    "contato": ["electrical.contacts"], "contatos": ["electrical.contacts"], "contato auxiliar": ["electrical.contacts"],
    "tipo de contato": ["electrical.contacts"], "configuracao dos contatos": ["electrical.contacts"],
    "funcao": ["signaling.return"], "acionamento": ["signaling.return"], "operacao": ["signaling.return", "signaling.positions"],
    "posicoes": ["signaling.positions"], "numero de posicoes": ["signaling.positions"],
    "protecao grau ip": ["protection.ip"], "grau de protecao": ["protection.ip"], "protecao": ["protection.ip"], "ip": ["protection.ip"],
    "potencia": ["electrical.power"], "potencia nominal": ["electrical.power"], "potencia do motor": ["electrical.power"],
    "numero de fases": ["electrical.phases"], "fases": ["electrical.phases"], "tensao nominal": ["electrical.supply"],
    "tensao de alimentacao": ["electrical.supply"], "tensao": ["electrical.supply"], "tensao de entrada": ["electrical.supply"],
    "tensao de rede": ["electrical.supply"], "alimentacao": ["electrical.supply"], "tensao operacional": ["electrical.supply"],
    "tensao de saida": ["electrical.voltage_output"], "corrente de saida": ["electrical.output_current"],
    "corrente nominal de saida": ["electrical.output_current"], "corrente nominal": ["electrical.current"], "corrente": ["electrical.current"],
    "processador": ["compute.cpu", "compute.architecture"], "cpu": ["compute.cpu", "compute.architecture"], "som": ["compute.cpu", "compute.architecture"],
    "memoria": ["compute.ram", "compute.ram_type"], "memoria ram": ["compute.ram", "compute.ram_type"],
    "armazenamento": ["compute.storage", "compute.storage_type"], "sistema operacional": ["compute.os"],
    "tela": ["display.size", "display.touch", "display.touch_tech"], "tamanho da tela": ["display.size"], "display": ["display.outputs"],
    "ethernet": ["network.ports"], "lan": ["network.ports"], "portas ethernet": ["network.port_total"], "numero de portas": ["network.port_total"],
    "quantidade de portas": ["network.port_total"], "gerenciamento": ["network.managed"], "gerenciavel": ["network.managed"],
    "protocolo": ["communication.protocols"], "protocolos": ["communication.protocols"], "comunicacao": ["communication.protocols", "communication.interfaces"],
    "interface": ["communication.interfaces"], "entradas digitais": ["io.digital_in"], "saidas digitais": ["io.digital_out"],
    "torque": ["motion.torque"], "torque nominal": ["motion.torque"], "rotacao": ["motion.speed"], "velocidade nominal": ["motion.speed"],
    "rotacao nominal": ["motion.speed"], "flange": ["motion.flange"], "diametro do eixo": ["motion.shaft_diameter"], "eixo": ["motion.shaft_diameter"],
    "bitola": ["cable.formation"], "secao": ["cable.formation"], "secao nominal": ["cable.formation"], "secao transversal bitola": ["cable.formation"],
    "formacao": ["cable.formation"], "quantidade de vias": ["cable.formation"], "numero de vias": ["cable.formation"],
    "comprimento": ["cable.length"], "tipo de cabo": ["cable.function"], "tipo": ["function.subtype"],
    "quantidade de polos": ["electrical.poles"], "numero de polos": ["electrical.poles"], "polos": ["electrical.poles"],
    "curva": ["breaker.curve"], "faixa de ajuste": ["electrical.current"], "primario": ["ct.primary"], "corrente primaria": ["ct.primary"],
    "secundario": ["ct.secondary"], "classe de exatidao": ["ct.accuracy"], "classe de precisao": ["ct.accuracy"], "classe": ["ct.accuracy"],
    "janela": ["ct.window"], "abertura": ["ct.window"], "material": ["physical.material"], "fixacao": ["installation.mounting"],
    "montagem": ["installation.mounting"], "tipo de saida": ["sensor.output"], "saida": ["sensor.output"],
}
OWN_CODES = {"mechanical.hole", "mechanical.head", "mechanical.diameter_generic", "electrical.output_current", "compute.ram_type",
             "compute.storage_type", "motion.torque", "motion.speed", "motion.flange", "motion.shaft_diameter", "cable.function",
             "cable.formation", "cable.length"}
TITLE_ONLY = set(rq.TITLE_ONLY) | {"mechanical.diameter_generic", "electrical.output_current", "cable.length"}
SIGNALING_HOLES = {Decimal("16"), Decimal("22"), Decimal("22.5"), Decimal("30"), Decimal("30.5")}
JETSON = re.compile(r"\bjetson (orin nano|orin nx|agx orin|xavier nx|agx xavier|nano|tx2 nx|tx2)\b")


def _num(text):
    return Decimal(text.replace(",", "."))


def _mm_values(text):
    return sorted({_num(v).normalize() for v in re.findall(NUMBER + r"\s*mm\b(?!2|²)", text)})


def _extract_own(code, text, family, structured, title):
    if code == "mechanical.hole":
        if structured:
            return _mm_values(text) or [_num(v).normalize() for v in re.findall(r"^\s*" + NUMBER + r"\s*$", text)]
        return [_num(v).normalize() for v in re.findall(r"(?:furo|furacao|montagem em|recorte)\D{0,6}" + NUMBER + r"\s*mm", text)]
    if code == "mechanical.head":
        if structured:
            return _mm_values(text)
        return [_num(v).normalize() for v in re.findall(r"(?:cabeca|cogumelo|atuador)\D{0,6}" + NUMBER + r"\s*mm", text)]
    if code == "mechanical.diameter_generic":
        return [v for v in _mm_values(text) if Decimal(8) <= v <= Decimal(100)]
    if code == "electrical.output_current":
        values = re.findall(NUMBER + r"\s*a\b(?!\s*/)", text)
        return sorted({_num(v).normalize() for v in values if _num(v) > 0})
    if code == "compute.ram_type":
        found = set(re.findall(r"\b(lpddr\d|ddr\d)\b", text))
        return [frozenset(found)] if found else []
    if code == "compute.storage_type":
        found = {k for k, p in (("nvme", r"\bnvme\b"), ("ssd", r"\bssd\b"), ("hdd", r"\bhdd\b|disco rigido"),
                                ("emmc", r"\bemmc\b"), ("msata", r"\bmsata\b"), ("sata", r"\bsata\b")) if re.search(p, text)}
        return [frozenset(found)] if found else []
    if code == "motion.torque":
        return sorted({_num(v).normalize() for v in re.findall(NUMBER + r"\s*n\.?\s?m\b", text)})
    if code == "motion.speed":
        return sorted({_num(v).normalize() for v in re.findall(NUMBER + r"\s*rpm\b", text)})
    if code == "motion.flange":
        nema = re.findall(r"\bnema\s*(\d{2})\b", text)
        if nema:
            return [f"nema{n}" for n in sorted(set(nema))]
        values = re.findall(r"(?:flange\D{0,8})?(\d{2,3})\s*(?:x\s*\d{2,3})?\s*mm", text) if (structured or "flange" in text) else []
        return sorted({f"{v}mm" for v in values})
    if code == "motion.shaft_diameter":
        return sorted({_num(v).normalize() for v in re.findall(r"eixo\D{0,15}" + NUMBER + r"\s*mm", text)}) or \
            (_mm_values(text) if structured else [])
    if code == "cable.function":
        kinds = {k for k, p in (("comunicacao", r"profinet|profibus|ethernet|\brede\b|devicenet|canopen|modbus|rs ?-?485|\busb\b|serial|cat ?[5-7]|\bm12\b|\bm8\b|\bsensor\b|dados|fieldbus|instrumentacao"),
                                ("potencia", r"flexivel|\bpp\b|1 ?kv|750 ?v|0[,.]6/1|potencia|unipolar|multipolar|paralelo|cordplast|eprotenax|hepr|epr\b"),
                                ("kit", r"^kit\b")) if re.search(p, text)}
        if "comunicacao" in kinds and "potencia" in kinds:
            kinds.discard("potencia")
        return [frozenset(kinds)] if kinds else []
    if code == "cable.formation":
        pairs = re.findall(r"(\d{1,2})\s*x\s*" + NUMBER + r"\s*(mm2|mm²|mm\b|awg)", text)
        found = {(int(n), _num(s).normalize(), "awg" if u == "awg" else "mm2") for n, s, u in pairs}
        if not found and structured:
            section = re.findall(NUMBER + r"\s*(mm2|mm²|awg)", text)
            found = {(0, _num(s).normalize(), "awg" if u == "awg" else "mm2") for s, u in section}
        return sorted(found)
    if code == "cable.length":
        return sorted({_num(v).normalize() for v in re.findall(NUMBER + r"\s*(?:m|metros?|mts?)\b(?!m)", text) if _num(v) > 0})
    return []


def extract(code, text, family, structured=False, title=False):
    if code == "electrical.phases":
        # "Monofásico/Trifásico" no mesmo trecho = aceita as duas ligações (conjunto), não conflito
        found = rq._extract(code, text, family, structured=structured, title=title)
        return [frozenset(found)] if found else []
    if code in OWN_CODES:
        return _extract_own(code, text, family, structured, title)
    if code == "compute.cpu":
        values = rq._extract(code, text, family, structured=structured, title=title)
        for match in JETSON.findall(text):
            values.append(("jetson", f"jetson {match}"))
        return values
    if code == "compute.architecture" and JETSON.search(text):
        return ["arm"]
    return rq._extract(code, text, family, structured=structured, title=title)


def reduce_values(code, values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    if code == "electrical.power":
        # "0,75 kW (1 CV)": CV/HP aproximam W; valores a menos de 3% são a mesma potência declarada de duas formas.
        ordered = sorted(set(values))
        if ordered[-1] <= ordered[0] * Decimal("1.03"):
            return max(ordered)
        return "conflict"
    if code == "electrical.phases":
        return frozenset().union(*values) or None
    if code in OWN_CODES:
        unique = list(dict.fromkeys(values))
        if code in {"compute.ram_type", "compute.storage_type", "cable.function"}:
            merged = frozenset().union(*[v for v in unique if isinstance(v, frozenset)])
            return merged or None
        return unique[0] if len(unique) == 1 else "conflict"
    return rq._reduce(code, values)


def _ratio(a, b):
    a, b = Decimal(a), Decimal(b)
    return Decimal(1) if a == b else (min(a, b) / max(a, b) if a and b else Decimal(0))


def match(code, ours, theirs):
    """1 = igual, 0,5–0,75 = compatível/próximo (validar), 0 = diferente."""
    if code in {"electrical.current", "electrical.output_current", "motion.torque", "motion.speed", "cable.length"}:
        ratio = _ratio(ours, theirs)
        return 1.0 if ratio >= Decimal("0.98") else 0.75 if ratio >= Decimal("0.90") else 0.0
    if code in {"mechanical.hole", "mechanical.head", "mechanical.diameter_generic", "motion.shaft_diameter"}:
        return 1.0 if abs(Decimal(ours) - Decimal(theirs)) <= Decimal("0.6") else 0.0      # 30 × 30,5 mm: mesma furação nominal
    if code in {"compute.ram_type", "compute.storage_type", "cable.function"}:
        if ours == theirs: return 1.0
        if ours & theirs: return 0.75 if (ours <= theirs or theirs <= ours) else 0.5
        return 0.0
    if code == "cable.formation":
        if ours == theirs: return 1.0
        if ours[1] == theirs[1] and ours[2] == theirs[2] and 0 in (ours[0], theirs[0]): return 0.75
        return 0.0
    if code == "motion.flange":
        return 1.0 if ours == theirs else 0.0
    if code == "electrical.phases":            # o concorrente precisa aceitar a(s) ligação(ões) do nosso item
        if ours <= theirs: return 1.0
        return 0.75 if ours & theirs else 0.0
    if code == "compute.cpu" and "jetson" in (ours[0], theirs[0]):
        return 1.0 if ours[1] == theirs[1] else 0.0      # Orin Nano × Orin NX: plataforma relacionada, módulo diferente
    return rq.match_value(code, ours, theirs)


def display(code, value):
    if value is None: return "não informado"
    if code in {"mechanical.hole", "mechanical.head", "mechanical.diameter_generic", "motion.shaft_diameter"}: return f"{rq._fmt(value)} mm"
    if code == "electrical.output_current": return f"{rq._fmt(value)} A"
    if code == "motion.torque": return f"{rq._fmt(value)} Nm"
    if code == "motion.speed": return f"{rq._fmt(value)} rpm"
    if code == "cable.length": return f"{rq._fmt(value)} m"
    if code == "cable.formation":
        cores, section, unit = value
        return (f"{cores} × " if cores else "") + f"{rq._fmt(section)} {'mm²' if unit == 'mm2' else 'AWG'}"
    if code in {"compute.ram_type", "compute.storage_type", "cable.function"}:
        return ", ".join(sorted(str(v).upper() if code != "cable.function" else str(v) for v in value))
    if code == "motion.flange": return str(value)
    if code == "electrical.phases": return " ou ".join(f"{n}F" for n in sorted(value))
    return rq.display(code, value)


# ------------------------------------------------------------------------------------------------- perfis
@lru_cache(maxsize=1)
def base_profiles():
    return json.loads(PROFILES_FILE.read_text(encoding="utf-8"))


def name_codes(label: str):
    key = plain(label)
    return LABEL_CODES.get(key) or rq.NAME_MAP.get(key) or []


def build_profile_matrix(families: dict, package_profiles: dict, package_aliases: dict):
    """Matriz versionada: um perfil para CADA família inventariada. Sem regra confiável → perfil pendente (inconclusivo)."""
    doc = base_profiles()
    matrix = {}
    for family, info in sorted(families.items()):
        if family in doc["perfis"]:
            profile = dict(doc["perfis"][family])
            profile.update(origem="perfis-comparador (proposta)", status="proposta")
        elif family in package_profiles:
            fields = package_profiles[family]
            codes = [c for key in fields for c in PACKAGE_KEY_CODES.get(key, [])[:1]]
            unmapped = [key for key in fields if key not in PACKAGE_KEY_CODES]
            profile = {"motor": "", "unidade": "peca", "papel": [], "obrigatorios": list(dict.fromkeys(codes)), "impeditivos": [],
                       "relevantes": [], "descritivos": [], "origem": "perfil_comparacao.json do pacote (campos críticos iniciais)",
                       "status": "proposta" if not unmapped else "pendente", "campos_sem_extrator": unmapped}
        else:
            profile = {"motor": "", "unidade": "a_definir", "papel": [], "obrigatorios": [], "impeditivos": [], "relevantes": [],
                       "descritivos": [], "origem": "sem regra técnica confiável", "status": "pendente"}
        profile["fontes"] = info
        matrix[family] = profile
    return {"versao": doc["versao"], "origem_regras": doc["origem_regras"], "perfis": matrix}


def engine_family(profile, subtype=""):
    return (profile.get("motor_por_subtipo") or {}).get(subtype) or profile.get("motor") or ""


def profile_codes(profile):
    codes = []
    for tier in ("obrigatorios", "impeditivos", "relevantes", "descritivos"):
        codes += profile.get(tier) or []
    if "electrical.supply" in codes and "electrical.supply_kind" not in codes:
        codes.append("electrical.supply_kind")
    return list(dict.fromkeys(codes))


# ------------------------------------------------------------------------------------------------- atributos
def features(*, profile, subtype, structured, title, description):
    """{código: {valor, fonte, evidência}} para os códigos do perfil. ``structured``: [(rótulo, valor, chave, evidência)].

    Prioridade: estruturado > título > descrição. Valores divergentes na mesma camada = conflito (não comparado)."""
    family = engine_family(profile, subtype)
    codes = profile_codes(profile)
    by_code = {}
    for label, value, key, evidence in structured:
        # Revised observations retain canonical scopes/namespaces. An unknown
        # scoped key must not fall back to an ambiguous generic label.
        targets = PACKAGE_KEY_CODES.get(key or "") or ([] if evidence.get("offset_base") else name_codes(label))
        for code in targets:
            if code in codes:
                by_code.setdefault(code, []).append((str(value), evidence))
    title_text = rq._norm_keep_quotes(title)
    description_text = rq._norm_keep_quotes(rq._strip_html(description))[:6000]
    result = {}
    for code in codes:
        if code == "electrical.supply_kind":
            continue
        for layer in ("estruturado", "titulo", "descricao"):
            if layer == "estruturado":
                found = [(v, ev) for raw, ev in by_code.get(code, []) for v in extract(code, rq._norm_keep_quotes(raw), family, structured=True)]
            else:
                text = title_text if layer == "titulo" else description_text
                if not text or (layer == "descricao" and code in TITLE_ONLY):
                    continue
                found = [(v, {"camada": layer}) for v in extract(code, text, family, title=layer == "titulo")]
            reduced = reduce_values(code, [v for v, _ in found])
            if reduced is None:
                continue
            evidence = next((ev for v, ev in found if ev), {"camada": layer})
            result[code] = {"value": None, "conflict": True, "source": layer, "evidence": evidence} if reduced == "conflict" \
                else {"value": reduced, "source": layer, "evidence": evidence}
            break
    supply = result.get("electrical.supply") or {}
    if supply.get("value") and supply["value"][2]:
        result["electrical.supply_kind"] = {"value": supply["value"][2], "source": supply["source"], "evidence": supply["evidence"]}
    return result


TIER = (("obrigatorios", "obrigatório"), ("impeditivos", "impeditivo"), ("relevantes", "relevante"), ("descritivos", "descritivo"))


def compare(profile, ext, own):
    """Linha por atributo: nosso × deles, resultado e evidência. Devolve (linhas, falhas_impeditivas, obrigatórios_ausentes,
    obrigatórios_diferentes, obrigatórios_próximos)."""
    rows, blocking, missing, different, close = [], [], [], [], []
    required, blockers = set(profile.get("obrigatorios") or []), set(profile.get("impeditivos") or [])
    for code in profile_codes(profile):
        tier = next((label for key, label in TIER if code in (profile.get(key) or [])), "relevante")
        ours, theirs = own.get(code), ext.get(code)
        row = {"code": code, "label": LABELS.get(code, code), "tier": tier,
               "ours": display(code, (ours or {}).get("value")), "theirs": display(code, (theirs or {}).get("value")),
               "ours_source": (ours or {}).get("source"), "theirs_source": (theirs or {}).get("source"),
               "ours_evidence": (ours or {}).get("evidence"), "theirs_evidence": (theirs or {}).get("evidence")}
        if not ours or not theirs or ours.get("conflict") or theirs.get("conflict"):
            conflict = (ours or {}).get("conflict") or (theirs or {}).get("conflict")
            row.update(result="conflitante" if conflict else "nao_informado", match=None)
            if code in required:
                missing.append(row["label"] + (" (valores conflitantes na fonte)" if conflict else ""))
            rows.append(row)
            continue
        score = match(code, ours["value"], theirs["value"])
        row["match"] = score
        if score >= 1:
            row["result"] = "atende"
        elif score > 0:
            row["result"] = "proximo"
            if code in required or code in blockers:
                close.append(f"{row['label']} ({row['ours']} × {row['theirs']})")
        else:
            row["result"] = "falha"
            if code == "compute.cpu" and "jetson" in (ours["value"][0], theirs["value"][0]):
                row["nota"] = "plataforma relacionada (NVIDIA Jetson), não a mesma configuração"
                row["theirs"] += " — plataforma relacionada, não a mesma configuração"
            if code in blockers:
                blocking.append(f"{row['label']}: nosso {row['ours']} × concorrente {row['theirs']}")
            elif code in required:
                different.append(f"{row['label']}: nosso {row['ours']} × concorrente {row['theirs']}")
        rows.append(row)
    return rows, blocking, missing, different, close
