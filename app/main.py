import logging
import sys
from pathlib import Path

from fastapi import FastAPI, Depends
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.config import get_settings
from app.routers import auth, catalog, digitalizacao, health, operations, pages, registration
from app.routers import meetings, meeting_demo
from app.routers import datasheet_batches
from app.routers import store_integrations
from app.routers import store_registration
from app.routers import batch_publication
from app.routers import image_resolution
from app.routers import store_file_removal
from app.routers import accounts
from app.routers import password
from app.routers import local_uploads
from app.routers import weekly_agenda
from app.routers import suppliers
from app.routers import supplier_ai
from app.routers import catalog_imports
from app.routers import notifications
from app.routers import product_radar
from app.routers import catalog_comparison
from app.routers import commercial_flow, data_exports, supplier_imports
from app.routers import catalog_quality
from app.routers import security
from app.routers import intelligence, intelligence_automation
from app.dependencies import require_module_access
from app.services.body_limit import AnonymousBodyLimitMiddleware
from app.services.http_security import SameOriginMiddleware, SecurityHeadersMiddleware, allowed_host_list


settings = get_settings()

# Auditoria de segurança (prm.audit: contas/senhas; prm.auth: login negado/bloqueado) vai para o stdout do contêiner.
_prm_log = logging.getLogger("prm")
if not _prm_log.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    _prm_log.addHandler(_handler)
    _prm_log.setLevel(logging.INFO)
app = FastAPI(
    title="PRM",
    version="0.1.0",
    description="Dashboard interno de inteligência de catálogos e colaboração.",
    # Documentação interativa só quando ligada explicitamente (PRM_API_DOCS_ENABLED=true, desenvolvimento).
    docs_url="/docs" if settings.api_docs_enabled else None,
    redoc_url="/redoc" if settings.api_docs_enabled else None,
    openapi_url="/openapi.json" if settings.api_docs_enabled else None,
)
if allowed_host_list(settings.allowed_hosts):
    app.add_middleware(SameOriginMiddleware, allowed_hosts=allowed_host_list(settings.allowed_hosts))
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_host_list(settings.allowed_hosts))
else:
    # Sem lista de hosts, a proteção de mesma origem continua ativa comparando Origin/Referer com o Host.
    app.add_middleware(SameOriginMiddleware)
app.add_middleware(AnonymousBodyLimitMiddleware)  # antes de qualquer parse: sem login, corpo de no máximo 1 MiB
app.add_middleware(SecurityHeadersMiddleware)  # último adicionado = mais externo: cobre também o 400 de host
app.mount("/static", StaticFiles(directory=Path("app/static")), name="static")
app.include_router(health.router)
app.include_router(auth.router)
app.include_router(notifications.router, dependencies=[Depends(require_module_access)])  # antes do Planner
for protected in (catalog, digitalizacao, datasheet_batches, store_integrations,
                  store_registration, batch_publication, image_resolution, local_uploads, store_file_removal, registration, operations, meetings, meeting_demo, weekly_agenda):
    app.include_router(protected.router, dependencies=[Depends(require_module_access)])
app.include_router(accounts.router)
app.include_router(password.router)
app.include_router(supplier_imports.router, dependencies=[Depends(require_module_access)])  # antes de /fornecedores/{id}
app.include_router(suppliers.router, dependencies=[Depends(require_module_access)])
app.include_router(supplier_ai.router, dependencies=[Depends(require_module_access)])
app.include_router(catalog_imports.router, dependencies=[Depends(require_module_access)])
app.include_router(product_radar.router, dependencies=[Depends(require_module_access)])
app.include_router(catalog_comparison.router, dependencies=[Depends(require_module_access)])
app.include_router(commercial_flow.router, dependencies=[Depends(require_module_access)])
app.include_router(data_exports.router, dependencies=[Depends(require_module_access)])
app.include_router(catalog_quality.router, dependencies=[Depends(require_module_access)])  # gestor/desenvolvedor
app.include_router(security.router)  # etapas do login (só o cookie de autenticação incompleta)
app.include_router(security.api, dependencies=[Depends(require_module_access)])
app.include_router(intelligence.router, dependencies=[Depends(require_module_access)])  # 404 sem PRM_INTELLIGENCE_ENABLED
app.include_router(intelligence_automation.router)  # token de automação próprio (n8n); 404 sem as flags
app.include_router(pages.router)  # Catch-all page route must follow the API routes.
