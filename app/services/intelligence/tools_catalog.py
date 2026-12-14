"""Ferramentas aprofundadas de Produtos, Catálogos e Comparação Competitiva para o PRM Intelligence.

- Busca técnica real sobre atributos (``attribute_observations``), famílias, marcas, fontes e preços autorizados.
- Nunca inventa especificações técnicas, equivalências ou valores: quando não há dados suficientes, informa exatamente.
"""
from __future__ import annotations

import uuid
from typing import Literal
from urllib.parse import quote

from pydantic import Field
from sqlalchemy import select

from app.models.refined_catalog import RefinedCatalogItem
from app.services.access import MANAGERS
from app.services.intelligence.tools import Args, Tool, ToolError, _http, _prices
from app.services.refined_catalog import plain
from app.services.refined_catalog_database import database_manifest, source_registry


class TechnicalProductSearchArgs(Args):
    texto: str = Field(default="", max_length=250, description="Nome, código, modelo, marca ou aplicação.")
    especificacoes: list[str] = Field(default_factory=list, max_length=12, description="Especificações técnicas desejadas (ex.: ['M12', 'PNP', 'NA', '24V']).")
    origem: Literal["todas", "nossa_base", "concorrencia"] = "todas"
    fonte: str = Field(default="", max_length=60, description="Código da fonte (ex.: choice, portwell, sag, eco, dimensional).")
    marca: str = Field(default="", max_length=120)
    familia: str = Field(default="", max_length=120)
    preco_min: float | None = Field(default=None, ge=0)
    preco_max: float | None = Field(default=None, ge=0)
    limite: int = Field(default=15, ge=1, le=30)


def _visible_amounts(ctx, item) -> list[float]:
    amounts = []
    for p in ((item.get("commercial") or {}).get("prices") or []):
        if not isinstance(p, dict) or p.get("amount") is None:
            continue
        if p.get("visibility") == "internal_only" and ctx.user.role not in MANAGERS:
            continue
        try:
            amounts.append(float(p["amount"]))
        except (TypeError, ValueError):
            pass
    return amounts


def _attr_text(item: dict) -> tuple[str, list[dict]]:
    attrs = []
    parts = []
    for a in (item.get("attribute_observations") or []):
        if not isinstance(a, dict):
            continue
        label = str(a.get("label") or a.get("key") or "").strip()
        val = str(a.get("raw") if a.get("raw") not in (None, "") else a.get("normalized") or "").strip()
        unit = str(a.get("unit") or "").strip()
        if label and val:
            attrs.append({"atributo": label, "valor": f"{val} {unit}".strip()})
            parts.append(f"{label} {val} {unit}")
    return " ".join(parts), attrs


def search_technical_products(ctx, args: TechnicalProductSearchArgs):
    manifest = database_manifest(ctx.db, ctx.user.organization_id)
    if not manifest:
        return {"total": 0, "produtos": [], "observacao": "Não há base de catálogos publicada nesta organização."}
    sources = source_registry(manifest)
    own_sources = {k for k, v in sources.items() if v["kind"] == "own"}
    comp_sources = {k for k, v in sources.items() if v["kind"] == "competitor"}

    stmt = select(RefinedCatalogItem.payload).where(
        RefinedCatalogItem.run_id == manifest["run_id"],
        RefinedCatalogItem.public_catalog.is_(True),
    )
    if args.origem == "nossa_base" and own_sources:
        stmt = stmt.where(RefinedCatalogItem.source_id.in_(own_sources))
    elif args.origem == "concorrencia" and comp_sources:
        stmt = stmt.where(RefinedCatalogItem.source_id.in_(comp_sources))
    if args.fonte:
        src = args.fonte.strip().casefold()
        if src not in sources:
            raise ToolError("Fonte inexistente. Fontes disponíveis: " + ", ".join(sources))
        stmt = stmt.where(RefinedCatalogItem.source_id == src)

    terms = [plain(t) for t in args.especificacoes if plain(t)]
    free_tokens = [t for t in plain(args.texto).split() if len(t) >= 2]
    brand_needle = plain(args.marca)
    family_needle = plain(args.familia)

    ranked = []
    for item in ctx.db.scalars(stmt):
        brand_val = plain(item.get("brand_claimed") or "")
        if brand_needle and brand_needle not in brand_val:
            continue
        fam_label = (item.get("classification") or {}).get("family_label") or ""
        fam_val = plain(f"{item.get('family_id') or ''} {fam_label}")
        if family_needle and family_needle not in fam_val:
            continue

        if args.preco_min is not None or args.preco_max is not None:
            amounts = _visible_amounts(ctx, item)
            if not amounts:
                continue
            if args.preco_min is not None and not any(a >= args.preco_min for a in amounts):
                continue
            if args.preco_max is not None and not any(a <= args.preco_max for a in amounts):
                continue

        attr_str, attr_list = _attr_text(item)
        hay_base = plain(" ".join([
            str(item.get("sku") or ""),
            str(item.get("title_display") or ""),
            str(item.get("title_search") or ""),
            str(item.get("brand_claimed") or ""),
            str(fam_label),
            str(item.get("description") or ""),
        ]))
        hay_attr = plain(attr_str)
        hay_all = f"{hay_base} {hay_attr}".strip()

        score = 0
        matched_specs = []
        if free_tokens:
            hits = sum(1 for t in free_tokens if t in hay_all)
            if hits == 0 and terms == []:
                continue
            score += hits * 3
            if plain(args.texto) and plain(args.texto) in hay_base:
                score += 5
        for spec in terms:
            spec_words = spec.split()
            if all(w in hay_all for w in spec_words):
                score += 6
                matched_specs.append(spec)
            elif any(w in hay_all for w in spec_words):
                score += 2
                matched_specs.append(spec)
        if terms and not matched_specs:
            continue
        if not terms and not free_tokens:
            score = 1

        ranked.append((
            -score,
            item.get("title_display") or item.get("title_search") or "",
            {
                "id": item["item_id"],
                "nome": item.get("title_display") or item.get("title_search"),
                "codigo": item.get("sku"),
                "marca": item.get("brand_claimed"),
                "fonte": sources.get(item["source_id"], {}).get("name", item["source_id"]),
                "origem": "nossa base" if item["source_id"] in own_sources else "concorrência",
                "familia": fam_label or None,
                "especificacoes_atendidas": matched_specs,
                "atributos": attr_list[:14],
                "precos": _prices(ctx, item),
                "url_catalogo": item.get("url") or (item.get("source") or {}).get("url"),
                "link": "/catalogos?q=" + quote(str(item.get("sku") or item.get("title_search") or "")),
            },
        ))

    ranked.sort(key=lambda r: (r[0], r[1]))
    results = [r[2] for r in ranked[:args.limite]]
    return {
        "total_encontrado": len(ranked),
        "exibidos": len(results),
        "produtos": results,
        "observacao": (
            "Nenhum produto atendeu exatamente aos critérios informados nos catálogos publicados."
            if not results else "Especificações e preços exibidos exatamente conforme publicados no PRM."
        ),
    }


class ProductDetailArgs(Args):
    produto_id: uuid.UUID | None = Field(default=None, description="Id do produto (item_id).")
    codigo: str = Field(default="", max_length=120, description="Código/SKU do produto, se não tiver o id.")


def product_detail_tool(ctx, args: ProductDetailArgs):
    if not args.produto_id and not args.codigo:
        raise ToolError("Informe produto_id ou codigo (SKU).")
    manifest = database_manifest(ctx.db, ctx.user.organization_id)
    if not manifest:
        return {"encontrado": False, "observacao": "Não há base de catálogos publicada."}
    sources = source_registry(manifest)
    own_sources = {k for k, v in sources.items() if v["kind"] == "own"}

    item = None
    if args.produto_id:
        item = ctx.db.scalar(select(RefinedCatalogItem.payload).where(
            RefinedCatalogItem.run_id == manifest["run_id"],
            RefinedCatalogItem.item_id == args.produto_id,
            RefinedCatalogItem.public_catalog.is_(True),
        ))
    else:
        needle = plain(args.codigo)
        for cand in ctx.db.scalars(select(RefinedCatalogItem.payload).where(
                RefinedCatalogItem.run_id == manifest["run_id"],
                RefinedCatalogItem.public_catalog.is_(True))):
            if plain(cand.get("sku") or "") == needle or needle in plain(cand.get("title_search") or ""):
                item = cand
                break
    if not item:
        raise ToolError("Produto não encontrado na base publicada.")
    _, attr_list = _attr_text(item)
    return {
        "id": item["item_id"],
        "nome": item.get("title_display") or item.get("title_search"),
        "codigo": item.get("sku"),
        "marca": item.get("brand_claimed"),
        "fonte": sources.get(item["source_id"], {}).get("name", item["source_id"]),
        "origem": "nossa base" if item["source_id"] in own_sources else "concorrência",
        "familia": (item.get("classification") or {}).get("family_label"),
        "descricao": (item.get("description") or "")[:2000] or None,
        "atributos": attr_list,
        "precos": _prices(ctx, item),
        "url_catalogo": item.get("url") or (item.get("source") or {}).get("url"),
        "link": "/catalogos?q=" + quote(str(item.get("sku") or item.get("title_search") or "")),
    }


class CompetitionOppArgs(Args):
    familia: str = Field(default="", max_length=120)
    concorrente: str = Field(default="", max_length=60)
    busca: str = Field(default="", max_length=120)
    grupo: Literal["", "temos", "lacuna", "pendente"] = ""
    pagina: int = Field(default=1, ge=1, le=200)


def competition_opportunities_tool(ctx, args: CompetitionOppArgs):
    from app.routers import catalog_comparison as routes
    opp = _http(lambda: routes.opportunities(db=ctx.db, auth=ctx.auth, run_id=None, family=args.familia, external_source=args.concorrente))
    cov = _http(lambda: routes.coverage(db=ctx.db, auth=ctx.auth, direction="externo", source=args.concorrente,
                                         family=args.familia, state="", q=args.busca, page=args.pagina, run_id=None, grupo=args.grupo))
    return {"oportunidades": opp.get("groups", [])[:20], "cobertura_total": cov.get("total"),
            "itens": cov.get("itens", [])[:20], "link": "/comparador/catalogos"}


class ReviewPairArgs(Args):
    par_id: uuid.UUID
    decisao: Literal["mesmo_item", "alternativa_validada", "rejeitado"]
    justificativa: str = Field(min_length=5, max_length=2000)


def _review_pair_preview(ctx, args: ReviewPairArgs):
    if ctx.user.role not in MANAGERS:
        raise ToolError("Somente gestores e desenvolvedores podem revisar pares do Comparador de catálogos.")
    return f"Registrar revisão do par {args.par_id} como '{args.decisao}' — justificativa: {args.justificativa}"


def review_pair_tool(ctx, args: ReviewPairArgs):
    from app.routers import catalog_comparison as routes
    body = routes.ReviewInput(pair_id=args.par_id, decision=args.decisao, justification=args.justificativa)
    return _http(lambda: routes.review(body, ctx.db, ctx.auth))


class CatalogQualityArgs(Args):
    catalogo: str = Field(default="", max_length=80)
    fabricante: str = Field(default="", max_length=120)
    problema: str = Field(default="", max_length=120)
    busca: str = Field(default="", max_length=120)
    limite: int = Field(default=20, ge=1, le=50)


def catalog_quality_tool(ctx, args: CatalogQualityArgs):
    from app.routers import catalog_quality as routes
    summary = _http(lambda: routes.summary(auth=ctx.auth))
    listing = _http(lambda: routes.products(
        auth=ctx.auth, page=1, size=args.limite, catalog=args.catalogo,
        manufacturer=args.fabricante, category="", problem=args.problema, q=args.busca,
    ))
    return {"resumo": summary, "produtos": listing.get("items", [])[:args.limite], "link": "/qualidade-catalogos"}


def catalog_tools() -> list[Tool]:
    return [
        Tool("buscar_produtos_tecnicos", "Pesquisa avançada no catálogo publicado por código, nome, descrição, marca, família, fonte, "
             "especificações técnicas (atributos como M12, PNP, NA, tensão, fanless, RS-232) e faixa de preço autorizada.",
             TechnicalProductSearchArgs, "read", search_technical_products, "Pesquisando especificações técnicas"),
        Tool("consultar_detalhe_produto", "Consulta a ficha técnica completa de um produto (todos os atributos publicados, preço autorizado, link/catálogo).",
             ProductDetailArgs, "read", product_detail_tool, "Consultando ficha técnica do produto"),
        Tool("consultar_oportunidades_concorrencia", "Consulta lacunas e cobertura nossa × concorrência no Comparador de catálogos.",
             CompetitionOppArgs, "read", competition_opportunities_tool, "Analisando cobertura e lacunas"),
        Tool("revisar_par_concorrencia", "Registra decisão humana em um par do Comparador de catálogos (gestores). Sempre pede confirmação.",
             ReviewPairArgs, "write", review_pair_tool, "Preparando revisão de par", _review_pair_preview, always_confirm=True),
        Tool("consultar_qualidade_catalogo", "Resumo e itens da análise de Qualidade de Catálogos (inconsistências, atributos faltantes).",
             CatalogQualityArgs, "read", catalog_quality_tool, "Consultando qualidade dos catálogos"),
    ]
