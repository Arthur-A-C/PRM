"""Dados faltantes, incorretos ou não verificados que devem ser conferidos — uma linha por registro e problema.

Origem de cada pendência:
* sinais dos adaptadores (EAN, NCM, referência, especificação, preço, estoque, codificação);
* classificação (família não identificada);
* comparação técnica (requisito obrigatório ausente ou com valores conflitantes, código igual com requisito divergente);
* pendências declaradas pelo próprio pacote (``pendencias.csv``, lidas como dado).
Nada é corrigido automaticamente aqui: o objetivo é apontar o que alguém precisa verificar na origem.
"""
from __future__ import annotations

from collections import Counter, defaultdict

# código -> (categoria, severidade, rótulo, ação recomendada)
ISSUE_TYPES = {
    "ean_conflito": ("incorreto", "alta", "Mesmo EAN em produtos diferentes", "Conferir o EAN de cada produto na origem; variantes mantidas separadas."),
    "ean_invalido": ("incorreto", "alta", "EAN com formato ou dígito verificador inválido", "Corrigir o EAN na origem."),
    "referencia_notacao_cientifica": ("incorreto", "alta", "Referência do fabricante em notação científica (corrompida por planilha)", "Recuperar a referência original na fonte; não é reconstruída automaticamente."),
    "ncm_com_url": ("incorreto", "alta", "Campo NCM contém URL", "Informar o NCM de 8 dígitos."),
    "ncm_invalido": ("incorreto", "media", "NCM fora do formato de 8 dígitos", "Conferir o NCM."),
    "referencia_repetida": ("incorreto", "media", "Mesma referência em SKUs diferentes", "Confirmar se são variantes distintas (comprimento, embalagem) ou erro de cadastro."),
    "formula_textual_invalida": ("incorreto", "media", "Fórmula de planilha (_xlfn) dentro da especificação", "Substituir pelo valor real."),
    "preco_atual_maior_que_lista": ("incorreto", "media", "Preço atual maior que o preço de lista", "Conferir preço atual e preço 'de'."),
    "preco_zero": ("incorreto", "media", "Preço zero na origem (zero não é preço)", "Informar o preço ou marcar como sob consulta."),
    "preco_invalido": ("incorreto", "media", "Preço ilegível ou negativo", "Corrigir o preço na origem."),
    "sku_invalido": ("incorreto", "alta", "SKU ausente ou fora do padrão", "Validar o código no ERP."),
    "codigo_igual_requisito_divergente": ("incorreto", "alta", "Código de modelo igual, mas requisito técnico diverge", "Verificar qual cadastro está errado ou se é outra variante."),
    "valor_conflitante": ("incorreto", "media", "Valores conflitantes para um requisito obrigatório", "Manter um único valor por atributo, com escopo declarado."),
    "sem_especificacao": ("faltante", "media", "Sem ficha técnica", "Cadastrar as especificações técnicas."),
    "especificacao_somente_midia": ("faltante", "media", "Especificação só com mídia (imagem 360/relatório)", "Cadastrar as especificações técnicas."),
    "atributo_obrigatorio_ausente": ("faltante", "media", "Requisito obrigatório da família não informado", "Completar o atributo na origem para permitir a comparação técnica."),
    "classificacao_pendente": ("faltante", "media", "Família não identificada", "Classificar o produto ou criar regra de classificação."),
    "fabricante_nao_confirmado": ("faltante", "media", "Fabricante não confirmado", "Confirmar o fabricante (não basta a marca da loja)."),
    "marca_ausente": ("faltante", "baixa", "Marca não informada", "Informar a marca/fabricante."),
    "preco_ausente": ("faltante", "baixa", "Preço não informado", "Informar o preço, se o produto for vendido com preço público."),
    "estoque_sentinela": ("nao_verificado", "baixa", "Estoque 99999 (quantidade não verificada)", "Não usar como quantidade real."),
    "disponibilidade_nao_mapeada": ("nao_verificado", "baixa", "Disponibilidade com texto não reconhecido", "Padronizar a disponibilidade."),
    "fora_catalogo_comercial": ("nao_verificado", "baixa", "Fora do catálogo comercial do pacote", "Confirmar se deve voltar ao catálogo."),
    "bloqueio_tecnico_do_pacote": ("nao_verificado", "media", "Bloqueio técnico declarado no pacote", "Resolver o bloqueio indicado."),
    "registro_teste": ("incorreto", "baixa", "Registro de teste na base", "Remover da base publicada."),
    "codificacao_reparada": ("corrigido", "baixa", "Texto com codificação quebrada (reparado na leitura)", "Corrigir a codificação na origem."),
}
CATEGORY_LABELS = {"incorreto": "Dados incorretos", "faltante": "Dados faltantes", "nao_verificado": "Não verificado",
                   "corrigido": "Corrigido na leitura (corrigir na origem)", "pacote": "Pendência do pacote"}
SEVERITY_ORDER = {"alta": 0, "media": 1, "baixa": 2, "revisar": 1}


def _issue(item, side, code, detail="", evidence=None, *, category=None, severity=None, label=None, action=None):
    base = ISSUE_TYPES.get(code, ("pacote", "media", code, ""))
    return {"key": item.key, "side": side, "source": item.source, "family": item.family, "code": code,
            "category": category or base[0], "severity": severity or base[1], "label": label or base[2],
            "action": action if action is not None else base[3], "detail": detail[:1000], "evidence": evidence or {}}


def build_issues(analysis):
    issues = []
    items = analysis.items
    for item in items.values():
        side = "externo" if item.side == "external" else "proprio"
        flags = item.flags
        if flags.get("ean_conflito"):
            issues.append(_issue(item, side, "ean_conflito", f"EAN {item.ean} também em: {', '.join(flags['ean_conflito'][:10])}"))
        if item.ean and item.ean_status in {"digito_invalido", "formato_invalido"}:
            issues.append(_issue(item, side, "ean_invalido", f"EAN '{item.ean}' ({item.ean_status})"))
        for flag in ("referencia_notacao_cientifica", "ncm_com_url", "ncm_invalido", "formula_textual_invalida",
                     "sem_especificacao", "especificacao_somente_midia", "estoque_sentinela"):
            if flags.get(flag):
                issues.append(_issue(item, side, flag))
        if flags.get("referencia_repetida"):
            issues.append(_issue(item, side, "referencia_repetida", "Também em: " + ", ".join(flags["referencia_repetida"][:10])))
        if flags.get("codificacao_reparada"):
            issues.append(_issue(item, side, "codificacao_reparada"))
        if flags.get("teste"):
            issues.append(_issue(item, side, "registro_teste"))
        elif side == "proprio" and flags.get("fora_comercial"):
            issues.append(_issue(item, side, "fora_catalogo_comercial", f"visibilidade={flags.get('visibilidade')}"))
        if not item.family:
            issues.append(_issue(item, side, "classificacao_pendente", "nenhuma regra de título ou categoria se aplicou"))
        if side == "externo" and not item.brand:
            issues.append(_issue(item, side, "marca_ausente"))
        if side == "proprio":
            if item.manufacturer_status in {"", "nao_confirmado"}:
                issues.append(_issue(item, side, "fabricante_nao_confirmado"))
            if flags.get("sku_valido") is False:
                issues.append(_issue(item, side, "sku_invalido", f"SKU '{flags.get('sku') or ''}'"))
            for block in flags.get("bloqueios_tecnicos") or []:
                if not str(block).startswith("sku_ausente"):
                    issues.append(_issue(item, side, "bloqueio_tecnico_do_pacote", str(block)))
        statuses = {o["condition"]: o["price_status"] for o in item.offers}
        zero = [c for c, s in statuses.items() if s == "zero_na_origem"]
        bad = [c for c, s in statuses.items() if s in {"invalido", "negativo_na_origem"}]
        if zero:
            issues.append(_issue(item, side, "preco_zero", "condições: " + ", ".join(zero)))
        if bad:
            issues.append(_issue(item, side, "preco_invalido", "condições: " + ", ".join(bad)))
        main = "regular" if side == "proprio" else ("atual" if item.source == "dimensional" else "pix")
        if statuses.get(main) == "ausente":
            issues.append(_issue(item, side, "preco_ausente", f"condição {main}"))
        prices = {o["condition"]: o["price"] for o in item.offers if o["price"] is not None}
        if "atual" in prices and "lista" in prices and float(prices["atual"]) > float(prices["lista"]):
            issues.append(_issue(item, side, "preco_atual_maior_que_lista", f"atual {prices['atual']} > lista {prices['lista']}"))
        if any(o.get("availability") == "nao_mapeada" and o.get("availability_raw") for o in item.offers):
            issues.append(_issue(item, side, "disponibilidade_nao_mapeada",
                                 next(o["availability_raw"] for o in item.offers if o.get("availability") == "nao_mapeada")))

    # comparação técnica: o que falta em CADA lado para concluir
    missing, conflicting, identity = defaultdict(Counter), defaultdict(Counter), defaultdict(set)
    for pair in analysis.pairs:
        for row in pair.get("rows") or []:
            if row.get("tier") != "obrigatório":
                continue
            for side_key, item_key in (("theirs", pair["external_key"]), ("ours", pair["own_key"])):
                if row.get(f"{side_key}_source") is None:                      # nenhum valor encontrado deste lado
                    missing[item_key][row["label"]] += 1
                elif row.get(side_key) == "não informado":                     # valor encontrado, mas conflitante na fonte
                    conflicting[item_key][row["label"]] += 1
        if pair["identity"].get("conflito"):
            identity[pair["external_key"]].add(pair["own_key"])
            identity[pair["own_key"]].add(pair["external_key"])
    for key, labels in missing.items():
        item = items[key]
        issues.append(_issue(item, "externo" if item.side == "external" else "proprio", "atributo_obrigatorio_ausente",
                             "; ".join(f"{label} (em {n} comparação{'ões' if n > 1 else ''})" for label, n in labels.most_common()),
                             {"atributos": list(labels)}))
    for key, labels in conflicting.items():
        item = items[key]
        issues.append(_issue(item, "externo" if item.side == "external" else "proprio", "valor_conflitante",
                             ", ".join(labels), {"atributos": list(labels)}))
    for key, others in identity.items():
        item = items[key]
        issues.append(_issue(item, "externo" if item.side == "external" else "proprio", "codigo_igual_requisito_divergente",
                             "par(es): " + ", ".join(sorted(others)[:10])))

    # pendências declaradas pelo pacote (dado da fonte)
    for code, result in analysis.results.items():
        for row in getattr(result, "issues", []) or []:
            item = items.get(row["key"])
            if item is None:
                continue
            severity = {"alta": "alta", "media": "media", "média": "media", "baixa": "baixa"}.get((row["severity"] or "").lower(), "media")
            issues.append(_issue(item, "proprio" if item.side == "own" else "externo", f"pacote:{row['code']}", f"{row['field']}: {row['detail']}", row["evidence"],
                                 category="pacote", severity=severity, label=f"Pendência do pacote: {row['code']}",
                                 action=row["action"]))
    return issues


def summarize(issues, analysis):
    by_code = defaultdict(lambda: {"total": 0, "registros": set(), "fontes": Counter()})
    for issue in issues:
        entry = by_code[issue["code"]]
        entry["total"] += 1
        entry["registros"].add(issue["key"])
        entry["fontes"][issue["source"]] += 1
        entry.update(category=issue["category"], severity=issue["severity"], label=issue["label"], action=issue["action"])
    types = sorted(({"code": code, "categoria": e["category"], "severidade": e["severity"], "rotulo": e["label"], "acao": e["action"],
                     "total": e["total"], "registros": len(e["registros"]), "fontes": dict(e["fontes"])} for code, e in by_code.items()),
                   key=lambda t: (SEVERITY_ORDER.get(t["severidade"], 3), -t["registros"]))
    affected = defaultdict(set)
    for issue in issues:
        affected[issue["source"]].add(issue["key"])
    totals = Counter(i.source for i in analysis.items.values())
    offers = [o for i in analysis.items.values() for o in i.offers]
    notes = []
    if offers and not any(o.get("currency") for o in offers):
        notes.append(f"Nenhuma das {len(offers)} ofertas confirma moeda; nenhuma comparação de preço é conclusiva até a moeda, "
                     "a data da coleta e a condição de pagamento serem confirmadas.")
    own = [i for i in analysis.items.values() if i.side == "own"]
    if own and not any(i.ean for i in own):
        notes.append(f"Nenhum dos {len(own)} produtos próprios tem EAN/GTIN informado: a identidade depende só de código de modelo.")
    return {"tipos": types, "por_categoria": dict(Counter(i["category"] for i in issues)),
            "por_severidade": dict(Counter(i["severity"] for i in issues)), "total": len(issues),
            "registros_afetados": {s: len(keys) for s, keys in affected.items()}, "registros_por_fonte": dict(totals),
            "observacoes_gerais": notes, "categorias": CATEGORY_LABELS}
