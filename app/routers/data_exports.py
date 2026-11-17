"""Central de Exportações (Dados → Exportações): catálogo de conjuntos, estimativa, pedidos em segundo plano, download."""
import hashlib
import shutil
import uuid
from datetime import date, datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.dependencies import AppSettings, CurrentAuth, DbSession
from app.models.commercial_data import DataExportJob
from app.models.identity import User
from app.services import data_exports as exports
from app.services.access import MANAGERS, ROLES
from app.services.security import secrets_match

router = APIRouter(prefix="/api/v1/exportacoes", tags=["Central de Exportações"])


def csrf_guard(auth: CurrentAuth, csrf: Annotated[str | None, Header(alias="X-CSRF-Token")] = None):
    if not csrf or not secrets_match(auth.login_session.csrf_hash, csrf):
        raise HTTPException(403, "Token CSRF inválido.")


def active(auth):
    if not auth.user.active or auth.user.role not in ROLES:
        raise HTTPException(403, "Usuário sem acesso.")


WRITE = [Depends(csrf_guard)]


def _serialize_user(db, user_id):
    """Pedidos simultâneos do mesmo usuário entram em fila até o commit: a contagem de jobs ativos e a inclusão do novo
    job viram uma operação só. PostgreSQL: trava consultiva da transação; SQLite (testes) é serializado pelo próprio banco."""
    if db.get_bind().dialect.name == "postgresql":
        key = int.from_bytes(hashlib.sha256(b"prm-export:" + user_id.bytes).digest()[:8], "big", signed=True)
        db.execute(select(func.pg_advisory_xact_lock(key)))


def _aware(moment):
    return moment if moment is None or moment.tzinfo else moment.replace(tzinfo=timezone.utc)


class DatasetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(max_length=40)
    fields: list[str] = Field(default_factory=list, max_length=80)
    filters: dict = Field(default_factory=dict)


class PeriodInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_: date | None = Field(default=None, alias="from")
    to: date | None = None


class ExportInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    datasets: list[DatasetInput] = Field(default_factory=list, max_length=20)
    all: bool = False
    format: Literal["csv", "xlsx", "zip"] = "xlsx"
    zip_inner: Literal["csv", "xlsx"] = "csv"
    period: PeriodInput | None = None


def _request(db, auth, body):
    payload = body.model_dump(mode="json", by_alias=True)
    payload["period"] = {k: v for k, v in (payload.get("period") or {}).items() if v}
    return exports.normalize_request(db, auth.user, payload)


@router.get("/catalogo")
def catalog(db: DbSession, auth: CurrentAuth, settings: AppSettings):
    active(auth)
    return {"datasets": exports.describe(db, auth.user), "can_export_all": auth.user.role in MANAGERS,
            "organizations": [{"id": str(auth.user.organization_id), "name": "Sua organização"}],
            "retention_hours": settings.export_retention_hours, "max_rows_per_dataset": settings.export_max_rows_per_dataset,
            "formats": {"csv": "CSV (um conjunto)", "xlsx": "Excel (.xlsx, uma aba por conjunto)", "zip": "ZIP (um arquivo por módulo)"}}


@router.post("/estimativa", dependencies=WRITE)
def estimate(body: ExportInput, db: DbSession, auth: CurrentAuth):
    active(auth)
    request = _request(db, auth, body)
    return {**exports.estimate(db, auth.user, request), "format": request["format"]}


@router.post("/jobs", dependencies=WRITE, status_code=202)
def create(body: ExportInput, db: DbSession, auth: CurrentAuth, settings: AppSettings):
    active(auth)
    exports.maintenance(db, settings)
    request = _request(db, auth, body)
    _serialize_user(db, auth.user.id)
    running = db.scalar(select(func.count()).select_from(DataExportJob).where(
        DataExportJob.actor_id == auth.user.id, DataExportJob.status.in_(("queued", "running")))) or 0
    if running >= settings.export_max_active_jobs_per_user:
        raise HTTPException(429, "Aguarde as exportações em andamento terminarem.")
    counts = exports.estimate(db, auth.user, request)
    over = {k: v for k, v in counts["counts"].items() if v > settings.export_max_rows_per_dataset}
    if over:
        raise HTTPException(422, "Conjunto acima do limite de linhas; aplique filtros ou período: " + ", ".join(over))
    job = DataExportJob(organization_id=auth.user.organization_id, actor_id=auth.user.id, status="queued", format=request["format"],
                        request=request, progress={"rows": 0, "total": counts["total"]},
                        audit={"estimate": counts, "requested_by": auth.user.name, "role": auth.user.role, "downloads": []})
    db.add(job); db.commit(); db.refresh(job)
    exports.submit(job.id, settings)
    return exports.serialize(job)


@router.get("/jobs")
def jobs(db: DbSession, auth: CurrentAuth, settings: AppSettings, scope: Literal["mine", "organization"] = "mine"):
    """Minhas exportações; gestores podem ver a auditoria da organização (sem baixar arquivos de outras pessoas)."""
    active(auth)
    exports.maintenance(db, settings)
    query = select(DataExportJob).where(DataExportJob.organization_id == auth.user.organization_id)
    if scope == "organization":
        if auth.user.role not in MANAGERS: raise HTTPException(403, "Auditoria da organização restrita a gestores.")
    else:
        query = query.where(DataExportJob.actor_id == auth.user.id)
    names = {u.id: u.name for u in db.scalars(select(User).where(User.organization_id == auth.user.organization_id))}
    rows = db.scalars(query.order_by(DataExportJob.created_at.desc()).limit(50))
    return {"items": [{**exports.serialize(j, names), "can_download": j.actor_id == auth.user.id and j.status == "completed"} for j in rows]}


def _own(db, auth, identifier):
    job = db.scalar(select(DataExportJob).where(DataExportJob.id == identifier, DataExportJob.organization_id == auth.user.organization_id,
                                                DataExportJob.actor_id == auth.user.id))
    if job is None: raise HTTPException(404, "Exportação não encontrada.")
    return job


@router.get("/jobs/{identifier}")
def job(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth):
    active(auth)
    return exports.serialize(_own(db, auth, identifier))


@router.get("/jobs/{identifier}/download")
def download(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth, settings: AppSettings):
    active(auth)
    job = _own(db, auth, identifier)
    if job.status == "completed" and job.expires_at is not None and _aware(job.expires_at) <= datetime.now(timezone.utc):
        # Venceu e a manutenção ainda não passou: apaga agora e marca como expirada.
        shutil.rmtree(exports.job_dir(settings, job), ignore_errors=True)
        job.status = "expired"
        job.audit = {**(job.audit or {}), "expired_at": datetime.now(timezone.utc).isoformat()}
        db.commit()
        raise HTTPException(410, "Exportação expirada. Gere novamente.")
    # A permissão é conferida de novo no download: quem deixou de ser gestor não baixa "exportar tudo" nem conjuntos de gestor.
    request = job.request or {}
    if auth.user.role not in MANAGERS and (request.get("all") or any(
            getattr(exports.DATASETS.get(d.get("key")), "manager_only", False) for d in request.get("datasets") or [])):
        raise HTTPException(403, "Seu perfil atual não permite baixar esta exportação.")
    if job.status != "completed": raise HTTPException(409, "O arquivo ainda não está disponível." if job.status in ("queued", "running") else "Exportação expirada ou com falha.")
    path = exports.job_dir(settings, job) / job.file_name
    if not path.is_file() or path.resolve().parent != exports.job_dir(settings, job).resolve():
        raise HTTPException(404, "Arquivo indisponível.")
    job.audit = {**(job.audit or {}), "downloads": [*((job.audit or {}).get("downloads") or []), datetime.now(timezone.utc).isoformat()][-50:]}
    db.commit()
    media = {"csv": "text/csv; charset=utf-8", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
             "zip": "application/zip"}[job.format]
    return FileResponse(path, media_type=media, filename=job.file_name,
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.delete("/jobs/{identifier}", dependencies=WRITE)
def remove(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth, settings: AppSettings):
    """Apaga o arquivo agora (o registro fica para auditoria como expirado)."""
    active(auth)
    job = _own(db, auth, identifier)
    if job.status in ("queued", "running"): raise HTTPException(409, "Aguarde a exportação terminar.")
    shutil.rmtree(exports.job_dir(settings, job), ignore_errors=True)
    if job.status == "completed":
        job.status = "expired"
    job.audit = {**(job.audit or {}), "deleted_at": datetime.now(timezone.utc).isoformat()}
    db.commit()
    return exports.serialize(job)
