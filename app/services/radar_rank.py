"""Tipo de novidade e relevância comercial de uma descoberta (Radar 2.0). Só critérios verificáveis.

Nunca estima vendas, faturamento ou demanda: a quantidade de empresas que anunciam o produto é exibida como
"fontes comerciais identificadas", não como popularidade.
"""
from app.services.refined_catalog import plain

NOVELTY_LABELS = {
    "already_sold": "Já comercializado",
    "possible_duplicate": "Possível duplicidade",
    "equivalent_other_brand": "Equivalente de marca que não vendemos",
    "equivalent": "Equivalente de modelo que não vendemos",
    "possible_equiv_other_brand": "Possível equivalente de outra marca",
    "possible_equivalent": "Possível equivalente",
    "new_category": "Nova categoria",
    "new_brand": "Nova marca",
    "new_model": "Novo modelo",
}


def novelty_kind(status, brand, our_brands, category_known, equivalence=None):
    """Desdobra a classificação em tipo de oportunidade. ``None`` quando não há base para afirmar (indeterminado).

    ``equivalence`` = "possible" marca candidatos a equivalente que dependem de validação (não são descartados)."""
    brand_key = plain(brand or "")
    ours = {plain(b) for b in our_brands or [] if b}
    other_brand = bool(brand_key) and brand_key not in ours
    if status == "registered": return "already_sold"
    if status == "possible_duplicate": return "possible_duplicate"
    if status == "equivalent": return "equivalent_other_brand" if other_brand else "equivalent"
    if equivalence == "possible" and status in {"potential_novelty", "undetermined"}:
        return "possible_equiv_other_brand" if other_brand else "possible_equivalent"
    if status == "potential_novelty":
        if not category_known: return "new_category"
        return "new_brand" if other_brand else "new_model"
    return None


def relevance(product, *, status, kind, segment, adherence, source_count, related_count=0):
    """Pontuação 0–100 e motivos. ``segment``: dict do perfil (ou None); ``adherence``: 0–1 do casamento de segmento."""
    score, reasons = 0.0, []

    def add(points, text):
        nonlocal score
        if points:
            score += points
            reasons.append({"points": round(points, 1), "text": text})

    if segment and adherence >= 0.5:
        add(20 + min(10, segment.get("share", 0) * 100), f"Aderente ao segmento “{segment['label']}” do nosso catálogo "
            f"({segment['count']} produtos).")
    elif segment and adherence > 0:
        add(10, f"Relacionado ao segmento “{segment['label']}” (aderência parcial).")
    if status == "registered":
        return 5.0, [{"points": 5, "text": "Já comercializado: aparece no nosso catálogo com o mesmo código/marca."}]
    # Objetivo principal: encontrar equivalentes do que já vendemos, sobretudo de marcas/modelos que não comercializamos.
    if status == "equivalent":
        add(30, "Equivalente funcional confirmado de item que já vendemos (atributos críticos iguais).")
    elif kind in {"possible_equivalent", "possible_equiv_other_brand"}:
        add(22, "Possível equivalente de item que já vendemos: nada diverge no que define o produto; requer validação.")
    elif status == "potential_novelty":
        add(25, "Não encontrado no nosso catálogo (código do fabricante sem correspondente).")
    elif status in {"possible_duplicate", "undetermined"}:
        add(5, "Classificação inconclusiva: requer conferência manual.")
    if kind in {"equivalent_other_brand", "possible_equiv_other_brand"}:
        add(10, f"Marca que não comercializamos ({product.get('brand') or product.get('manufacturer')}): amplia o portfólio "
            "com outro fabricante.")
    elif kind == "equivalent":
        add(5, "Modelo que não comercializamos.")
    if kind == "new_category":
        add(10, "Categoria que não temos, encontrada a partir de um segmento nosso.")
    elif kind == "new_brand":
        add(8, f"Marca que não aparece no nosso catálogo ({product.get('brand')}).")
    elif kind == "new_model":
        add(5, "Modelo novo dentro de uma categoria que já comercializamos.")
    if source_count and source_count > 1:
        add(min(15, 5 * (source_count - 1)), f"Anunciado por {source_count} empresas brasileiras identificadas pelo Radar "
            "(quantidade de fontes, não indica volume de vendas).")
    quality = 0
    quality += 6 if product.get("part_number") else 0
    quality += 4 if product.get("brand") or product.get("manufacturer") else 0
    quality += 5 if len(product.get("specifications") or {}) >= 3 else 0
    quality += 2 if product.get("price") is not None else 0
    quality += 2 if product.get("image_url") else 0
    quality += 1 if product.get("category") else 0
    if quality:
        present = [label for label, ok in (("código do fabricante", product.get("part_number")),
                   ("marca", product.get("brand") or product.get("manufacturer")),
                   ("especificações", len(product.get("specifications") or {}) >= 3),
                   ("preço", product.get("price") is not None), ("foto", product.get("image_url"))) if ok]
        add(min(20, quality), "Dados verificáveis na fonte: " + ", ".join(present) + "." if present else "Dados parciais.")
    if related_count and status == "potential_novelty":
        reasons.append({"points": 0, "text": f"{related_count} itens nossos da mesma linha listados para comparação."})
    return round(min(100.0, score), 1), reasons
