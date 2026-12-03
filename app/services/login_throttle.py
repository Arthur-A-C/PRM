"""Limite de tentativas de login e registro de acessos, guardados no PostgreSQL.

Por ficar no banco, o limite vale para qualquer número de processos/réplicas da API e sobrevive a reinícios.
Toda tentativa vira uma linha em login_attempts (sucesso, falha ou bloqueio), útil para auditoria.

Regras, dentro da janela PRM_LOGIN_WINDOW_MINUTES (padrão 15 min). Só falhas contam; bloqueios não estendem a janela:
  1. conta + IP: PRM_LOGIN_MAX_FAILURES_PER_ACCOUNT (5) falhas desde o último login correto da conta.
     Quem erra a senha bloqueia só a própria origem: o dono legítimo, em outro IP, continua entrando.
  2. IP: PRM_LOGIN_MAX_FAILURES_PER_IP (20) falhas, para qualquer conta (varredura de senhas a partir de uma origem).
     Um login correto NÃO zera esta regra (senão o atacante zeraria entrando na própria conta).
  3. conta, de qualquer IP: PRM_LOGIN_MAX_FAILURES_GLOBAL (50) falhas desde o último login correto (ataque distribuído).
     Valor alto de propósito: bloquear o dono exige um atacante com muitos IPs, e mesmo assim só por uma janela.
  4. 2º fator: PRM_MFA_MAX_FAILURES (10) códigos errados da conta, de qualquer IP, na janela (força bruta no TOTP).
  5. 2º fator, ataque lento: PRM_MFA_LOCKOUT_FAILURES (30) erros desde o último login completo travam o 2FA da conta
     por PRM_MFA_LOCKOUT_HOURS (24 h) a partir do último erro. O dono destrava com um gestor redefinindo o 2FA.
Senha correta seguida de 2FA pendente fica registrada como success/stage='password' e NÃO zera as regras 1 e 3:
só o login completo zera (senão quem tem a senha zeraria o limite a cada tentativa de código).
O IP vem de request.client, que o uvicorn só troca pelo X-Forwarded-For quando a conexão chega do gateway confiável
(FORWARDED_ALLOW_IPS); cabeçalhos enviados pelo cliente não alteram o IP considerado.
"""

from __future__ import annotations

import logging
import math
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import LoginAttempt
from app.services.security import normalize_email

logger = logging.getLogger("prm.auth")
RETENTION = timedelta(days=90)
MFA_LOCKOUT_LOOKBACK = timedelta(days=7)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def client_ip(request) -> str | None:
    return request.client.host[:64] if request.client else None


def _last_success(db: Session, email: str, since: datetime) -> datetime:
    last = db.scalar(select(func.max(LoginAttempt.attempted_at)).where(
        LoginAttempt.email == email, LoginAttempt.outcome == "success", LoginAttempt.attempted_at > since,
        or_(LoginAttempt.stage.is_(None), LoginAttempt.stage != "password")))
    return max(since, _utc(last)) if last else since


def _wait(db: Session, conditions, since: datetime, limit: int, window: timedelta, now: datetime) -> float:
    recent = db.scalars(
        select(LoginAttempt.attempted_at)
        .where(LoginAttempt.outcome == "failure", LoginAttempt.attempted_at > since, *conditions)
        .order_by(LoginAttempt.attempted_at.desc())
        .limit(limit)
    ).all()
    if len(recent) < limit:
        return 0.0
    return (_utc(recent[-1]) + window - now).total_seconds()


def retry_after(db: Session, settings: Settings, email: str, ip: str | None) -> int:
    """Segundos até a próxima tentativa permitida; 0 quando a tentativa pode prosseguir."""
    email = normalize_email(email)[:320]
    now = datetime.now(timezone.utc)
    window = timedelta(minutes=settings.login_window_minutes)
    start = now - window
    since_success = _last_success(db, email, start)
    waits = [_wait(db, (LoginAttempt.email == email,), since_success,
                   settings.login_max_failures_global, window, now)]
    if ip:
        waits.append(_wait(db, (LoginAttempt.email == email, LoginAttempt.ip == ip), since_success,
                           settings.login_max_failures_per_account, window, now))
        waits.append(_wait(db, (LoginAttempt.ip == ip,), start, settings.login_max_failures_per_ip, window, now))
    wait = max(waits)
    return math.ceil(wait) if wait > 0 else 0


def mfa_retry_after(db: Session, settings: Settings, email: str) -> int:
    """Limite específico do 2º fator: códigos errados da conta, de qualquer IP, dentro da janela."""
    email = normalize_email(email)[:320]
    now = datetime.now(timezone.utc)
    window = timedelta(minutes=settings.login_window_minutes)
    code_stage = LoginAttempt.stage.in_(("totp", "recovery"))
    wait = _wait(db, (LoginAttempt.email == email, code_stage), now - window, settings.mfa_max_failures, window, now)
    # Trava progressiva: muitos erros desde o último login completo (ataque lento, abaixo do limite da janela).
    # Ao atingir mfa_lockout_failures erros desde o último login completo (até 7 dias), cada novo erro trava o 2FA da
    # conta por mfa_lockout_hours a partir do ÚLTIMO erro: o atacante fica com ~1 palpite por dia.
    since = _last_success(db, email, now - MFA_LOCKOUT_LOOKBACK)
    failures = db.scalar(select(func.count()).select_from(LoginAttempt).where(
        LoginAttempt.email == email, code_stage, LoginAttempt.outcome == "failure", LoginAttempt.attempted_at > since))
    if failures >= settings.mfa_lockout_failures:
        latest = db.scalar(select(func.max(LoginAttempt.attempted_at)).where(
            LoginAttempt.email == email, code_stage, LoginAttempt.outcome == "failure", LoginAttempt.attempted_at > since))
        wait = max(wait, (_utc(latest) + timedelta(hours=settings.mfa_lockout_hours) - now).total_seconds())
    return math.ceil(wait) if wait > 0 else 0


def record(db: Session, request, email: str, outcome: str, user_id=None, stage: str | None = None) -> None:
    """Grava a tentativa na sessão atual (quem chama faz o commit)."""
    agent = request.headers.get("user-agent", "")[:200] or None
    ip = client_ip(request)
    db.add(LoginAttempt(attempted_at=datetime.now(timezone.utc), email=normalize_email(email)[:320], ip=ip,
                        user_agent=agent, outcome=outcome, user_id=user_id, stage=stage))
    if outcome != "success":
        logger.warning("login %s stage=%s email=%r ip=%s", outcome, stage or "password", normalize_email(email)[:320], ip)
    if random.random() < 0.01:  # limpeza ocasional, barata com o índice em attempted_at
        db.execute(delete(LoginAttempt).where(LoginAttempt.attempted_at < datetime.now(timezone.utc) - RETENTION))
