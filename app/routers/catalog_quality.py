"""Qualidade dos Catálogos: API somente leitura (gestor/desenvolvedor), sobre o relatório SQLite gerado explicitamente.

Integração na Evolução Comercial (11/11/2026):
- a página `/dados/qualidade-catalogos` é servida pelo shell do PRM (menu, notificações, visual Premium) em pages.py;
- o router é registrado em main.py com `require_module_access` (vendedor não acessa a API);
- relatório padrão no volume persistente de exportações (`data/exports/catalog-quality/audit.sqlite`), sobrescrevível
  por `PRM_CATALOG_QUALITY_REPORT`. O relatório é aberto em modo somente leitura e nunca altera o catálogo.
"""
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.dependencies import CurrentAuth
from app.services.access import require_management
from app.services import catalog_quality as service

router = APIRouter(tags=['Qualidade dos Catálogos'])
DEFAULT_REPORT = 'data/exports/catalog-quality/audit.sqlite'


def report_path():
    return Path(os.environ.get('PRM_CATALOG_QUALITY_REPORT', DEFAULT_REPORT))


def artifact(auth):
    require_management(auth.user)
    path = report_path()
    if not path.is_file(): raise HTTPException(409, 'Auditoria ainda não preparada. Solicite a geração do relatório.')
    return path


@router.get('/api/v1/catalog-quality/summary')
def summary(auth: CurrentAuth):
    return service.summary(artifact(auth), auth.user.organization_id)


@router.get('/api/v1/catalog-quality/products')
def products(auth: CurrentAuth, page: int = Query(1, ge=1, le=10000), size: int = Query(50, ge=1, le=100),
             catalog: str = '', manufacturer: str = '', category: str = '', problem: str = '', q: str = Query('', max_length=200),
             minimum: float = Query(0, ge=0, le=100), maximum: float = Query(100, ge=0, le=100)):
    path = artifact(auth)
    if minimum > maximum: raise HTTPException(422, 'Faixa de pontuação inválida')
    try:
        return service.listing(path, auth.user.organization_id, dict(catalog=catalog, manufacturer=manufacturer,
            category=category, problem=problem, q=q, minimum=minimum, maximum=maximum), page, size)
    except ValueError as e: raise HTTPException(422, str(e)) from e


@router.get('/api/v1/catalog-quality/export.csv')
def export(auth: CurrentAuth, catalog: str = '', manufacturer: str = '', category: str = '', problem: str = '',
           q: str = Query('', max_length=200), minimum: float = Query(0, ge=0, le=100), maximum: float = Query(100, ge=0, le=100)):
    path = artifact(auth)
    filters = dict(catalog=catalog, manufacturer=manufacturer, category=category, problem=problem, q=q, minimum=minimum, maximum=maximum)
    if minimum > maximum: raise HTTPException(422, 'Faixa de pontuação inválida')
    try: service.criteria(auth.user.organization_id, filters)
    except ValueError as e: raise HTTPException(422, str(e)) from e
    return StreamingResponse(service.export_csv(path, auth.user.organization_id, filters), media_type='text/csv; charset=utf-8',
        headers={'Content-Disposition': 'attachment; filename="qualidade-catalogos.csv"', 'Cache-Control': 'no-store'})
