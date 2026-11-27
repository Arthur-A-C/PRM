"""Central de Segurança: etapas do login com 2FA, Meu perfil → Segurança e Administração → Segurança.

* /login/verificacao e /login/configurar-2fa usam só o cookie de autenticação incompleta (prm_mfa). Eles não dão
  acesso a nada além de concluir o login.
* /api/v1/seguranca/*: a própria conta. Mudanças no 2FA exigem reautenticação recente.
* /api/v1/seguranca/admin/*: administração (gestor/desenvolvedor, conferido no backend). Toda alteração exige
  reautenticação forte. Nenhuma resposta contém senha, segredo TOTP, código, token ou QR Code de outra pessoa.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.dependencies import AppSettings, CurrentAuth, DbSession
from app.models import LoginSession, User
from app.routers.auth import open_session
from app.routers.pages import templates
from app.services import login_flow, login_throttle, mfa, mfa_crypto
from app.services import security_center as center
from app.services.auth import authenticate
from app.services.security import secrets_match

router = APIRouter(tags=["segurança"])
api = APIRouter(prefix="/api/v1/seguranca", tags=["segurança"])


def csrf_guard(auth: CurrentAuth, csrf: Annotated[str | None, Header(alias="X-CSRF-Token")] = None):
    if not csrf or not secrets_match(auth.login_session.csrf_hash, csrf):
        raise HTTPException(403, "Token CSRF inválido.")


Write = Depends(csrf_guard)


def _iso(value):
    return center._utc(value).isoformat() if value else None


# --- login: 2º fator e cadastro obrigatório --------------------------------------------------------------

def _login_page(request, name, context, status_code=200):
    return templates.TemplateResponse(request, name, {"title": "Verificação em duas etapas", **context},
                                      status_code=status_code)


def challenge_form_token(raw_challenge: str | None) -> str:
    """Token anti-CSRF dos formulários do login em duas etapas (ainda não há sessão nem token CSRF de sessão).

    Derivado do cookie do desafio, que é HttpOnly + SameSite=Strict: outro site não consegue lê-lo nem
    reproduzir o token. Nada é gravado para gerá-lo, então a página GET continua somente leitura."""
    if not raw_challenge:
        return ""
    return hmac.new(raw_challenge.encode(), b"prm-login-2fa-form", hashlib.sha256).hexdigest()


def _form_ok(request, settings, token: str) -> bool:
    expected = challenge_form_token(request.cookies.get(settings.mfa_cookie_name))
    return bool(expected) and hmac.compare_digest(expected, token or "")


def _forged(request):
    # Formulário sem o token do desafio (ex.: envio a partir de outro site): recusa sem consumir nem apagar nada.
    return templates.TemplateResponse(request, "login.html", {"title": "Entrar",
                                      "error": "Formulário expirado. Recarregue a página e tente novamente."},
                                      status_code=403)


def _back_to_login(request, settings, error: str, status_code: int):
    response = templates.TemplateResponse(request, "login.html", {"title": "Entrar", "error": error},
                                          status_code=status_code)
    response.delete_cookie(settings.mfa_cookie_name, path="/")
    return response


@router.get("/login/verificacao", response_class=HTMLResponse, include_in_schema=False)
def verification_page(request: Request, db: DbSession, settings: AppSettings):
    raw = request.cookies.get(settings.mfa_cookie_name)
    if center.find_challenge(db, raw, "totp") is None:
        return RedirectResponse("/login", status_code=303)
    return _login_page(request, "login_mfa.html", {"error": None, "form_token": challenge_form_token(raw)})


@router.post("/login/verificacao", response_class=HTMLResponse, include_in_schema=False)
def verification_submit(request: Request, db: DbSession, settings: AppSettings,
                        code: str = Form(..., max_length=32), form_token: str = Form(default="", max_length=128)):
    raw = request.cookies.get(settings.mfa_cookie_name)
    if not _form_ok(request, settings, form_token):
        return _forged(request)
    outcome = login_flow.verify(db, settings, request, raw, code)
    db.commit()
    if outcome.kind != "session":
        if center.find_challenge(db, raw, "totp") is None:
            return _back_to_login(request, settings, outcome.error, outcome.status)
        return _login_page(request, "login_mfa.html", {"error": outcome.error, "form_token": challenge_form_token(raw)},
                           outcome.status)
    response = RedirectResponse("/meu-perfil/seguranca?avisos=1" if outcome.notices else "/", status_code=303)
    open_session(response, outcome.created, settings)
    return response


@router.get("/login/configurar-2fa", response_class=HTMLResponse, include_in_schema=False)
def enrollment_page(request: Request, db: DbSession, settings: AppSettings):
    """Somente leitura: mostra a etapa; o QR Code só é gerado pelo POST /login/configurar-2fa/iniciar."""
    raw = request.cookies.get(settings.mfa_cookie_name)
    if login_flow.enrollment_user(db, raw) is None:
        return RedirectResponse("/login", status_code=303)
    response = _login_page(request, "login_enroll.html",
                           {"error": None, "setup": None, "form_token": challenge_form_token(raw)})
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/login/configurar-2fa/iniciar", response_class=HTMLResponse, include_in_schema=False)
def enrollment_start(request: Request, db: DbSession, settings: AppSettings,
                     form_token: str = Form(default="", max_length=128)):
    raw = request.cookies.get(settings.mfa_cookie_name)
    found = login_flow.enrollment_user(db, raw)
    if found is None:
        return RedirectResponse("/login", status_code=303)
    if not _form_ok(request, settings, form_token):
        return _forged(request)
    _, user = found
    token = challenge_form_token(raw)
    try:
        setup = mfa.start_enrollment(db, settings, user)
    except mfa.EnrollmentError as exc:
        db.rollback()
        return _login_page(request, "login_enroll.html", {"error": str(exc), "setup": None, "form_token": token}, 503)
    center.record(db, "mfa_enrollment_started", organization_id=user.organization_id, actor_id=user.id,
                  subject_id=user.id, request=request)
    db.commit()
    response = _login_page(request, "login_enroll.html", {"error": None, "setup": setup, "form_token": token})
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/login/configurar-2fa", response_class=HTMLResponse, include_in_schema=False)
def enrollment_submit(request: Request, db: DbSession, settings: AppSettings, code: str = Form(..., max_length=32),
                      form_token: str = Form(default="", max_length=128)):
    raw = request.cookies.get(settings.mfa_cookie_name)
    if not _form_ok(request, settings, form_token):
        return _forged(request)
    outcome, codes = login_flow.finish_enrollment(db, settings, request, raw, code)
    db.commit()
    if outcome.kind != "session":
        if outcome.status == 422:
            return _login_page(request, "login_enroll.html",
                               {"error": outcome.error, "setup": None, "form_token": challenge_form_token(raw)}, 422)
        return _back_to_login(request, settings, outcome.error, outcome.status)
    response = _login_page(request, "login_recovery_codes.html", {"codes": codes})
    response.headers["Cache-Control"] = "no-store"
    open_session(response, outcome.created, settings)
    return response


# --- própria conta ---------------------------------------------------------------------------------------

class Reauth(BaseModel):
    password: str = Field(min_length=1, max_length=1024)
    code: str = Field(default="", max_length=32)


class Code(BaseModel):
    code: str = Field(min_length=6, max_length=32)


@api.get("/minha-conta")
def my_account(auth: CurrentAuth, db: DbSession, settings: AppSettings):
    row = mfa.active(db, auth.user.id)
    pending_row = mfa.pending(db, auth.user.id)
    req = center.requirement(db, auth.user)
    sessions = center.active_sessions(db, user_id=auth.user.id)
    for s in sessions:
        s["current"] = s["id"] == str(auth.login_session.id)
    from app.models import SecurityEvent
    events = db.scalars(select(SecurityEvent).where(SecurityEvent.subject_id == auth.user.id)
                        .order_by(SecurityEvent.at.desc()).limit(30)).all()
    names = {str(auth.user.id): auth.user.name}
    result = {
        "user": {"name": auth.user.name, "email": auth.user.email, "role": auth.user.role},
        "mfa": {"active": row is not None, "since": _iso(row.activated_at) if row else None,
                "recovery_left": mfa.remaining_recovery_codes(db, auth.user.id) if row else 0,
                "pending": pending_row is not None,
                "can_enroll": (mfa.pilot_allowed(settings, auth.user) or req.required or req.grace_until is not None
                               or row is not None) and mfa_crypto.available(settings),
                "keys_configured": mfa_crypto.available(settings),
                "required": req.required, "grace_until": _iso(req.grace_until)},
        "reauth_valid": center.recent(auth, settings, mfa_needed=row is not None),
        "sessions": sessions,
        "notices": center.unseen_notices(db, auth.user.id),
        "events": [center.describe_event(e, names) for e in events],
    }
    return result


@api.post("/reautenticar", dependencies=[Write])
def reauthenticate(body: Reauth, request: Request, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    user = auth.user
    ip = login_throttle.client_ip(request)
    wait = max(login_throttle.retry_after(db, settings, user.email, ip),
               login_throttle.mfa_retry_after(db, settings, user.email))
    if wait:
        login_throttle.record(db, request, user.email, "blocked", user.id)
        db.commit()
        raise HTTPException(429, "Muitas tentativas sem sucesso. Tente novamente mais tarde.",
                            headers={"Retry-After": str(wait)})
    if authenticate(db, user.email, body.password) is None:
        login_throttle.record(db, request, user.email, "failure", user.id)
        center.record(db, "reauth_failure", organization_id=user.organization_id, actor_id=user.id,
                      subject_id=user.id, request=request, stage="password")
        db.commit()
        raise HTTPException(401, "Senha incorreta.")
    used_mfa = False
    if mfa.is_enabled(db, user.id):
        method = center.verify_second_factor(db, settings, user.id, body.code)
        if method is None:
            stage = "recovery" if mfa.looks_like_recovery(body.code) else "totp"
            login_throttle.record(db, request, user.email, "failure", user.id, stage=stage)
            center.record(db, "reauth_failure", organization_id=user.organization_id, actor_id=user.id,
                          subject_id=user.id, request=request, stage=stage)
            db.commit()
            raise HTTPException(401, "Código do autenticador inválido ou já utilizado.")
        if method == "recovery":
            center.record(db, "mfa_recovery_used", organization_id=user.organization_id, actor_id=user.id,
                          subject_id=user.id, request=request, notify=True,
                          remaining=mfa.remaining_recovery_codes(db, user.id))
        used_mfa = True
    auth.login_session.reauth_at = center.now_utc()
    auth.login_session.reauth_mfa = used_mfa
    if used_mfa:
        auth.login_session.mfa_verified = True
    center.record(db, "reauth_success", organization_id=user.organization_id, actor_id=user.id, subject_id=user.id,
                  request=request, method="totp" if used_mfa else "password")
    db.commit()
    return {"ok": True, "mfa": used_mfa, "valid_minutes": settings.reauth_minutes}


@api.post("/2fa/iniciar", dependencies=[Write])
def start(request: Request, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    req = center.requirement(db, auth.user)
    enabled = mfa.is_enabled(db, auth.user.id)
    if not (mfa.pilot_allowed(settings, auth.user) or req.required or req.grace_until or enabled):
        raise HTTPException(403, "A autenticação em duas etapas ainda não está liberada para a sua conta.")
    center.require_reauth(db, auth, settings, "Confirme sua senha para configurar o autenticador.")
    try:
        setup = mfa.start_enrollment(db, settings, auth.user)
    except mfa.EnrollmentError as exc:
        raise HTTPException(503, str(exc)) from None
    center.record(db, "mfa_enrollment_started", organization_id=auth.user.organization_id, actor_id=auth.user.id,
                  subject_id=auth.user.id, request=request, replacing=enabled)
    db.commit()
    return setup


@api.post("/2fa/confirmar", dependencies=[Write])
def confirm(body: Code, request: Request, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    replacing = mfa.is_enabled(db, auth.user.id)
    try:
        codes = mfa.confirm_enrollment(db, settings, auth.user, body.code)
    except mfa.EnrollmentError as exc:
        db.commit()  # guarda a contagem de tentativas do cadastro pendente
        raise HTTPException(422, str(exc)) from None
    # Alteração no 2FA: encerra as demais sessões e autorizações de loja; esta sessão passa a ser verificada.
    closed = center.revoke_sessions(db, auth.user.id, "2FA alterado", except_session=auth.login_session.id)
    center.revoke_store_authorizations(db, auth.user.id, "2FA alterado")
    auth.login_session.mfa_verified = True
    auth.login_session.reauth_at, auth.login_session.reauth_mfa = center.now_utc(), True
    center.record(db, "mfa_replaced" if replacing else "mfa_enabled", organization_id=auth.user.organization_id,
                  actor_id=auth.user.id, subject_id=auth.user.id, request=request, notify=True, sessions=closed)
    db.commit()
    return {"recovery_codes": codes, "sessions_closed": closed}


@api.post("/2fa/cancelar", dependencies=[Write])
def cancel(auth: CurrentAuth, db: DbSession):
    from app.models import UserMFA
    from sqlalchemy import delete
    db.execute(delete(UserMFA).where(UserMFA.user_id == auth.user.id, UserMFA.status == "pending"))
    db.commit()
    return {"ok": True}


@api.post("/2fa/codigos", dependencies=[Write])
def regenerate(request: Request, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    if not mfa.is_enabled(db, auth.user.id):
        raise HTTPException(409, "Ative o 2FA antes de gerar códigos de recuperação.")
    center.require_reauth(db, auth, settings, "Confirme senha e código para gerar novos códigos.")
    codes = mfa.regenerate_recovery_codes(db, settings, auth.user.id)
    center.record(db, "mfa_recovery_regenerated", organization_id=auth.user.organization_id, actor_id=auth.user.id,
                  subject_id=auth.user.id, request=request, notify=True)
    db.commit()
    return {"recovery_codes": codes}


@api.post("/2fa/desativar", dependencies=[Write])
def disable(request: Request, auth: CurrentAuth, db: DbSession, settings: AppSettings):
    if not mfa.is_enabled(db, auth.user.id):
        raise HTTPException(409, "O 2FA não está ativo.")
    if center.requirement(db, auth.user).required:
        raise HTTPException(403, "Seu cargo exige 2FA. Para trocar de celular, use “Trocar de celular”.")
    center.require_reauth(db, auth, settings, "Confirme senha e código para desativar o 2FA.")
    mfa.remove(db, auth.user.id)
    closed = center.revoke_sessions(db, auth.user.id, "2FA desativado", except_session=auth.login_session.id)
    center.revoke_store_authorizations(db, auth.user.id, "2FA desativado")
    auth.login_session.mfa_verified, auth.login_session.reauth_mfa = False, False
    center.record(db, "mfa_disabled", organization_id=auth.user.organization_id, actor_id=auth.user.id,
                  subject_id=auth.user.id, request=request, notify=True, sessions=closed)
    db.commit()
    return {"ok": True, "sessions_closed": closed}


def _own_session(db, auth, session_id) -> LoginSession:
    try:
        target = db.get(LoginSession, uuid.UUID(session_id))
    except ValueError:
        target = None
    if target is None or target.user_id != auth.user.id:
        raise HTTPException(404, "Sessão não encontrada.")
    return target


@api.post("/sessoes/{session_id}/encerrar", dependencies=[Write])
def end_my_session(session_id: str, request: Request, auth: CurrentAuth, db: DbSession):
    target = _own_session(db, auth, session_id)
    if target.revoked_at is None:
        target.revoked_at, target.revoked_reason = center.now_utc(), "encerrada pelo usuário"
        center.record(db, "session_revoked", organization_id=auth.user.organization_id, actor_id=auth.user.id,
                      subject_id=auth.user.id, request=request, session=str(target.id)[:8])
    db.commit()
    return {"ok": True}


@api.post("/sessoes/encerrar-outras", dependencies=[Write])
def end_other_sessions(request: Request, auth: CurrentAuth, db: DbSession):
    closed = center.revoke_sessions(db, auth.user.id, "encerrada pelo usuário", except_session=auth.login_session.id)
    center.record(db, "sessions_revoked", organization_id=auth.user.organization_id, actor_id=auth.user.id,
                  subject_id=auth.user.id, request=request, sessions=closed)
    db.commit()
    return {"sessions_closed": closed}


@api.post("/avisos/lidos", dependencies=[Write])
def notices_seen(auth: CurrentAuth, db: DbSession):
    center.mark_notices_seen(db, auth.user.id)
    db.commit()
    return {"ok": True}


# --- administração ---------------------------------------------------------------------------------------

class Policy(BaseModel):
    role: Literal["desenvolvedor", "gestor", "vendedor"]
    require_mfa: bool
    enforce_from: datetime | None = None


class AdminReset(BaseModel):
    reason: str = Field(min_length=10, max_length=200)
    verification: Literal["presencial", "videochamada", "telefone_cadastrado", "gestor_direto"]
    ticket: str = Field(default="", max_length=80)


def _admin(auth: CurrentAuth):
    center.require_admin(auth)
    return auth


Admin = Annotated[object, Depends(_admin)]


def _target(db, auth, user_id) -> User:
    try:
        target = db.get(User, uuid.UUID(user_id))
    except ValueError:
        target = None
    if target is None or target.organization_id != auth.user.organization_id:
        raise HTTPException(404, "Usuário não encontrado.")
    if target.role == "desenvolvedor" and auth.user.role != "desenvolvedor":
        raise HTTPException(403, "Somente um desenvolvedor pode alterar a segurança de contas de desenvolvedor.")
    return target


@api.get("/admin/visao")
def admin_overview(auth: CurrentAuth, db: DbSession, settings: AppSettings, _: Admin):
    data = center.overview(db, auth.user)
    data["settings"] = {"mfa_enabled": settings.mfa_enabled, "pilot": bool(settings.mfa_pilot_emails.strip()),
                        "keys_configured": mfa_crypto.available(settings), "store_strong_auth": settings.store_strong_auth,
                        "session_idle_minutes": settings.session_idle_minutes,
                        "session_ttl_hours": settings.session_ttl_hours, "reauth_minutes": settings.reauth_minutes}
    data["me"] = str(auth.user.id)
    data["reauth_valid"] = center.recent(auth, settings, mfa_needed=mfa.is_enabled(db, auth.user.id))
    return data


@api.put("/admin/politica", dependencies=[Write])
def admin_policy(body: Policy, request: Request, auth: CurrentAuth, db: DbSession, settings: AppSettings, _: Admin):
    if body.role == "desenvolvedor" and auth.user.role != "desenvolvedor":
        raise HTTPException(403, "Somente um desenvolvedor altera a política de desenvolvedores.")
    center.strong_for_role(db, auth, settings)
    starts_now = body.require_mfa and (body.enforce_from is None or center._utc(body.enforce_from) <= center.now_utc())
    if starts_now and body.role == auth.user.role and not mfa.is_enabled(db, auth.user.id):
        raise HTTPException(409, "Ative o seu próprio 2FA antes de torná-lo obrigatório para o seu cargo.")
    if starts_now and not mfa_crypto.available(settings):
        raise HTTPException(409, "A chave de cifra do 2FA não está configurada; a obrigatoriedade bloquearia o acesso.")
    center.set_policy(db, auth.user, body.role, body.require_mfa, body.enforce_from, request)
    db.commit()
    return {"ok": True}


@api.post("/admin/sessoes/{session_id}/encerrar", dependencies=[Write])
def admin_end_session(session_id: str, request: Request, auth: CurrentAuth, db: DbSession, settings: AppSettings,
                      _: Admin):
    try:
        target = db.get(LoginSession, uuid.UUID(session_id))
    except ValueError:
        target = None
    owner = db.get(User, target.user_id) if target else None
    if owner is None or owner.organization_id != auth.user.organization_id:
        raise HTTPException(404, "Sessão não encontrada.")
    _target(db, auth, str(owner.id))
    center.strong_for_role(db, auth, settings)
    if target.revoked_at is None:
        target.revoked_at, target.revoked_reason = center.now_utc(), "encerrada pela administração"
        center.record(db, "session_revoked", organization_id=auth.user.organization_id, actor_id=auth.user.id,
                      subject_id=owner.id, request=request, notify=owner.id != auth.user.id,
                      session=str(target.id)[:8], reason="administração")
    db.commit()
    return {"ok": True}


@api.post("/admin/usuarios/{user_id}/encerrar-sessoes", dependencies=[Write])
def admin_end_user_sessions(user_id: str, request: Request, auth: CurrentAuth, db: DbSession, settings: AppSettings,
                            _: Admin):
    target = _target(db, auth, user_id)
    center.strong_for_role(db, auth, settings)
    closed = center.revoke_sessions(db, target.id, "encerrada pela administração",
                                    except_session=auth.login_session.id if target.id == auth.user.id else None)
    center.record(db, "sessions_revoked", organization_id=auth.user.organization_id, actor_id=auth.user.id,
                  subject_id=target.id, request=request, notify=target.id != auth.user.id, sessions=closed,
                  reason="administração")
    db.commit()
    return {"sessions_closed": closed}


@api.post("/admin/usuarios/{user_id}/redefinir-2fa", dependencies=[Write])
def admin_reset(user_id: str, body: AdminReset, request: Request, auth: CurrentAuth, db: DbSession,
                settings: AppSettings, _: Admin):
    """Recuperação administrativa: remove o autenticador (nunca o mostra) e obriga novo cadastro.

    Não existe atalho que ignore o 2FA: a pessoa entra com a própria senha e, se o cargo exige 2FA, é levada
    direto ao cadastro de um novo autenticador antes de qualquer acesso.
    """
    target = _target(db, auth, user_id)
    if target.id == auth.user.id:
        raise HTTPException(403, "Use os seus códigos de recuperação ou peça a outro administrador.")
    center.strong_for_role(db, auth, settings)
    if not mfa.is_enabled(db, target.id) and mfa.pending(db, target.id) is None:
        raise HTTPException(409, "Esta conta não possui 2FA ativo.")
    mfa.remove(db, target.id)
    closed = center.revoke_sessions(db, target.id, "2FA redefinido pela administração")
    center.revoke_store_authorizations(db, target.id, "2FA redefinido pela administração")
    center.record(db, "mfa_reset_by_admin", organization_id=auth.user.organization_id, actor_id=auth.user.id,
                  subject_id=target.id, request=request, notify=True, reason=body.reason,
                  verification=body.verification, ticket=body.ticket, sessions=closed, target_role=target.role)
    db.commit()
    return {"ok": True, "sessions_closed": closed,
            "next_login": "cadastro obrigatório" if center.requirement(db, target).required else "sem 2FA até novo cadastro"}

