"""Central de Segurança: política de 2FA por cargo, autenticação incompleta, reautenticação, sessões,
eventos de segurança e autorizações reforçadas para operações nas lojas.

Princípios:
* o estado "senha correta, falta o 2º fator" é um AuthChallenge, nunca uma sessão: nenhuma rota autenticada o aceita;
* ações sensíveis exigem reautenticação recente (senha + 2FA quando ativo) na própria sessão;
* operações enfileiradas nas lojas recebem uma autorização persistente (StoreWriteAuthorization), limitada ao lote,
  à finalidade e a uma validade; o worker confere a autorização no banco antes de gravar;
* eventos guardam apenas metadados (nunca senha, segredo, código, token ou QR Code).
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app.models import (AuthChallenge, LoginSession, SecurityEvent, SecurityPolicy, StoreWriteAuthorization, User,
                        UserMFA)
from app.services import mfa
from app.services.security import hash_secret, new_secret

audit_log = logging.getLogger("prm.audit")
ROLES = ("desenvolvedor", "gestor", "vendedor")
ADMIN_ROLES = frozenset({"desenvolvedor", "gestor"})
# Cargos com autorização para publicar, remover ou alterar dados sensíveis (fase 3 do rollout).
CRITICAL_ROLES = ADMIN_ROLES
STORE_PURPOSES = ("store_publish", "store_rollback", "store_removal", "store_restore", "batch_publish")
EVENT_LABELS = {
    "mfa_enrollment_started": "Cadastro do autenticador iniciado",
    "mfa_enabled": "2FA ativado",
    "mfa_replaced": "Autenticador trocado (novo celular)",
    "mfa_disabled": "2FA desativado pelo usuário",
    "mfa_reset_by_admin": "2FA redefinido por administrador",
    "mfa_recovery_used": "Código de recuperação utilizado",
    "mfa_recovery_regenerated": "Novos códigos de recuperação gerados",
    "mfa_failure": "Código 2FA incorreto",
    "mfa_challenge_exhausted": "Verificação 2FA bloqueada por tentativas",
    "login_mfa_success": "Login com 2FA",
    "login_enrollment_required": "Login exigiu cadastro do 2FA",
    "reauth_success": "Reautenticação",
    "reauth_failure": "Reautenticação recusada",
    "session_revoked": "Sessão encerrada",
    "sessions_revoked": "Sessões encerradas",
    "policy_changed": "Política de 2FA alterada",
    "store_authorization_issued": "Autorização reforçada para loja emitida",
    "store_authorization_missing": "Operação de loja sem autenticação reforçada (modo auditoria)",
    "store_authorization_refused": "Operação de loja recusada pela política reforçada",
    "store_authorization_revoked": "Autorizações de loja revogadas",
    "account_created": "Conta criada",
}
SAFE_DETAIL_KEYS = {"reason", "method", "role", "require_mfa", "enforce_from", "purpose", "scope", "items", "count",
                    "session", "sessions", "mode", "verification", "ticket", "target_role", "replacing", "remaining",
                    "stage", "authorization", "expires", "problem"}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


def client_ip(request) -> str | None:
    return request.client.host[:64] if request is not None and request.client else None


# --- eventos ----------------------------------------------------------------------------------------------

def record(db: Session, event: str, *, organization_id=None, actor_id=None, subject_id=None, request=None,
           notify=False, **details) -> None:
    clean = {k: (v if isinstance(v, (int, float, bool)) or v is None else str(v)[:200])
             for k, v in details.items() if k in SAFE_DETAIL_KEYS}
    organization_id, actor_id, subject_id = (_as_uuid(v) for v in (organization_id, actor_id, subject_id))
    db.add(SecurityEvent(organization_id=organization_id, event=event[:60], actor_id=actor_id, subject_id=subject_id,
                         ip=client_ip(request), details=clean, notify=notify, at=now_utc()))
    audit_log.info("security %s actor=%s subject=%s %s", event, actor_id, subject_id,
                   json.dumps(clean, ensure_ascii=False, sort_keys=True))


def _as_uuid(value):
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def unseen_notices(db: Session, user_id, limit=10) -> list[dict]:
    rows = db.scalars(select(SecurityEvent).where(SecurityEvent.subject_id == user_id, SecurityEvent.notify.is_(True),
                                                  SecurityEvent.seen_at.is_(None))
                      .order_by(SecurityEvent.at.desc()).limit(limit)).all()
    return [describe_event(r) for r in rows]


def mark_notices_seen(db: Session, user_id) -> None:
    db.execute(update(SecurityEvent).where(SecurityEvent.subject_id == user_id, SecurityEvent.notify.is_(True),
                                           SecurityEvent.seen_at.is_(None)).values(seen_at=now_utc()))


def describe_event(row: SecurityEvent, names: dict | None = None) -> dict:
    names = names or {}
    return {"id": str(row.id), "at": _utc(row.at).isoformat(), "event": row.event,
            "label": EVENT_LABELS.get(row.event, row.event), "actor": names.get(str(row.actor_id), None),
            "subject": names.get(str(row.subject_id), None), "ip": row.ip, "details": row.details or {}}


# --- política ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Requirement:
    required: bool          # 2FA obrigatório agora (sem ele não há sessão completa)
    grace_until: datetime | None  # obrigatório no futuro: aviso, sem bloqueio


def policies(db: Session, organization_id) -> dict[str, SecurityPolicy]:
    return {p.role: p for p in db.scalars(select(SecurityPolicy).where(SecurityPolicy.organization_id == organization_id))}


def requirement(db: Session, user) -> Requirement:
    policy = db.get(SecurityPolicy, (user.organization_id, user.role))
    if policy is None or not policy.require_mfa:
        return Requirement(False, None)
    start = _utc(policy.enforce_from)
    if start and start > now_utc():
        return Requirement(False, start)
    return Requirement(True, None)


def set_policy(db: Session, admin, role: str, require_mfa: bool, enforce_from: datetime | None, request=None):
    if role not in ROLES:
        raise ValueError("Cargo inválido.")
    if enforce_from is not None:
        enforce_from = _utc(enforce_from)
    policy = db.get(SecurityPolicy, (admin.organization_id, role))
    if policy is None:
        policy = SecurityPolicy(organization_id=admin.organization_id, role=role)
        db.add(policy)
    policy.require_mfa, policy.enforce_from = require_mfa, enforce_from if require_mfa else None
    policy.updated_by, policy.updated_at = admin.id, now_utc()
    closed = 0
    if require_mfa and (enforce_from is None or enforce_from <= now_utc()):
        # Passou a valer agora: sessões abertas sem 2FA desse cargo são encerradas (novo login leva ao cadastro).
        members = select(User.id).where(User.organization_id == admin.organization_id, User.role == role)
        closed = db.execute(update(LoginSession).where(
            LoginSession.user_id.in_(members), LoginSession.revoked_at.is_(None),
            or_(LoginSession.mfa_verified.is_(None), LoginSession.mfa_verified.is_(False)),
            LoginSession.user_id != admin.id).values(revoked_at=now_utc(), revoked_reason="política de 2FA"),
            execution_options={"synchronize_session": False}).rowcount
    record(db, "policy_changed", organization_id=admin.organization_id, actor_id=admin.id, request=request,
           role=role, require_mfa=require_mfa, enforce_from=enforce_from.isoformat() if enforce_from else None,
           sessions=closed)
    db.flush()
    return policy


# --- autenticação incompleta ------------------------------------------------------------------------------

def create_challenge(db: Session, settings, user, purpose: str, request=None) -> str:
    raw = new_secret()
    minutes = settings.mfa_challenge_minutes if purpose == "totp" else settings.mfa_enrollment_minutes
    db.execute(update(AuthChallenge).where(AuthChallenge.user_id == user.id, AuthChallenge.consumed_at.is_(None))
               .values(consumed_at=now_utc()))  # um desafio por vez por usuário
    db.add(AuthChallenge(user_id=user.id, token_hash=hash_secret(raw), purpose=purpose, attempts=0,
                         expires_at=now_utc() + timedelta(minutes=minutes), ip=client_ip(request), created_at=now_utc()))
    db.flush()
    return raw


def find_challenge(db: Session, raw: str | None, purpose: str | None = None):
    if not raw:
        return None
    row = db.execute(select(AuthChallenge, User).join(User, User.id == AuthChallenge.user_id).where(
        AuthChallenge.token_hash == hash_secret(raw), AuthChallenge.consumed_at.is_(None),
        AuthChallenge.expires_at > now_utc(), User.active.is_(True))).one_or_none()
    if row is None or (purpose and row[0].purpose != purpose):
        return None
    return row


def consume_challenge(db: Session, challenge: AuthChallenge) -> bool:
    done = db.execute(update(AuthChallenge).where(AuthChallenge.id == challenge.id, AuthChallenge.consumed_at.is_(None))
                      .values(consumed_at=now_utc()))
    db.flush()
    return done.rowcount == 1


def count_challenge_failure(db: Session, settings, challenge: AuthChallenge) -> bool:
    """Registra a falha; True quando as tentativas do desafio acabaram (ele é encerrado)."""
    challenge.attempts += 1
    exhausted = challenge.attempts >= settings.mfa_challenge_max_attempts
    if exhausted:
        challenge.consumed_at = now_utc()
    db.flush()
    return exhausted


def verify_second_factor(db: Session, settings, user_id, code: str) -> str | None:
    """'totp' ou 'recovery' quando o código confere; None caso contrário."""
    if mfa.looks_like_recovery(code):
        return "recovery" if mfa.use_recovery_code(db, user_id, code) else None
    try:
        return "totp" if mfa.verify_totp(db, settings, user_id, code) else None
    except mfa.mfa_crypto.KeysUnavailable:
        # Sem a chave não há como conferir o TOTP: falha fechada (códigos de recuperação continuam valendo).
        audit_log.error("mfa keys unavailable: TOTP verification refused user=%s", user_id)
        return None


# --- sessões ----------------------------------------------------------------------------------------------

def revoke_sessions(db: Session, user_id, reason: str, *, except_session=None) -> int:
    query = update(LoginSession).where(LoginSession.user_id == user_id, LoginSession.revoked_at.is_(None))
    if except_session is not None:
        query = query.where(LoginSession.id != except_session)
    count = db.execute(query.values(revoked_at=now_utc(), revoked_reason=reason[:60])).rowcount
    db.execute(update(AuthChallenge).where(AuthChallenge.user_id == user_id, AuthChallenge.consumed_at.is_(None))
               .values(consumed_at=now_utc()))
    db.flush()
    return count


def revoke_store_authorizations(db: Session, user_id, reason: str) -> int:
    count = db.execute(update(StoreWriteAuthorization).where(StoreWriteAuthorization.user_id == user_id,
                                                             StoreWriteAuthorization.revoked_at.is_(None))
                       .values(revoked_at=now_utc(), revoked_reason=reason[:120])).rowcount
    db.flush()
    return count


def active_sessions(db: Session, organization_id=None, user_id=None) -> list[dict]:
    query = (select(LoginSession, User).join(User, User.id == LoginSession.user_id)
             .where(LoginSession.revoked_at.is_(None), LoginSession.expires_at > now_utc()))
    if organization_id is not None:
        query = query.where(User.organization_id == organization_id)
    if user_id is not None:
        query = query.where(LoginSession.user_id == user_id)
    rows = db.execute(query.order_by(LoginSession.created_at.desc()).limit(500)).all()
    return [{"id": str(s.id), "user_id": str(u.id), "user": u.name, "role": u.role,
             "created_at": _utc(s.created_at).isoformat() if s.created_at else None,
             "last_seen_at": _utc(s.last_seen_at or s.created_at).isoformat() if (s.last_seen_at or s.created_at) else None,
             "expires_at": _utc(s.expires_at).isoformat(), "ip": s.ip, "user_agent": s.user_agent,
             "mfa": bool(s.mfa_verified)} for s, u in rows]


# --- reautenticação ---------------------------------------------------------------------------------------

REAUTH_HEADER = {"X-PRM-Reauth": "required"}


def recent(auth, settings, *, mfa_needed: bool) -> bool:
    at = _utc(auth.login_session.reauth_at)
    if at is None or at < now_utc() - timedelta(minutes=settings.reauth_minutes):
        return False
    return bool(auth.login_session.reauth_mfa) or not mfa_needed


def require_reauth(db: Session, auth, settings, message="Confirme sua identidade para continuar.") -> None:
    """Ações sensíveis da própria conta: senha recente e, se o 2FA estiver ativo, também o código."""
    if not recent(auth, settings, mfa_needed=mfa.is_enabled(db, auth.user.id)):
        raise HTTPException(401, detail={"code": "reauth_required", "message": message,
                                         "mfa": mfa.is_enabled(db, auth.user.id)}, headers=REAUTH_HEADER)


def require_admin(auth) -> None:
    if auth.user.role not in ADMIN_ROLES:
        raise HTTPException(403, "Acesso restrito à administração.")


def strong_for_role(db: Session, auth, settings) -> None:
    """Reautenticação forte para ações administrativas e de loja: exige 2FA quando a política do cargo o exige."""
    enrolled = mfa.is_enabled(db, auth.user.id)
    if requirement(db, auth.user).required and not enrolled:
        raise HTTPException(403, "Seu cargo exige autenticação em duas etapas. Ative o 2FA em Meu perfil → Segurança.")
    if not recent(auth, settings, mfa_needed=enrolled):
        raise HTTPException(401, detail={"code": "reauth_required", "mfa": enrolled,
                                         "message": "Esta operação exige confirmação recente da sua identidade."},
                            headers=REAUTH_HEADER)


# --- operações nas lojas ----------------------------------------------------------------------------------

def items_digest(items) -> str:
    return hashlib.sha256(json.dumps(sorted(str(i) for i in items), ensure_ascii=False).encode()).hexdigest()


def store_authorization(db: Session, auth, settings, *, purpose: str, scope: str, items=(), request=None) -> str | None:
    """Antes de enfileirar/autorizar escrita em loja. Devolve o ID da autorização persistente (ou None).

    off: nada muda. audit: sem autenticação forte recente a operação segue, mas fica registrada.
    enforce: exige reautenticação forte (senha + 2FA quando ativo/obrigatório) e emite a autorização.
    """
    mode = settings.store_strong_auth
    if mode == "off":
        return None
    if purpose not in STORE_PURPOSES:
        raise ValueError("Finalidade de autorização inválida.")
    items = list(items)
    if mode == "enforce":
        try:
            strong_for_role(db, auth, settings)
        except HTTPException:
            record(db, "store_authorization_refused", organization_id=auth.user.organization_id,
                   actor_id=auth.user.id, request=request, purpose=purpose, scope=scope, count=len(items))
            db.commit()
            raise
    else:
        enrolled = mfa.is_enabled(db, auth.user.id)
        if not recent(auth, settings, mfa_needed=enrolled):
            record(db, "store_authorization_missing", organization_id=auth.user.organization_id,
                   actor_id=auth.user.id, request=request, purpose=purpose, scope=scope, count=len(items), mode=mode)
            db.flush()
            return None
    row = StoreWriteAuthorization(
        id=uuid.uuid4(), organization_id=auth.user.organization_id, user_id=auth.user.id,
        session_id=auth.login_session.id, purpose=purpose, scope=str(scope)[:200], items_sha256=items_digest(items),
        item_count=len(items), mfa=bool(auth.login_session.reauth_mfa), created_at=now_utc(),
        expires_at=now_utc() + timedelta(hours=settings.store_authorization_hours))
    db.add(row)
    record(db, "store_authorization_issued", organization_id=auth.user.organization_id, actor_id=auth.user.id,
           request=request, purpose=purpose, scope=scope, count=len(items), authorization=row.id,
           expires=row.expires_at.isoformat())
    db.flush()
    return str(row.id)


def store_authorization_session(auth, settings, *, purpose: str, scope: str, items=(), request=None) -> str | None:
    """Mesma regra, com sessão própria do banco do PRM (rotas cujas operações usam só a fila SQLite).

    Em 'audit', indisponibilidade do banco nunca impede a operação; em 'enforce', falha fechada."""
    if settings.store_strong_auth == "off":
        return None
    from app.db import get_engine
    try:
        with Session(get_engine(), expire_on_commit=False) as db:
            granted = store_authorization(db, auth, settings, purpose=purpose, scope=scope, items=items,
                                          request=request)
            db.commit()
            return granted
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        if settings.store_strong_auth == "enforce":
            raise HTTPException(503, "Não foi possível registrar a autorização reforçada; nada foi enfileirado.") from None
        audit_log.warning("store strong auth (audit) unavailable: %s", type(exc).__name__)
        return None


class StoreAuthorizationRefused(PermissionError):
    pass


def check_store_authorization(db: Session, settings, authorization_id, *, actor, organization_id, purposes, scope):
    """Chamado pelo worker imediatamente antes de gravar na loja. Não depende de sessão nem de código TOTP."""
    mode = settings.store_strong_auth
    if mode == "off":
        return True
    if mode == "audit":
        # Auditoria: nunca interrompe nem grava no banco a cada item (o registro do lote já foi feito ao confirmar).
        try:
            problem = _store_problem(db, authorization_id, actor, organization_id, purposes, scope)
        except Exception as exc:  # noqa: BLE001 - auditoria não pode derrubar o envio
            problem = f"verificação indisponível ({type(exc).__name__})"
        if problem:
            audit_log.warning("store strong auth (audit) scope=%s actor=%s problem=%s", scope, actor, problem)
        return problem is None
    problem = _store_problem(db, authorization_id, actor, organization_id, purposes, scope)
    if problem is None:
        return True
    record(db, "store_authorization_refused", organization_id=organization_id,
           actor_id=actor if _is_uuid(actor) else None, scope=scope, problem=problem, mode=mode)
    db.commit()
    raise StoreAuthorizationRefused(f"Autorização reforçada {problem}; confirme o envio novamente com 2FA.")


def _store_problem(db: Session, authorization_id, actor, organization_id, purposes, scope) -> str | None:
    problem = None
    row = None
    try:
        row = db.get(StoreWriteAuthorization, uuid.UUID(str(authorization_id))) if authorization_id else None
    except ValueError:
        row = None
    if row is None:
        problem = "ausente"
    elif str(row.user_id) != str(actor) or str(row.organization_id) != str(organization_id):
        problem = "de outro usuário"
    elif row.purpose not in purposes or row.scope != str(scope)[:200]:
        problem = "fora do escopo"
    elif row.revoked_at is not None:
        problem = "revogada"
    elif _utc(row.expires_at) <= now_utc():
        problem = "expirada"
    else:
        user = db.get(User, row.user_id)
        if user is None or not user.active:
            problem = "usuário inativo"
        elif requirement(db, user).required and not (row.mfa and mfa.is_enabled(db, user.id)):
            problem = "sem 2FA exigido pelo cargo"
    return problem


def _is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


# --- visão administrativa ---------------------------------------------------------------------------------

def overview(db: Session, admin) -> dict:
    org = admin.organization_id
    users = db.scalars(select(User).where(User.organization_id == org).order_by(User.name)).all()
    active_mfa = {r.user_id: r for r in db.scalars(select(UserMFA).where(UserMFA.status == "active",
                                                                         UserMFA.user_id.in_([u.id for u in users])))}
    rules = policies(db, org)
    people = []
    for u in users:
        req = requirement(db, u)
        row = active_mfa.get(u.id)
        people.append({"id": str(u.id), "name": u.name, "email": u.email, "role": u.role, "active": u.active,
                       "mfa": row is not None,
                       "mfa_since": _utc(row.activated_at).isoformat() if row and row.activated_at else None,
                       "recovery_left": mfa.remaining_recovery_codes(db, u.id) if row else 0,
                       "required": req.required, "grace_until": req.grace_until.isoformat() if req.grace_until else None,
                       "critical": u.role in CRITICAL_ROLES})
    names = {p["id"]: p["name"] for p in people}
    from app.models import LoginAttempt
    since = now_utc() - timedelta(days=7)
    org_emails = {u.email for u in users}
    # Só tentativas contra contas desta organização: nada de e-mail, IP ou etapa de outras organizações.
    blocked = db.scalars(select(LoginAttempt).where(LoginAttempt.attempted_at > since,
                                                    LoginAttempt.outcome.in_(("blocked", "failure")),
                                                    LoginAttempt.email.in_(sorted(org_emails)))
                         .order_by(LoginAttempt.attempted_at.desc()).limit(200)).all()
    events = db.scalars(select(SecurityEvent).where(SecurityEvent.organization_id == org)
                        .order_by(SecurityEvent.at.desc()).limit(200)).all()
    return {
        "people": people,
        "admins_without_mfa": [p for p in people if p["critical"] and p["active"] and not p["mfa"]],
        "policy": {r: {"require_mfa": bool(rules[r].require_mfa) if r in rules else False,
                       "enforce_from": _utc(rules[r].enforce_from).isoformat() if r in rules and rules[r].enforce_from else None}
                   for r in ROLES},
        "sessions": active_sessions(db, organization_id=org),
        "attempts": [{"at": _utc(a.attempted_at).isoformat(), "outcome": a.outcome, "stage": a.stage or "password",
                      "email": a.email, "ip": a.ip} for a in blocked],
        "events": [describe_event(e, names) for e in events],
    }
