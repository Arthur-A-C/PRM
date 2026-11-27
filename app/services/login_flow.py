"""Etapas do login compartilhadas pela página (/login) e pela API (/api/v1/auth/login).

senha correta ─┬─ 2FA ativo ............ desafio 'totp' (cookie prm_mfa) → código → sessão completa
               ├─ 2FA exigido, sem cadastro → desafio 'enroll' → cadastro + código → sessão completa
               └─ caso contrário ........ sessão completa
O desafio nunca é sessão: não abre páginas, APIs nem operações. A sessão completa é sempre criada com token novo.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.services import login_throttle, mfa
from app.services import security_center as center
from app.services.auth import CreatedSession, create_login_session


@dataclass
class Outcome:
    kind: str                      # session | totp | enroll | error
    created: CreatedSession | None = None
    challenge: str | None = None
    error: str | None = None
    status: int = 200
    retry_after: int = 0
    notices: list | None = None


def after_password(db: Session, settings, request, user, email: str) -> Outcome:
    if mfa.is_enabled(db, user.id):
        login_throttle.record(db, request, email, "success", user.id, stage="password")
        return Outcome("totp", challenge=center.create_challenge(db, settings, user, "totp", request))
    if center.requirement(db, user).required:
        login_throttle.record(db, request, email, "success", user.id, stage="password")
        center.record(db, "login_enrollment_required", organization_id=user.organization_id, subject_id=user.id,
                      request=request)
        return Outcome("enroll", challenge=center.create_challenge(db, settings, user, "enroll", request))
    login_throttle.record(db, request, email, "success", user.id)
    return Outcome("session", created=create_login_session(db, user, settings, request=request))


def _blocked(db, settings, request, user) -> int:
    return max(login_throttle.mfa_retry_after(db, settings, user.email),
               login_throttle.retry_after(db, settings, user.email, login_throttle.client_ip(request)))


def verify(db: Session, settings, request, raw_challenge: str | None, code: str) -> Outcome:
    found = center.find_challenge(db, raw_challenge, "totp")
    if found is None:
        return Outcome("error", error="Verificação expirada. Entre novamente com e-mail e senha.", status=401)
    challenge, user = found
    wait = _blocked(db, settings, request, user)
    if wait:
        login_throttle.record(db, request, user.email, "blocked", user.id, stage="totp")
        return Outcome("error", error=f"Muitas tentativas sem sucesso. Tente novamente em {max(1, wait // 60)} min.",
                       status=429, retry_after=wait)
    method = center.verify_second_factor(db, settings, user.id, code)
    if method is None:
        stage = "recovery" if mfa.looks_like_recovery(code) else "totp"
        login_throttle.record(db, request, user.email, "failure", user.id, stage=stage)
        exhausted = center.count_challenge_failure(db, settings, challenge)
        center.record(db, "mfa_challenge_exhausted" if exhausted else "mfa_failure",
                      organization_id=user.organization_id, subject_id=user.id, request=request, stage=stage,
                      notify=exhausted)
        message = ("Tentativas esgotadas. Entre novamente com e-mail e senha." if exhausted
                   else "Código inválido ou já utilizado.")
        return Outcome("error", error=message, status=401)
    if not center.consume_challenge(db, challenge):
        return Outcome("error", error="Verificação já utilizada. Entre novamente.", status=401)
    login_throttle.record(db, request, user.email, "success", user.id, stage=method)
    if method == "recovery":
        center.record(db, "mfa_recovery_used", organization_id=user.organization_id, actor_id=user.id,
                      subject_id=user.id, request=request, notify=True,
                      remaining=mfa.remaining_recovery_codes(db, user.id))
    center.record(db, "login_mfa_success", organization_id=user.organization_id, actor_id=user.id, subject_id=user.id,
                  request=request, method=method)
    notices = center.unseen_notices(db, user.id)
    return Outcome("session", created=create_login_session(db, user, settings, request=request, mfa_verified=True),
                   notices=notices)


def enrollment_user(db: Session, raw_challenge: str | None):
    found = center.find_challenge(db, raw_challenge, "enroll")
    return found if found else None


def finish_enrollment(db: Session, settings, request, raw_challenge: str | None, code: str):
    """Cadastro obrigatório durante o login. Devolve (Outcome, códigos de recuperação)."""
    found = center.find_challenge(db, raw_challenge, "enroll")
    if found is None:
        return Outcome("error", error="Sessão de cadastro expirada. Entre novamente.", status=401), None
    challenge, user = found
    wait = _blocked(db, settings, request, user)
    if wait:
        return Outcome("error", error="Muitas tentativas sem sucesso. Tente mais tarde.", status=429,
                       retry_after=wait), None
    try:
        codes = mfa.confirm_enrollment(db, settings, user, code)
    except mfa.EnrollmentError as exc:
        login_throttle.record(db, request, user.email, "failure", user.id, stage="totp")
        if center.count_challenge_failure(db, settings, challenge):
            return Outcome("error", error="Tentativas esgotadas. Entre novamente.", status=401), None
        return Outcome("error", error=str(exc), status=422), None
    if not center.consume_challenge(db, challenge):
        return Outcome("error", error="Cadastro já concluído. Entre novamente.", status=401), None
    login_throttle.record(db, request, user.email, "success", user.id, stage="totp")
    center.record(db, "mfa_enabled", organization_id=user.organization_id, actor_id=user.id, subject_id=user.id,
                  request=request, notify=True, method="login_obrigatorio")
    return Outcome("session", created=create_login_session(db, user, settings, request=request,
                                                           mfa_verified=True)), codes
