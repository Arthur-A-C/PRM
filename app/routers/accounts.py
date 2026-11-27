"""Administrative account creation links, never public privilege selection."""
import logging
import re
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Request
from sqlalchemy.exc import IntegrityError

from app.dependencies import AppSettings, CurrentAuth, DbSession
from app.models import User
from app.routers.pages import render_shell
from app.services.access import require_management
from app.services import login_throttle, mfa
from app.services import security_center as center
from app.services.auth import authenticate
from app.services.security import hash_password, normalize_email, secrets_match, validate_new_password

router = APIRouter(tags=["contas"])
Role = Literal["desenvolvedor", "gestor", "vendedor"]


def confirm_identity(request, auth, db, settings, password: str, code: str) -> None:
    """Gerenciar contas é ação administrativa: exige senha (e 2FA, se ativo) recentes de quem cria.

    Aceita reautenticação recente da sessão ou a senha/código informados no próprio formulário. Respeita a
    política do cargo (2FA obrigatório) e os mesmos limites de tentativas do login."""
    enrolled = mfa.is_enabled(db, auth.user.id)
    if center.requirement(db, auth.user).required and not enrolled:
        raise HTTPException(403, "Seu cargo exige 2FA. Ative-o em Meu perfil → Segurança.")
    if center.recent(auth, settings, mfa_needed=enrolled):
        return
    email = auth.user.email
    if max(login_throttle.retry_after(db, settings, email, login_throttle.client_ip(request)),
           login_throttle.mfa_retry_after(db, settings, email)):
        raise HTTPException(429, "Muitas tentativas sem sucesso. Tente mais tarde.")
    if not password or authenticate(db, email, password) is None:
        login_throttle.record(db, request, email, "failure", auth.user.id)
        db.commit()
        raise HTTPException(401, "Confirme sua senha para criar a conta.")
    if enrolled and center.verify_second_factor(db, settings, auth.user.id, code) is None:
        login_throttle.record(db, request, email, "failure", auth.user.id, stage="totp")
        db.commit()
        raise HTTPException(401, "Informe um código válido do seu autenticador.")
    auth.login_session.reauth_at, auth.login_session.reauth_mfa = center.now_utc(), enrolled


@router.get("/contas/criar/{role}", include_in_schema=False)
def account_page(role: Role, request: Request, settings: AppSettings):
    return render_shell(request, settings, "Criar conta", {"account_role": role})


@router.post("/contas/criar/{role}", include_in_schema=False)
def account_create(role: Role, request: Request, settings: AppSettings,
                   auth: CurrentAuth, db: DbSession,
                   name: str = Form(min_length=1, max_length=200),
                   email: str = Form(min_length=3, max_length=320),
                   password: str = Form(default=""),
                   csrf_token: str = Form(default=""),
                   admin_password: str = Form(default="", max_length=1024),
                   admin_code: str = Form(default="", max_length=32)):
    require_management(auth.user)
    if role == "desenvolvedor" and auth.user.role != "desenvolvedor":
        raise HTTPException(403, "Somente um desenvolvedor pode criar contas de desenvolvedor.")
    if not csrf_token or not secrets_match(auth.login_session.csrf_hash, csrf_token):
        raise HTTPException(403, "Token CSRF inválido.")
    confirm_identity(request, auth, db, settings, admin_password, admin_code)
    name, email = name.strip(), normalize_email(email)
    try:
        validate_new_password(password, settings.password_min_length)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if not name or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(422, "Informe nome e e-mail válidos.")
    user = User(name=name, email=email, password_hash=hash_password(password),
                organization_id=auth.user.organization_id, role=role, active=True)
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Não foi possível cadastrar: e-mail já utilizado ou vínculo inválido.") from None
    # Never log or return the submitted password/hash. No automatic login as the new user.
    logging.getLogger("prm.audit").info("account_created user=%s role=%s by=%s", user.id, role, auth.user.id)
    center.record(db, "account_created", organization_id=auth.user.organization_id, actor_id=auth.user.id,
                  subject_id=user.id, request=request, role=role)
    db.commit()
    from fastapi.responses import RedirectResponse
    return RedirectResponse(f"/contas/criar/{role}?criada=1", status_code=303)
