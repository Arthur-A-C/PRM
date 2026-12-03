"""Limite do corpo de requisições ANÔNIMAS (camada ASGI, antes de qualquer leitura ou parse).

O FastAPI lê e interpreta o corpo inteiro (JSON, formulário) antes de rodar as dependências de autenticação. Sem este
limite, qualquer pessoa na internet poderia mandar ~1 GB de JSON para /api/v1/auth/login (o gateway aceita envios
grandes por causa dos uploads) e esgotar a memória da API.

Regra: requisição sem sessão válida só pode enviar até PRM_ANONYMOUS_BODY_LIMIT_KIB (padrão 1 MiB) — login, 2FA e troca
de senha usam poucos bytes. Com sessão válida, valem os limites do gateway e de cada rota (uploads de catálogo etc.).
A sessão só é consultada no banco quando o corpo passa do limite anônimo; a consulta não altera nada.
"""

from __future__ import annotations

from http.cookies import SimpleCookie

import anyio
from sqlalchemy import select

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _session_valid(raw_token: str, app=None) -> bool:
    """Consulta somente leitura. Usa a mesma fonte de sessão do FastAPI (inclusive dependency_overrides)."""
    import inspect

    from app.db import get_db_session
    from app.models import LoginSession, User
    from app.services.auth import now_utc
    from app.services.security import hash_secret

    provider = getattr(app, "dependency_overrides", {}).get(get_db_session, get_db_session)
    produced = None
    try:
        produced = provider()
        db = next(produced) if inspect.isgenerator(produced) else produced
        return db.execute(
            select(LoginSession.id).join(User, LoginSession.user_id == User.id).where(
                LoginSession.token_hash == hash_secret(raw_token), LoginSession.revoked_at.is_(None),
                LoginSession.expires_at > now_utc(), User.active.is_(True)).limit(1)
        ).first() is not None
    except Exception:   # banco fora do ar: trata como anônimo (só bloqueia corpos grandes)
        return False
    finally:
        if inspect.isgenerator(produced):
            produced.close()


def _cookie(scope, name: str) -> str | None:
    for key, value in scope.get("headers", ()):
        if key == b"cookie":
            try:
                jar = SimpleCookie(value.decode("latin-1"))
            except Exception:
                continue
            if name in jar and jar[name].value:
                return jar[name].value
    return None


def _content_length(scope) -> int | None:
    for key, value in scope.get("headers", ()):
        if key == b"content-length":
            try:
                return int(value)
            except ValueError:
                return -1
    return None


async def _reject(send, status: int = 413) -> None:
    body = '{"detail":"Envio grande demais para uma requisição sem login."}'.encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                            (b"connection", b"close")]})
    await send({"type": "http.response.body", "body": body})


class AnonymousBodyLimitMiddleware:
    def __init__(self, app, limit_bytes: int | None = None, cookie_name: str | None = None) -> None:
        self.app = app
        if limit_bytes is None or cookie_name is None:
            from app.config import get_settings
            settings = get_settings()
            limit_bytes = limit_bytes if limit_bytes is not None else settings.anonymous_body_limit_kib * 1024
            cookie_name = cookie_name or settings.session_cookie_name
        self.limit, self.cookie_name = limit_bytes, cookie_name

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["method"] not in UNSAFE_METHODS:
            await self.app(scope, receive, send)
            return
        length = _content_length(scope)
        if length is not None and 0 <= length <= self.limit:
            await self.app(scope, receive, send)
            return
        token = _cookie(scope, self.cookie_name)
        if token and await anyio.to_thread.run_sync(_session_valid, token, scope.get("app")):
            await self.app(scope, receive, send)
            return
        if length is not None:      # declarado acima do limite (ou inválido): recusa sem ler o corpo
            await _reject(send)
            return
        # Corpo sem Content-Length (chunked): conta os bytes e corta a leitura ao passar do limite.
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.limit:
                    return {"type": "http.disconnect"}
            return message

        await self.app(scope, limited_receive, send)
