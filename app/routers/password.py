"""Troca de senha pelo próprio usuário (tela pública, sempre exige a senha atual).

Também é o caminho obrigatório para contas antigas cuja senha não atende à política atual: o login correto com
senha curta não cria sessão e manda para cá (PRM_ENFORCE_PASSWORD_POLICY_ON_LOGIN). Toda troca revoga todas as
sessões abertas da conta. Tentativas passam pelo mesmo limite e registro do login (login_throttle).
"""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import update

from app.dependencies import AppSettings, DbSession
from app.models import LoginSession
from app.routers.pages import templates
from app.services import login_throttle, mfa
from app.services import security_center as center
from app.services.auth import authenticate
from app.services.security import hash_password, validate_new_password

router = APIRouter(tags=["contas"])
audit = logging.getLogger("prm.audit")
TITLE = "Trocar senha"


def needs_new_password(settings, password: str) -> bool:
    return settings.enforce_password_policy_on_login and len(password) < settings.password_min_length


def _page(request, settings, error=None, notice=None, status_code=200, headers=None, email=""):
    # Após um erro, só o e-mail volta preenchido (senhas e código nunca são devolvidos na página).
    return templates.TemplateResponse(request, "password.html", {
        "title": TITLE, "error": error, "notice": notice, "min_length": settings.password_min_length,
        "email": email[:320],
    }, status_code=status_code, headers=headers)


@router.get("/conta/senha", response_class=HTMLResponse, include_in_schema=False)
def password_page(request: Request, settings: AppSettings, motivo: str = ""):
    notice = ("Sua senha não atende à política atual de segurança. Defina uma nova senha para continuar."
              if motivo == "politica" else None)
    return _page(request, settings, notice=notice)


@router.post("/conta/senha", response_class=HTMLResponse, include_in_schema=False)
def password_submit(
    request: Request,
    db: DbSession,
    settings: AppSettings,
    # Campos com padrão vazio: um campo ausente vira mensagem na própria página (e não um JSON 422 do FastAPI);
    # as mesmas regras abaixo continuam recusando valores vazios.
    email: str = Form(default="", max_length=320),
    current_password: str = Form(default="", max_length=1024),
    new_password: str = Form(default="", max_length=1024),
    confirm_password: str = Form(default="", max_length=1024),
    code: str = Form(default="", max_length=32),
):
    if not email.strip() or not current_password:
        return _page(request, settings, error="Informe o e-mail e a senha atual.", status_code=422, email=email)
    wait = login_throttle.retry_after(db, settings, email, login_throttle.client_ip(request))
    if wait:
        login_throttle.record(db, request, email, "blocked")
        db.commit()
        return _page(request, settings, error=f"Muitas tentativas sem sucesso. Tente novamente em {max(1, wait // 60)} min.",
                     status_code=429, headers={"Retry-After": str(wait)}, email=email)
    user = authenticate(db, email, current_password)
    if user is None:
        login_throttle.record(db, request, email, "failure")
        db.commit()
        return _page(request, settings, error="E-mail ou senha atual inválidos.", status_code=401, email=email)
    if mfa.is_enabled(db, user.id):
        # Com 2FA ativo, só a senha não basta para trocá-la (nem para derrubar as sessões do dono da conta).
        if login_throttle.mfa_retry_after(db, settings, user.email):
            db.commit()
            return _page(request, settings, error="Muitas tentativas sem sucesso. Tente mais tarde.", status_code=429,
                         email=email)
        method = center.verify_second_factor(db, settings, user.id, code)
        if method is None:
            login_throttle.record(db, request, email, "failure", user.id,
                                  stage="recovery" if mfa.looks_like_recovery(code) else "totp")
            db.commit()
            return _page(request, settings, error="Informe um código válido do autenticador.", status_code=401,
                         email=email)
        if method == "recovery":
            center.record(db, "mfa_recovery_used", organization_id=user.organization_id, actor_id=user.id,
                          subject_id=user.id, request=request, notify=True,
                          remaining=mfa.remaining_recovery_codes(db, user.id))
    error = None
    if new_password != confirm_password:
        error = "A confirmação não confere com a nova senha."
    elif new_password == current_password:
        error = "A nova senha precisa ser diferente da atual."
    else:
        try:
            validate_new_password(new_password, settings.password_min_length)
        except ValueError as exc:
            error = str(exc)
    if error:
        return _page(request, settings, error=error, status_code=422, email=email)
    now = datetime.now(timezone.utc)
    user.password_hash = hash_password(new_password)
    db.execute(update(LoginSession).where(LoginSession.user_id == user.id, LoginSession.revoked_at.is_(None))
               .values(revoked_at=now, revoked_reason="troca de senha"))
    center.revoke_sessions(db, user.id, "troca de senha")  # também encerra desafios 2FA pendentes
    center.revoke_store_authorizations(db, user.id, "troca de senha")
    center.record(db, "sessions_revoked", organization_id=user.organization_id, actor_id=user.id, subject_id=user.id,
                  request=request, notify=True, reason="troca de senha")
    login_throttle.record(db, request, email, "success", user.id)
    db.commit()
    audit.info("password_changed user=%s ip=%s sessions_revoked=all", user.id, login_throttle.client_ip(request))
    return RedirectResponse("/login?senha=alterada", status_code=303)
