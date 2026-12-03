"""Cabeçalhos de segurança em todas as respostas (camada ASGI, vale também para /static e erros).

A CSP só permite código servido pelo próprio PRM. O único script inline (aplica o tema claro/escuro antes da
pintura, em base.html e static/direct-comparison.html) é liberado pelo hash SHA-256 do seu conteúdo: se esse
trecho mudar, recalcule o hash (tests/test_http_security.py falha e mostra o valor novo). Atributos style="..."
continuam permitidos (usados nos templates); estilos não executam código.
HSTS é enviado só quando a requisição chegou por HTTPS (X-Forwarded-Proto do proxy confiável).
"""

from __future__ import annotations

THEME_SCRIPT_SHA256 = "0w4QmAwIJeEndV1ft+4C3Da9aCYt55MvzE2aiDU0ZsQ="

CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    f"script-src 'self' 'sha256-{THEME_SCRIPT_SHA256}'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "media-src 'self' blob:",
    "font-src 'self' data:",
    "connect-src 'self'",
    "object-src 'none'",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
))

SECURITY_HEADERS = (
    (b"content-security-policy", CONTENT_SECURITY_POLICY.encode()),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"permissions-policy", b"camera=(), geolocation=(), payment=(), usb=(), microphone=(self)"),
)
HSTS = (b"strict-transport-security", b"max-age=31536000")
# Páginas e APIs carregam token CSRF e dados comerciais: nunca em cache de navegador/proxy (exceto /static).
NO_STORE = (b"cache-control", b"no-store")


class SecurityHeadersMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        https = scope.get("scheme") == "https"
        static = scope.get("path", "").startswith("/static/")

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", ()))
                present = {name.lower() for name, _ in headers}
                extra = SECURITY_HEADERS + ((HSTS,) if https else ()) + (() if static else (NO_STORE,))
                headers.extend(item for item in extra if item[0] not in present)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def allowed_host_list(raw: str) -> list[str]:
    hosts = [h.strip().lower() for h in raw.split(",") if h.strip()]
    return hosts + ["127.0.0.1", "localhost"] if hosts else []


UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class SameOriginMiddleware:
    """Recusa (403) escrita vinda de outro site: Origin (ou, na falta dele, Referer) precisa ser um dos hosts aceitos.

    Complementa o token CSRF (que já protege as rotas autenticadas) e cobre os formulários sem sessão
    (/login e /conta/senha). Requisições sem Origin e sem Referer (curl, scripts, healthcheck) seguem para as
    demais verificações. Com PRM_ALLOWED_HOSTS vazio, aceita só a origem igual ao Host da própria requisição
    (o navegador envia o Host do PRM e o Origin do site atacante, que então não coincidem).
    """

    def __init__(self, app, allowed_hosts=()) -> None:
        self.app = app
        self.allowed = {h.lower() for h in allowed_hosts}

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["method"] in UNSAFE_METHODS:
            headers = dict(scope.get("headers", ()))
            source = headers.get(b"origin") or headers.get(b"referer")
            allowed = self.allowed or {_source_host(b"//" + headers.get(b"host", b""))}
            if source is not None and _source_host(source) not in allowed - {""}:
                from starlette.responses import PlainTextResponse
                await PlainTextResponse("Origem da requisição não permitida.", status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _source_host(raw: bytes) -> str:
    from urllib.parse import urlsplit
    try:
        value = raw.decode("latin-1").strip()
        return "" if value == "null" else (urlsplit(value).hostname or "").lower()
    except ValueError:
        return ""
