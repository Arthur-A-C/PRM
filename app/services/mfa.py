"""Segundo fator TOTP (RFC 6238; Google/Microsoft Authenticator e similares) e códigos de recuperação.

Regras:
* ativação em duas etapas: o segredo nasce "pending" (expira em PRM_MFA_ENROLLMENT_MINUTES) e só vira "active"
  depois de um código válido. Ativação incompleta nunca protege nem bloqueia a conta.
* trocar de celular = novo cadastro pendente; o autenticador antigo continua valendo até o novo ser confirmado.
* cada intervalo de 30 s só é aceito uma vez (last_used_step, atualização condicional = sem corrida).
* tolerância de relógio de ±PRM_MFA_VALID_WINDOW intervalos (padrão ±30 s).
* códigos de recuperação: uso único, guardados com Argon2id; mostrados uma única vez.
* o segredo nunca é registrado em log nem devolvido depois da ativação.
"""

from __future__ import annotations

import base64
import hmac
import io
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.models import RecoveryCode, UserMFA
from app.services import mfa_crypto

STEP = 30
clock = time.time  # substituível nos testes
_log = logging.getLogger("prm.auth")
CODE = re.compile(r"^\d{6}$")
RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # sem 0/o/1/l/i
_hasher = PasswordHasher()


class EnrollmentError(ValueError):
    pass


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


def active(db: Session, user_id) -> UserMFA | None:
    return db.scalar(select(UserMFA).where(UserMFA.user_id == user_id, UserMFA.status == "active"))


def pending(db: Session, user_id) -> UserMFA | None:
    row = db.scalar(select(UserMFA).where(UserMFA.user_id == user_id, UserMFA.status == "pending"))
    if row and _utc(row.pending_expires_at) <= now_utc():
        db.delete(row)
        db.flush()
        return None
    return row


def is_enabled(db: Session, user_id) -> bool:
    return active(db, user_id) is not None


def pilot_allowed(settings, user) -> bool:
    if not settings.mfa_enabled:
        return False
    allowed = {e.strip().casefold() for e in settings.mfa_pilot_emails.split(",") if e.strip()}
    return not allowed or user.email.casefold() in allowed


# --- TOTP ------------------------------------------------------------------------------------------------

def _normalize_code(code: str) -> str:
    return re.sub(r"\s+", "", code or "")


def matching_step(secret: str, code: str, window: int, at: float | None = None) -> int | None:
    code = _normalize_code(code)
    if not CODE.match(code):
        return None
    totp = pyotp.TOTP(secret)
    current = int((clock() if at is None else at) // STEP)
    found = None
    for offset in range(-window, window + 1):  # sem retorno antecipado: tempo constante para a janela
        if hmac.compare_digest(totp.at((current + offset) * STEP), code):
            found = current + offset
    return found


def _secret(settings, row: UserMFA) -> str:
    return mfa_crypto.decrypt(settings, row.user_id, row.key_id, row.secret_ciphertext)


def verify_totp(db: Session, settings, user_id, code: str, at: float | None = None) -> bool:
    """Confere o código do autenticador ativo e consome o intervalo (não aceita o mesmo código duas vezes)."""
    row = active(db, user_id)
    if row is None:
        return False
    step = matching_step(_secret(settings, row), code, settings.mfa_valid_window, at)
    current = int((clock() if at is None else at) // STEP)
    if step is None or step <= row.last_used_step:
        # Diagnóstico sem dados sensíveis: só o motivo e a distância em intervalos (nunca o código ou o segredo).
        reason = "fora_da_janela" if step is None else "intervalo_ja_usado"
        _log.info("totp rejected user=%s reason=%s last_used_offset=%s", user_id, reason,
                  current - row.last_used_step if row.last_used_step else None)
        return False
    consumed = db.execute(update(UserMFA).where(UserMFA.id == row.id, UserMFA.last_used_step < step)
                          .values(last_used_step=step))
    db.flush()
    if consumed.rowcount != 1:
        _log.info("totp rejected user=%s reason=concorrencia", user_id)
    return consumed.rowcount == 1


# --- códigos de recuperação --------------------------------------------------------------------------------

def _new_recovery_code() -> str:
    raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(10))
    return f"{raw[:5]}-{raw[5:]}"


def _normalize_recovery(code: str) -> str:
    return re.sub(r"[\s-]+", "", (code or "").strip().lower())


def looks_like_recovery(code: str) -> bool:
    value = _normalize_recovery(code)
    return len(value) == 10 and all(c in RECOVERY_ALPHABET for c in value)


def regenerate_recovery_codes(db: Session, settings, user_id) -> list[str]:
    db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user_id))
    codes = [_new_recovery_code() for _ in range(settings.mfa_recovery_codes)]
    for code in codes:
        db.add(RecoveryCode(user_id=user_id, code_hash=_hasher.hash(_normalize_recovery(code))))
    db.flush()
    return codes


def remaining_recovery_codes(db: Session, user_id) -> int:
    return len(db.scalars(select(RecoveryCode.id).where(RecoveryCode.user_id == user_id,
                                                        RecoveryCode.used_at.is_(None))).all())


def use_recovery_code(db: Session, user_id, code: str) -> bool:
    if not looks_like_recovery(code):
        return False
    value = _normalize_recovery(code)
    for row in db.scalars(select(RecoveryCode).where(RecoveryCode.user_id == user_id, RecoveryCode.used_at.is_(None))):
        try:
            _hasher.verify(row.code_hash, value)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            continue
        used = db.execute(update(RecoveryCode).where(RecoveryCode.id == row.id, RecoveryCode.used_at.is_(None))
                          .values(used_at=now_utc()))
        db.flush()
        return used.rowcount == 1
    return False


# --- cadastro ----------------------------------------------------------------------------------------------

def provisioning_uri(settings, email: str, secret: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=settings.mfa_issuer)


def qr_svg_data_uri(uri: str) -> str:
    import qrcode
    import qrcode.image.svg

    image = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathFillImage, box_size=8, border=2)
    buffer = io.BytesIO()
    image.save(buffer)
    return "data:image/svg+xml;base64," + base64.b64encode(buffer.getvalue()).decode()


def start_enrollment(db: Session, settings, user) -> dict:
    """Cria (ou recria) o cadastro pendente. O segredo só é mostrado nesta resposta, para o próprio usuário."""
    if not mfa_crypto.available(settings):
        raise EnrollmentError("2FA indisponível: a chave de cifra não está configurada no servidor.")
    db.execute(delete(UserMFA).where(UserMFA.user_id == user.id, UserMFA.status == "pending"))
    secret = pyotp.random_base32()  # 160 bits
    kid, token = mfa_crypto.encrypt(settings, user.id, secret)
    expires = now_utc() + timedelta(minutes=settings.mfa_enrollment_minutes)
    db.add(UserMFA(user_id=user.id, status="pending", key_id=kid, secret_ciphertext=token,
                   pending_expires_at=expires, last_used_step=0, attempts=0))
    db.flush()
    uri = provisioning_uri(settings, user.email, secret)
    return {"qr": qr_svg_data_uri(uri), "secret": " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)),
            "expires_at": expires.isoformat(), "replacing": is_enabled(db, user.id)}


def confirm_enrollment(db: Session, settings, user, code: str, at: float | None = None) -> list[str]:
    """Confirma o cadastro pendente com um código válido; troca o autenticador antigo e gera novos códigos."""
    row = pending(db, user.id)
    if row is None:
        raise EnrollmentError("Cadastro expirado ou inexistente. Gere um novo QR Code.")
    row.attempts += 1
    if row.attempts > settings.mfa_challenge_max_attempts:
        db.delete(row)
        db.flush()
        raise EnrollmentError("Tentativas esgotadas. Gere um novo QR Code.")
    step = matching_step(_secret(settings, row), code, settings.mfa_valid_window, at)
    if step is None:
        db.flush()
        raise EnrollmentError("Código inválido. Confira o horário do celular e tente novamente.")
    db.execute(delete(UserMFA).where(UserMFA.user_id == user.id, UserMFA.status == "active"))
    db.flush()
    row.status, row.activated_at, row.pending_expires_at = "active", now_utc(), None
    row.last_used_step, row.attempts = step, 0
    db.flush()
    return regenerate_recovery_codes(db, settings, user.id)


def remove(db: Session, user_id) -> None:
    db.execute(delete(UserMFA).where(UserMFA.user_id == user_id))
    db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user_id))
    db.flush()
