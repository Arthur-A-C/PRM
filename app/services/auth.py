from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import LoginSession, User
from app.services.security import (
    DUMMY_PASSWORD_HASH,
    hash_secret,
    new_secret,
    normalize_email,
    verify_password,
)


@dataclass(frozen=True)
class CreatedSession:
    user: User
    login_session: LoginSession
    raw_token: str
    raw_csrf: str


@dataclass(frozen=True)
class AuthContext:
    user: User
    login_session: LoginSession


def authenticate(db: Session, email: str, password: str) -> User | None:
    user = db.scalar(select(User).where(User.email == normalize_email(email)))
    if not user or not user.active:
        # Mesmo custo de uma senha errada: o tempo de resposta não revela quais e-mails têm conta ativa.
        verify_password(DUMMY_PASSWORD_HASH, password)
        return None
    if not verify_password(user.password_hash, password):
        return None
    return user


def now_utc() -> datetime:
    """Relógio das sessões (UTC, com fuso). Separado para os testes simularem dias sem esperar."""
    return datetime.now(timezone.utc)


def create_login_session(db: Session, user: User, settings: Settings, *, request=None,
                         mfa_verified: bool = False) -> CreatedSession:
    """Sessão completa, sempre com token novo (sem fixação de sessão). Só é criada depois de todas as etapas.

    Validade ABSOLUTA: expires_at = instante da autenticação completa + PRM_SESSION_TTL_HOURS (padrão 168 h).
    Nada prolonga esse prazo (o uso só atualiza last_seen_at); só um novo login completo abre outro período."""
    raw_token = new_secret()
    raw_csrf = new_secret()
    now = now_utc()
    previous = request.cookies.get(settings.session_cookie_name) if request is not None else None
    if previous:
        # Novo login no mesmo navegador: a sessão antiga (cujo cookie será sobrescrito) é encerrada no servidor.
        old = db.scalar(select(LoginSession).where(LoginSession.token_hash == hash_secret(previous),
                                                   LoginSession.revoked_at.is_(None)))
        if old is not None:
            old.revoked_at, old.revoked_reason = now, "novo login"
    login_session = LoginSession(
        user_id=user.id,
        token_hash=hash_secret(raw_token),
        csrf_hash=hash_secret(raw_csrf),
        expires_at=now + timedelta(hours=settings.session_ttl_hours),
        last_seen_at=now,
        ip=request.client.host[:64] if request is not None and request.client else None,
        user_agent=(request.headers.get("user-agent", "")[:200] or None) if request is not None else None,
        mfa_verified=mfa_verified,
        # O login acabou de conferir a senha (e o 2º fator, quando houver): vale como reautenticação recente.
        reauth_at=now,
        reauth_mfa=mfa_verified,
    )
    db.add(login_session)
    db.flush()
    return CreatedSession(user, login_session, raw_token, raw_csrf)


TOUCH_EVERY = timedelta(seconds=60)


def _utc(value):
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


def find_auth_context(db: Session, raw_token: str | None, settings: Settings | None = None) -> AuthContext | None:
    if not raw_token:
        return None
    if settings is None:
        from app.config import get_settings
        settings = get_settings()
    now = now_utc()
    # Expiração conferida no servidor, a cada requisição (o cookie expirar no navegador não basta).
    row = db.execute(
        select(User, LoginSession)
        .join(LoginSession, LoginSession.user_id == User.id)
        .where(
            LoginSession.token_hash == hash_secret(raw_token),
            LoginSession.revoked_at.is_(None),
            LoginSession.expires_at > now,
            User.active.is_(True),
        )
    ).one_or_none()
    if not row:
        return None
    user, login_session = row
    seen = _utc(login_session.last_seen_at or login_session.created_at)
    if settings.session_idle_minutes and seen and seen < now - timedelta(minutes=settings.session_idle_minutes):
        # Inatividade: encerra no servidor (não basta o cookie expirar).
        login_session.revoked_at, login_session.revoked_reason = now, "inatividade"
        db.commit()
        return None
    if seen is None or now - seen > TOUCH_EVERY:
        login_session.last_seen_at = now
        db.commit()
    return AuthContext(user, login_session)

