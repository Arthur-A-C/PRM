"""Central de notificações (sino do cabeçalho). Só lê e marca leitura; não cria avisos.

Destinatário e organização vêm sempre da sessão; o cliente nunca escolhe para quem ler ou marcar.
"""
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse

from app.dependencies import CurrentAuth, DbSession
from app.routers.meetings import mutation
from app.services import notifications as service

router = APIRouter(prefix="/api/v1/planner/notifications", tags=["notificações"])
Write = Depends(mutation)
NO_STORE = {"Cache-Control": "no-store"}


@router.get("")
def listing(auth: CurrentAuth, db: DbSession, limit: Annotated[int, Query(ge=1, le=service.MAX_ITEMS)] = 20,
            stamp: Annotated[str, Query(max_length=32)] = ""):
    """Polling: com `stamp` igual ao atual, responde só a assinatura (nenhuma lista é montada)."""
    current = service.stamp(db, auth.user)
    if stamp and stamp == current:
        return JSONResponse({"stamp": current, "unchanged": True}, headers=NO_STORE)
    return JSONResponse({**service.inbox(db, auth.user, limit), "stamp": current}, headers=NO_STORE)


@router.post("/read-all", dependencies=[Write])
def read_all(auth: CurrentAuth, db: DbSession):
    count = service.mark_all_read(db, auth.user)
    db.commit()
    return {"read": count, "stamp": service.stamp(db, auth.user)}


@router.post("/{key}/read", dependencies=[Write])
def read(key: Annotated[str, Path(max_length=80)], auth: CurrentAuth, db: DbSession):
    count = service.mark_read(db, auth.user, key)
    db.commit()
    return {"read": count, "stamp": service.stamp(db, auth.user)}
