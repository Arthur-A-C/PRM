"""Explicit module allowlists; unknown roles are denied, never promoted."""
import re
from copy import deepcopy
from fastapi import HTTPException

ROLES = ("desenvolvedor", "gestor", "vendedor")
MANAGERS = frozenset({"desenvolvedor", "gestor"})
SELLER_PAGES = frozenset({"/catalogos", "/comparacao-atual", "/comparacao-direta",
                         "/cards", "/reunioes", "/planner", "/alertas", "/fornecedores", "/radar-produtos",
                         "/comparador/catalogos", "/concorrentes", "/exportacoes",
                         "/meu-perfil/seguranca", "/intelligence"})


def require_management(user):
    if user.role not in MANAGERS:
        raise HTTPException(403, "Acesso restrito a desenvolvedores e gestores.")


def api_allowed(role, path):
    if role in MANAGERS:
        return True
    if role != "vendedor":
        return False
    return bool(re.fullmatch(
        r"/api/v1/(?:auth/(?:me|logout)|filters/options|products(?:/[\w-]+)?|"
        r"comparisons(?:/[\w-]+)?|planner(?:/.*)?|fornecedores(?:/.*)?|radar(?:/.*)?|comparador-catalogos(?:/.*)?|comercial(?:/.*)?|exportacoes(?:/.*)?|intelligence(?:/.*)?|"
        r"seguranca/(?!admin(?:/|$))[\w/-]+)", path.rstrip("/")))


def visible_navigation(role, items):
    return tuple((label, path) for label, path in items
                 if role in MANAGERS or (role == "vendedor" and path in SELLER_PAGES))


def public_product_data(value):
    """Remove import provenance from legacy product/comparison responses for sellers."""
    hidden = {"source", "raw_payload", "import_run_id", "source_record_id", "file_sha256",
              "row_number", "sheet_name", "original_filename", "exclusion_reason", "method"}
    if isinstance(value, dict):
        return {k: public_product_data(v) for k, v in value.items() if k not in hidden}
    if isinstance(value, list):
        return [public_product_data(v) for v in value]
    return deepcopy(value)


def run_tenant(auth):
    """Tenant scope for Digitalização runs (stored on disk, not in the database).

    Runs written before tenant scoping have no organization; they stay visible only while
    the deployment has exactly one organization.
    """
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from app.db import get_engine
    from app.models.identity import Organization
    from app.services.digitalization_storage import Tenant

    try:
        with Session(get_engine()) as db:
            organizations = db.scalar(select(func.count(Organization.id))) or 0
    except Exception:  # sem banco para contar: falha fechada (só execuções já marcadas com a organização)
        organizations = 0
    return Tenant(str(auth.user.organization_id), legacy=organizations == 1)


def require_server_data(auth):
    """Server folders (Cadastro, Resolução de imagens) and store exports belong to the store
    organization (PRM_STORE_ORGANIZATION_ID). Other organizations only use their own uploads.
    When the variable is unset (single-tenant installs) the previous behaviour is kept."""
    from app.services.store_config import StoreSettings

    owner = StoreSettings().organization_id
    if owner and str(auth.user.organization_id) != owner:
        raise HTTPException(status_code=403, detail="Pastas e exportações do servidor não pertencem a esta organização.")
