"""Casos de aceite e regressão da seção 7, medidos sobre a análise real (nunca sobre números esperados).

Cada verificação devolve o valor MEDIDO, o valor de referência da especificação e se confere. Divergência é reportada,
não corrigida: o relatório mostra o que os arquivos realmente contêm.
"""
from __future__ import annotations

from collections import Counter

from app.services.catalog_comparison.matching import DECISION_LABELS

REFERENCE = {"eco_ambos_positivos": 7333, "eco_ambos_zero": 612, "dimensional_skus": 77965, "dimensional_sem_especificacao": 40527,
             "externos": 85910, "proprios": 3776}


def _pair(analysis, ext_key, own_key):
    return next((p for p in analysis.pairs if p["external_key"] == ext_key and p["own_key"] == own_key), None)


def _all_pairs_of(analysis, key):
    return [p for p in analysis.pairs if key in (p["external_key"], p["own_key"])]


def _describe(pair):
    if pair is None:
        return "par não recuperado/retido"
    price = pair["price"]
    return (f"{DECISION_LABELS.get(pair['decision'], pair['decision'])} — {pair['reason']} | recuperado por "
            f"{', '.join(pair['retrieval'])} | preço: {'comparável ' + str(price.get('delta_pct')) + '%' if price.get('comparavel') else 'bloqueado (' + ', '.join(price.get('bloqueios', [])) + ')'}")


def _offers(item):
    return "; ".join(f"{o['condition']}={o['price'] if o['price'] is not None else o['price_status']}"
                     f"{' [' + o['availability_raw'] + ']' if o.get('availability_raw') else ''}" for o in item.offers)


def check(analysis):
    items, rows = analysis.items, []

    def add(case, expected, measured, ok, detail=""):
        rows.append({"caso": case, "esperado": expected, "medido": measured, "confere": bool(ok), "detalhe": detail})

    eco = [i for i in items.values() if i.source == "eco"]
    both_pos = sum(1 for i in eco if all(o["price_status"] == "positivo" for o in i.offers))
    both_zero = sum(1 for i in eco if all(o["price_status"] == "zero_na_origem" for o in i.offers))
    add("Eco: Pix e cartão positivos", REFERENCE["eco_ambos_positivos"], both_pos, both_pos == REFERENCE["eco_ambos_positivos"])
    add("Eco: Pix e cartão zerados (zero não é preço)", REFERENCE["eco_ambos_zero"], both_zero, both_zero == REFERENCE["eco_ambos_zero"])
    test = items.get("eco:4574")
    add("Eco 4574 'Produto teste' fora das conclusões comerciais", "excluído", None if test is None else
        next(c["state"] for c in analysis.coverage if c["key"] == "eco:4574"), test is not None and test.flags.get("teste"))

    dim = [i for i in items.values() if i.source == "dimensional"]
    empty = sum(1 for i in dim if i.flags.get("sem_especificacao"))
    add("Dimensional: SKUs aceitos", REFERENCE["dimensional_skus"], len(dim), len(dim) == REFERENCE["dimensional_skus"])
    add("Dimensional: especificações vazias", REFERENCE["dimensional_sem_especificacao"], empty, empty == REFERENCE["dimensional_sem_especificacao"])

    a, b = items.get("dimensional:197090"), items.get("dimensional:197354")
    if a and b:
        import re
        def lengths(x):
            title = re.findall(r"x\s*(\d+)\s*m\b", x.title, re.I)
            spec = [v for label, v, _, _ in x.structured if label.lower().startswith("comprimento")]
            return f"{x.key}: título {'/'.join(t + ' m' for t in title) or '?'}, especificação {'/'.join(spec) or '?'}, " \
                   f"referência repetida em {x.flags.get('referencia_repetida', [])}"
        priced = [p for p in _all_pairs_of(analysis, a.key) + _all_pairs_of(analysis, b.key) if p["price"].get("comparavel")]
        add("Dimensional 197090 / 197354: duas variantes, sem comparação de preço total", "2 variantes; 0 preços comparados",
            f"{lengths(a)} | {lengths(b)} | preços comparados {len(priced)}",
            a.key != b.key and not priced, "variantes externas nunca são comparadas entre si nem mescladas; comprimento é requisito "
                                           "do perfil de cabos; divergência título × especificação fica registrada")
    else:
        add("Dimensional 197090 / 197354", "2 variantes", "SKU ausente", False)

    conflict = next((c for c in analysis.ean_conflicts if c["ean"] == "4019169400480"), None)
    add("EAN 4019169400480 em 297449 e 1361474: conflito registrado, sem mesclar", "conflito; 2 variantes",
        conflict and conflict["variantes"], bool(conflict) and {"dimensional:297449", "dimensional:1361474"} <= set(conflict["variantes"]))

    for ext_key, own_key, label in (("eco:P007280", "choice:20535", "Choice 119001001129 × Eco P007280 (030PFFAR2FC)"),
                                    ("eco:P024188", "portwell:15091", "Portwell 317001000090 × Eco P024188 (N97S-IM-AA)")):
        pair = _pair(analysis, ext_key, own_key)
        add(label + ": candidato explicado, preço bloqueado", "candidato a revisar; preço bloqueado", _describe(pair),
            pair is not None and pair["decision"] in {"candidato_a_validar", "mesmo_item_confirmado"} and not pair["price"]["comparavel"])

    for own_key in ("portwell:14203", "portwell:14206"):
        pair = _pair(analysis, "eco:P024186", own_key)
        add(f"Eco P024186 (Orin Nano) × {own_key} (Orin NX): plataforma relacionada ≠ mesma configuração",
            "não confirmado como mesmo item", _describe(pair),
            pair is None or pair["decision"] not in {"mesmo_item_confirmado", "alternativa_tecnica_validada"},
            "sem par retido também confere: nenhuma equivalência é afirmada")

    own_inv = items.get("portwell:5879")
    for ext_key in ("eco:P010810", "dimensional:162321"):
        pair = _pair(analysis, ext_key, "portwell:5879")
        ext_item = items.get(ext_key)
        add(f"Portwell 326004000007 × {ext_key}: inversor 0,75 kW, sem homologar só por potência", "candidato; condições visíveis",
            _describe(pair) + (f" | ofertas concorrente: {_offers(ext_item)} | ofertas próprias: {_offers(own_inv)}" if ext_item and own_inv else ""),
            pair is not None and pair["decision"] not in {"mesmo_item_confirmado", "alternativa_tecnica_validada"})

    own_keys = {i.key for i in items.values() if i.side == "own"}
    ext_keys = {i.key for i in items.values() if i.side == "external"}
    covered = Counter((c["direction"], c["key"]) for c in analysis.coverage)
    ext_cov = {k for (d, k) in covered if d == "externo"}
    own_cov = {k for (d, k) in covered if d == "proprio"}
    duplicates = sum(1 for n in covered.values() if n > 1)
    # A referência de 85.910 vale para Eco + Dimensional; catálogos de fabricante (opcionais) têm verificação própria.
    from app.services.catalog_comparison.pipeline import OPTIONAL_SOURCES
    core_ext = {i.key for i in items.values() if i.side == "external" and i.source not in OPTIONAL_SOURCES}
    add("Todos os IDs externos na cobertura (uma linha cada)", REFERENCE["externos"], len(ext_cov & core_ext),
        ext_cov == ext_keys and len(core_ext) == REFERENCE["externos"] and not duplicates)
    for code in sorted({i.source for i in items.values() if i.source in OPTIONAL_SOURCES}):
        keys = {i.key for i in items.values() if i.source == code}
        result = analysis.results.get(code)
        add(f"Catálogo de fabricante {code}: todos os aceitos na cobertura; lidos = aceitos + rejeitados",
            len(keys), len(ext_cov & keys), keys <= ext_cov and result is not None
            and result.read == len(result.variants) + len(result.rejections) and len(result.variants) == len(keys))
    add("Todos os IDs próprios na cobertura (uma linha cada)", REFERENCE["proprios"], len(own_cov),
        own_cov == own_keys and len(own_keys) == REFERENCE["proprios"] and not duplicates)
    return rows
