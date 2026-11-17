"""Importação de fornecedores por CSV (incluído ANTES do router de fornecedores: /importacao não é um id)."""
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from app.dependencies import CurrentAuth, DbSession
from app.services import supplier_import as importer
from app.services import suppliers as service
from app.services.access import MANAGERS
from app.services.security import secrets_match


def guard(auth: CurrentAuth, csrf: Annotated[str | None, Header(alias="X-CSRF-Token")] = None):
    service.active(auth.user)
    if not csrf or not secrets_match(auth.login_session.csrf_hash, csrf):
        raise HTTPException(403, "CSRF inválido.")


router = APIRouter(prefix="/api/v1/fornecedores/importacao", tags=["Fornecedores · importação"])
WRITE = [Depends(guard)]


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["create", "skip", "update"]
    target_id: uuid.UUID | None = None
    fields: list[str] = Field(default_factory=list, max_length=40)
    confirm_distinct: bool = False


class MappingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mapping: dict[str, str] = Field(default_factory=dict, max_length=len(importer.FIELDS))
    use_sheet_stage: bool = False
    ignored_headers: list[str] = Field(default_factory=list, max_length=10)   # colunas ambíguas que o usuário escolheu não importar


class ConfirmInput(MappingInput):
    decisions: dict[str, Decision] = Field(default_factory=dict, max_length=importer.MAX_ROWS + 1)


@router.get("/modelo.csv")
def template(auth: CurrentAuth):
    service.active(auth.user)
    return Response(importer.template_csv(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=modelo-importacao-fornecedores.csv", "Cache-Control": "no-store"})


@router.post("/analisar", dependencies=WRITE)
def analyze(db: DbSession, auth: CurrentAuth, file: Annotated[UploadFile, File()],
            delimiter: Annotated[str, Form(max_length=1)] = "", sheet: Annotated[str, Form(max_length=120)] = ""):
    name = file.filename or ""
    if not name.lower().endswith((".csv", ".txt", ".xlsx")):
        raise HTTPException(422, "Envie um arquivo .csv ou .xlsx.")
    limit = importer.MAX_XLSX_BYTES if name.lower().endswith(".xlsx") else importer.MAX_BYTES
    raw = file.file.read(limit + 1)
    file.file.close()
    if delimiter and delimiter not in ";,\t|":
        raise HTTPException(422, "Separador inválido.")
    return importer.analyze(db, auth.user, name, raw, delimiter or None, sheet or None)


@router.post("/{identifier}/validar", dependencies=WRITE)
def validate(identifier: uuid.UUID, body: MappingInput, db: DbSession, auth: CurrentAuth):
    run = importer.run_scope(db, auth.user, identifier, lock=True)
    if run.status != "previewed":
        raise HTTPException(409, "Esta importação já foi concluída." if run.status == "completed" else "Prévia expirada; envie o arquivo novamente.")
    result = importer.validate(db, auth.user, run, {k: v for k, v in body.mapping.items() if v}, body.use_sheet_stage, body.ignored_headers)
    db.commit()
    return result


@router.post("/{identifier}/confirmar", dependencies=WRITE)
def confirm(identifier: uuid.UUID, body: ConfirmInput, db: DbSession, auth: CurrentAuth):
    run = importer.run_scope(db, auth.user, identifier, lock=True)
    try:
        decisions = {int(k): v.model_dump(mode="json") for k, v in body.decisions.items()}
    except ValueError as exc:
        raise HTTPException(422, "Decisões precisam do número da linha.") from exc
    return importer.confirm(db, auth.user, run, {k: v for k, v in body.mapping.items() if v}, decisions, body.use_sheet_stage, body.ignored_headers)


@router.get("/{identifier}")
def report(identifier: uuid.UUID, db: DbSession, auth: CurrentAuth):
    run = importer.run_scope(db, auth.user, identifier)
    return {"run_id": str(run.id), "status": run.status, "file_name": run.file_name, "rows_total": run.rows_total,
            "created_at": run.created_at.isoformat(), "completed_at": run.completed_at.isoformat() if run.completed_at else None,
            "report": run.report, "can_override_stage": auth.user.role in MANAGERS}
