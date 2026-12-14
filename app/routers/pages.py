import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import DatabaseNotConfigured, get_engine
from app.dependencies import AppSettings, DbSession
from app.models import Company, Offer
from app.repositories.catalog import (
    CatalogFilters,
    company_focus_order,
    comparison_preview,
    filter_options,
    list_offers,
)
from app.repositories.comparisons import save_comparison
from app.routers.auth import clear_auth_cookies, open_session, set_auth_cookies, set_challenge_cookie
from app.services.auth import authenticate, create_login_session, find_auth_context
from app.services import login_flow, login_throttle
from app.services.catalog_import import parse_decimal
from app.services.refined_catalog_database import database_manifest, list_refined_items, current_items, current_comparison
from app.services.current_analysis import summarize_current
from app.services.operations_overview import operations_overview
from app.services.security import secrets_match
from app.services.access import MANAGERS, SELLER_PAGES, run_tenant, visible_navigation


router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory="app/templates")


NAV_ITEMS = (
    ("Fornecedores", "/fornecedores"),
    ("Dashboard", "/"),
    ("PRM Intelligence", "/intelligence"),
    ("Catálogos", "/catalogos"),
    ("Digitalização", "/digitalizacao"),
    ("Integrações WooCommerce", "/integracoes-woocommerce"),
    ("Comparador", "/comparador"),
    ("Radar de Produtos", "/radar-produtos"),
    ("Web Scraping de Concorrentes", "/concorrentes"),
    ("Aplicações e regiões", "/aplicacoes-regioes"),
    # Cards e Reuniões saíram da navegação: o Planner é o centro operacional (rotas antigas redirecionam).
    ("Planner", "/planner"),
    ("Meus alertas", "/alertas"),
    ("Gestão", "/gestao"),
    ("Segurança", "/administracao/seguranca"),
    ("Importações e qualidade", "/importacoes"),
    ("Exportações", "/exportacoes"),
    ("Qualidade dos Catálogos", "/dados/qualidade-catalogos"),
)


def require_page_auth(request: Request, db: DbSession, settings: AppSettings):
    context = find_auth_context(db, request.cookies.get(settings.session_cookie_name), settings)
    if context is None:
        return None
    return context


def render_shell(request: Request, settings: AppSettings, title: str, extra_context=None):
    raw_token = request.cookies.get(settings.session_cookie_name)
    if not raw_token:
        return RedirectResponse("/login", status_code=303)
    try:
        engine = get_engine()
    except DatabaseNotConfigured as exc:
        # O motivo (variável ausente) vai para o log do servidor, não para o navegador.
        import logging
        logging.getLogger(__name__).error("Banco não configurado: %s", exc)
        raise HTTPException(status_code=503, detail="Banco de dados indisponível.") from exc
    with Session(engine) as db:
        auth = find_auth_context(db, raw_token, settings)
        if auth is None:
            # Cookie presente mas sessão vencida/revogada: avisa no login e descarta os cookies velhos.
            expired = RedirectResponse("/login?sessao=expirada", status_code=303)
            for name in (settings.session_cookie_name, settings.csrf_cookie_name):
                expired.delete_cookie(name, path="/")
            return expired
        if title == "Comparador":
            return RedirectResponse("/comparador/catalogos", status_code=303)
        if auth.user.role not in MANAGERS:
            if auth.user.role == "vendedor" and request.url.path in {"/", "/comparador"}:
                return RedirectResponse("/catalogos", status_code=303)
            if auth.user.role != "vendedor" or request.url.path not in SELLER_PAGES:
                raise HTTPException(403, "Seu nível de acesso não permite esta página.")
            if request.query_params.get("internal") == "1" or request.query_params.get("group") == "quality_review":
                raise HTTPException(403, "Detalhes internos de importação são restritos.")
        if title in {"Integrações WooCommerce", "Cadastro via API", "Publicação em Lote", "Resolução de Imagens", "Remoção de Arquivos", "Pauta Semanal"} and auth.user.role not in {"gestor", "desenvolvedor"}:
            raise HTTPException(403, "Somente gestores podem consultar integrações.")
        if title == "Central de Segurança" and auth.user.role not in {"gestor", "desenvolvedor"}:
            raise HTTPException(403, "Acesso restrito à administração.")
        companies = db.scalars(
            select(Company)
            .where(Company.organization_id == auth.user.organization_id, Company.active.is_(True))
            .order_by(*company_focus_order())
        ).all()
        page_context = {
            "title": title,
            "user": auth.user,
            "nav_items": tuple(item for item in visible_navigation(auth.user.role, NAV_ITEMS)
                               if item[1] != "/intelligence" or settings.intelligence_enabled)
            + ((("Comparador de catálogos", "/comparador/catalogos"),) if auth.user.role == "vendedor" else ()),
            "companies": companies,
            "active_path": request.url.path,
            "csrf_token": request.cookies.get(settings.csrf_cookie_name, ""),
            "password_min_length": settings.password_min_length,
        }
        page_context.update(extra_context or {})
        if title in {"Comparador", "Catálogos", "Importações e qualidade"} and inspect(engine).has_table("cmp_runs"):
            from app.services.catalog_comparison.store import dashboard_summary
            page_context["cmp_summary"] = dashboard_summary(db, auth.user.organization_id)
        # "Catálogo e mapa competitivo": topo do Comparador de catálogos
        portfolio_page = title == "Comparador de catálogos"
        if portfolio_page and inspect(engine).has_table("cmp_runs"):
            from app.services.market_map import for_organization as market_map
            page_context["market_map"] = market_map(db, auth.user.organization_id)
        refined_manifest = database_manifest(db, auth.user.organization_id) if inspect(engine).has_table("refined_catalog_runs") else None
        if title in {'Catálogos', 'Dashboard', 'Comparador', 'Importações e qualidade', 'Comparador de catálogos'}:
            from app.services.catalog_publication import publication_status
            page_context['catalog_publication'] = publication_status(db, auth.user.organization_id)
            from app.services.refined_catalog_database import source_registry
            page_context['analysis_sources'] = source_registry(refined_manifest)
        page_context["refined_analysis"] = refined_manifest if title in {"Dashboard", "Comparador", "Importações e qualidade", "Comparador de catálogos"} else None
        if title == "Comparador de catálogos":
            page_context["current_analysis"] = summarize_current(refined_manifest)
        if title in {"Dashboard", "Comparador", "Importações e qualidade"}:
            page_context["current_analysis"] = summarize_current(refined_manifest)
            # O Dashboard lê a digitalização pelo navegador (overview.js); só o painel operacional completo precisa dela aqui.
            if title != "Dashboard":
                page_context["operations"] = operations_overview(tenant=run_tenant(auth)) if auth.user.role in {"gestor", "desenvolvedor"} else {"status": "restricted", "items": []}
            return templates.TemplateResponse(request=request, name="shell.html", context=page_context)
        if title == "Comparação atual":
            try:
                ids = [uuid.UUID(value) for value in request.query_params.getlist("item")]
                if not 2 <= len(set(ids)) <= 8 or len(ids) != len(set(ids)):
                    raise ValueError("Selecione entre 2 e 8 produtos distintos.")
                items = current_items(db, auth.user.organization_id, ids,
                                      run_id=request.query_params.get("run_id"), internal=auth.user.role in {"gestor", "desenvolvedor"})
                page_context["current_comparison"] = current_comparison(items)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            return templates.TemplateResponse(request=request, name="shell.html", context=page_context)
        if title == "Catálogos":
            query = request.query_params
            if refined_manifest and query.get("view") != "legacy":
                try:
                    refined_page = int(query.get("page", "1"))
                except ValueError:
                    refined_page = 1
                page_context["refined_catalog"] = list_refined_items(
                    db, auth.user.organization_id, source=query.get("source", ""),
                    family=query.get("family", ""), search=query.get("q", ""), page=refined_page,
                    internal=query.get("internal") == "1" and auth.user.role in {"gestor", "desenvolvedor"},
                    group=query.get("group", ""),
                    source_group=query.get("source_group", ""),
                )
                if query.get("reference"):
                    try:
                        reference = current_items(db, auth.user.organization_id, [uuid.UUID(query["reference"])],
                                                  run_id=query.get("run_id"), internal=auth.user.role in {"gestor", "desenvolvedor"})
                        page_context["catalog_reference"] = reference[0]
                    except ValueError as exc:
                        raise HTTPException(status_code=422, detail=str(exc)) from exc
                    except LookupError as exc:
                        raise HTTPException(status_code=404, detail=str(exc)) from exc
                page_context["refined_pagination"] = urlencode([(k, v) for k, v in query.multi_items() if k != "page"])
                return templates.TemplateResponse(request=request, name="shell.html", context=page_context)
            try:
                page = max(1, int(query.get("page", "1")))
            except ValueError:
                page = 1
            page_size = int(query.get("page_size")) if query.get("page_size") in {"24", "48", "100", "200"} else 100
            filter_error = None
            prices: dict[str, Decimal | None] = {"price_min": None, "price_max": None}
            for key in prices:
                if query.get(key):
                    try:
                        parsed = parse_decimal(query[key])
                        if parsed is None or not parsed.is_finite() or parsed < 0:
                            raise InvalidOperation
                        prices[key] = parsed
                    except (InvalidOperation, ValueError):
                        filter_error = "Informe preços válidos e não negativos."
                        prices = {"price_min": None, "price_max": None}
                        break
            modality = query.get("modality") if query.get("modality") in {"venda", "pix", "cartao"} else None
            if prices["price_min"] is not None and prices["price_max"] is not None and prices["price_min"] > prices["price_max"]:
                filter_error = "O preço mínimo não pode superar o máximo."
                prices = {"price_min": None, "price_max": None}
            search = (query.get("q") or "")[:200]
            if len(search.split()) > 8:
                filter_error = "Use no máximo oito termos na pesquisa."
                search = ""
            catalog_filters = CatalogFilters(
                source_group=query.get("source_group") if query.get("source_group") in {"internal", "competitor"} else None,
                search=search or None,
                companies=tuple(value for value in query.getlist("company") if value),
                brands=tuple(value for value in query.getlist("brand") if value),
                availability=tuple(value for value in query.getlist("availability") if value),
                family_group=(query.get("family_group") or "")[:255] or None,
                modality=modality,
                price_min=prices["price_min"],
                price_max=prices["price_max"],
            )
            page_context["catalog"] = list_offers(
                db,
                auth.user.organization_id,
                catalog_filters,
                page=page,
                page_size=page_size,
            )
            page_context["filter_options"] = filter_options(db, auth.user.organization_id)
            page_context["selected_filters"] = catalog_filters
            page_context["filter_error"] = filter_error
            page_context["search_input"] = (query.get("q") or "")[:200]
            page_context["price_inputs"] = {
                "min": query.get("price_min", ""),
                "max": query.get("price_max", ""),
            }
            page_context["pagination_query"] = urlencode(
                [(key, value) for key, value in query.multi_items() if key != "page"]
            )
        elif title == "Comparação direta":
            try:
                offer_ids = [uuid.UUID(value) for value in request.query_params.getlist("offer")]
                reference_raw = request.query_params.get("reference")
                reference_id = uuid.UUID(reference_raw) if reference_raw else None
                if not 2 <= len(set(offer_ids)) <= 8:
                    raise ValueError("Selecione entre 2 e 8 produtos distintos.")
                conditions = [
                    Offer.organization_id == auth.user.organization_id,
                    Offer.id.in_(offer_ids),
                    Offer.active.is_(True),
                ]
                if auth.user.role not in {"gestor", "desenvolvedor"}:
                    conditions.append(Offer.excluded_from_analytics.is_(False))
                allowed = set(db.scalars(select(Offer.id).where(*conditions)))
                if allowed != set(offer_ids):
                    raise LookupError("Um dos produtos selecionados não está disponível para comparação.")
                page_context["direct"] = comparison_preview(
                    db, auth.user.organization_id, offer_ids, reference_offer_id=reference_id,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
    return templates.TemplateResponse(
        request,
        "shell.html",
        page_context,
    )


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, senha: str = "", sessao: str = ""):
    notice = ("Senha alterada. Entre com a nova senha." if senha == "alterada"
              else "Sua sessão terminou. Entre novamente." if sessao == "expirada" else None)
    return templates.TemplateResponse(
        request, "login.html", {"title": "Entrar", "error": None, "notice": notice}
    )


@router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    db: DbSession,
    settings: AppSettings,
    email: str = Form(..., max_length=320),
    password: str = Form(..., max_length=1024),
):
    wait = login_throttle.retry_after(db, settings, email, login_throttle.client_ip(request))
    if wait:
        login_throttle.record(db, request, email, "blocked")
        db.commit()
        return templates.TemplateResponse(
            request,
            "login.html",
            {"title": "Entrar", "error": f"Muitas tentativas sem sucesso. Tente novamente em {max(1, wait // 60)} min."},
            status_code=429,
            headers={"Retry-After": str(wait)},
        )
    user = authenticate(db, email, password)
    if user is None:
        login_throttle.record(db, request, email, "failure")
        db.commit()
        return templates.TemplateResponse(
            request,
            "login.html",
            {"title": "Entrar", "error": "E-mail ou senha inválidos."},
            status_code=401,
        )
    if settings.enforce_password_policy_on_login and len(password) < settings.password_min_length:
        login_throttle.record(db, request, email, "success", user.id)
        db.commit()  # senha correta, mas fora da política: troca obrigatória antes de abrir sessão
        return RedirectResponse("/conta/senha?motivo=politica", status_code=303)
    outcome = login_flow.after_password(db, settings, request, user, email)
    db.commit()
    if outcome.kind in ("totp", "enroll"):
        response = RedirectResponse("/login/verificacao" if outcome.kind == "totp" else "/login/configurar-2fa",
                                    status_code=303)
        set_challenge_cookie(response, outcome.challenge, outcome.kind, settings)
        return response
    response = RedirectResponse("/", status_code=303)
    open_session(response, outcome.created, settings)
    return response


@router.post("/logout")
def logout_page(
    request: Request,
    db: DbSession,
    settings: AppSettings,
    csrf_token: str = Form(...),
):
    auth = require_page_auth(request, db, settings)
    if auth is None:
        return RedirectResponse("/login", status_code=303)
    if not secrets_match(auth.login_session.csrf_hash, csrf_token):
        raise HTTPException(status_code=403, detail="Token CSRF inválido.")
    auth.login_session.revoked_at = datetime.now(timezone.utc)
    auth.login_session.revoked_reason = "saída (logout)"
    db.commit()
    response = RedirectResponse("/login", status_code=303)
    clear_auth_cookies(response, settings)
    return response


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, settings: AppSettings):
    return render_shell(request, settings, "Dashboard")


@router.get("/comparacao-direta", response_class=HTMLResponse)
def direct_comparison(request: Request, settings: AppSettings):
    return render_shell(request, settings, "Comparação direta")


@router.get("/comparacao-atual", response_class=HTMLResponse)
def current_comparison_page(request: Request, settings: AppSettings):
    return render_shell(request, settings, "Comparação atual")


@router.post("/comparador/salvar")
def save_comparison_page(
    request: Request,
    db: DbSession,
    settings: AppSettings,
    title: str = Form(...),
    offer: list[str] = Form(...),
    reference: str | None = Form(default=None),
    csrf_token: str = Form(...),
):
    auth = require_page_auth(request, db, settings)
    if auth is None:
        return RedirectResponse("/login", status_code=303)
    if not secrets_match(auth.login_session.csrf_hash, csrf_token):
        raise HTTPException(status_code=403, detail="Token CSRF inválido.")
    try:
        offer_ids = [uuid.UUID(value) for value in offer]
        reference_offer_id = uuid.UUID(reference) if reference else None
        comparison = save_comparison(
            db,
            organization_id=auth.user.organization_id,
            creator_id=auth.user.id,
            title=title,
            offer_ids=offer_ids,
            reference_offer_id=reference_offer_id,
            allow_excluded=auth.user.role in {"gestor", "desenvolvedor"},
        )
    except (ValueError, LookupError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    parameters = [("offer", str(offer_id)) for offer_id in offer_ids]
    if reference_offer_id is not None:
        parameters.append(("reference", str(reference_offer_id)))
    parameters.append(("saved", str(comparison.id)))
    return RedirectResponse(f"/comparador?{urlencode(parameters)}", status_code=303)


def planner_redirect(request: Request, view: str):
    """Links antigos de Cards/Reuniões continuam válidos e abrem o mesmo item dentro do Planner."""
    query = request.query_params
    target = [(key, query[key]) for key in ("activity", "meeting", "segment") if query.get(key)]
    if not query.get("activity") and not (view == "reunioes" and query.get("meeting")):
        target.insert(0, ("view", view))
    return RedirectResponse("/planner" + ("?" + urlencode(target) if target else ""), status_code=303)


@router.get("/cards")
def cards_page(request: Request):
    return planner_redirect(request, "revisao")


@router.get("/reunioes")
def meetings_page(request: Request):
    return planner_redirect(request, "reunioes")


@router.get("/{page:path}", response_class=HTMLResponse)
def feature_page(page: str, request: Request, settings: AppSettings):
    route_titles = {path.strip("/"): label for label, path in NAV_ITEMS if path != "/"}
    route_titles["digitalizacao/lotes"] = "Geração em Lote"
    route_titles["digitalizacao/cadastro-api"] = "Cadastro via API"
    route_titles["digitalizacao/publicacao-lote"] = "Publicação em Lote"
    route_titles["digitalizacao/resolucao-imagens"] = "Resolução de Imagens"
    route_titles["digitalizacao/remocao-arquivos"] = "Remoção de Arquivos"
    route_titles["reunioes/pauta-semanal"] = "Pauta Semanal"
    route_titles["comparador/catalogos"] = "Comparador de catálogos"
    route_titles["administracao/seguranca"] = "Central de Segurança"
    route_titles["meu-perfil/seguranca"] = "Minha segurança"
    if page not in route_titles or (page == "intelligence" and not settings.intelligence_enabled):
        raise HTTPException(status_code=404, detail="Página não encontrada.")
    return render_shell(request, settings, route_titles[page])
