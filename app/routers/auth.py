from datetime import datetime, timezone

from fastapi import APIRouter, Header, HTTPException, Request, Response, status

from app.dependencies import AppSettings, CurrentAuth, DbSession
from app.schemas.auth import LoginRequest, UserResponse
from pydantic import BaseModel, Field

from app.services.auth import authenticate
from app.services import login_flow, login_throttle
from app.services.security import secrets_match


router = APIRouter(prefix="/api/v1/auth", tags=["autenticação"])


def set_auth_cookies(response: Response, token: str, csrf: str, settings: AppSettings) -> None:
    # Cookie persistente (Max-Age): sobrevive ao fechar o navegador até o fim da validade da sessão. A validade
    # real é conferida no servidor (expires_at); o cookie só não fica sendo enviado depois do prazo.
    max_age = settings.session_ttl_hours * 3600
    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=max_age,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        settings.csrf_cookie_name,
        csrf,
        max_age=max_age,
        httponly=False,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
    )


def clear_auth_cookies(response: Response, settings: AppSettings) -> None:
    response.delete_cookie(settings.session_cookie_name, path="/")
    response.delete_cookie(settings.csrf_cookie_name, path="/")
    response.delete_cookie(settings.mfa_cookie_name, path="/")


def set_challenge_cookie(response: Response, raw: str, purpose: str, settings: AppSettings) -> None:
    """Autenticação incompleta: cookie próprio, curto e restrito; não é aceito por nenhuma rota autenticada."""
    minutes = settings.mfa_challenge_minutes if purpose == "totp" else settings.mfa_enrollment_minutes
    response.set_cookie(settings.mfa_cookie_name, raw, max_age=minutes * 60, httponly=True,
                        secure=settings.session_cookie_secure, samesite="strict", path="/")


def open_session(response: Response, created, settings: AppSettings) -> None:
    """Sessão completa: novos cookies (sem fixação) e descarte do estado intermediário."""
    set_auth_cookies(response, created.raw_token, created.raw_csrf, settings)
    response.delete_cookie(settings.mfa_cookie_name, path="/")


@router.post("/login")
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: DbSession,
    settings: AppSettings,
) -> dict:
    wait = login_throttle.retry_after(db, settings, payload.email, login_throttle.client_ip(request))
    if wait:
        login_throttle.record(db, request, payload.email, "blocked")
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Muitas tentativas sem sucesso. Tente novamente mais tarde.",
            headers={"Retry-After": str(wait)},
        )
    user = authenticate(db, payload.email, payload.password)
    if user is None:
        login_throttle.record(db, request, payload.email, "failure")
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="E-mail ou senha inválidos.",
        )
    if settings.enforce_password_policy_on_login and len(payload.password) < settings.password_min_length:
        login_throttle.record(db, request, payload.email, "success", user.id)
        db.commit()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Senha fora da política de segurança; troque-a em /conta/senha.")
    outcome = login_flow.after_password(db, settings, request, user, payload.email)
    db.commit()
    if outcome.kind == "totp":
        set_challenge_cookie(response, outcome.challenge, "totp", settings)
        return {"mfa_required": True, "next": "/api/v1/auth/login/2fa"}
    if outcome.kind == "enroll":
        set_challenge_cookie(response, outcome.challenge, "enroll", settings)
        return {"mfa_enrollment_required": True, "next": "/login/configurar-2fa"}
    open_session(response, outcome.created, settings)
    return UserResponse.model_validate(user).model_dump(mode="json")


class SecondFactor(BaseModel):
    code: str = Field(min_length=6, max_length=32)


@router.post("/login/2fa")
def login_second_factor(payload: SecondFactor, request: Request, response: Response, db: DbSession,
                        settings: AppSettings) -> dict:
    outcome = login_flow.verify(db, settings, request, request.cookies.get(settings.mfa_cookie_name), payload.code)
    db.commit()
    if outcome.kind != "session":
        headers = {"Retry-After": str(outcome.retry_after)} if outcome.retry_after else None
        raise HTTPException(status_code=outcome.status, detail=outcome.error, headers=headers)
    open_session(response, outcome.created, settings)
    return UserResponse.model_validate(outcome.created.user).model_dump(mode="json")


@router.get("/me", response_model=UserResponse)
def me(auth: CurrentAuth) -> UserResponse:
    return UserResponse.model_validate(auth.user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    response: Response,
    auth: CurrentAuth,
    db: DbSession,
    settings: AppSettings,
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> None:
    if not csrf_token or not secrets_match(auth.login_session.csrf_hash, csrf_token):
        raise HTTPException(status_code=403, detail="Token CSRF inválido.")
    auth.login_session.revoked_at = datetime.now(timezone.utc)
    auth.login_session.revoked_reason = "saída (logout)"
    db.commit()
    clear_auth_cookies(response, settings)
