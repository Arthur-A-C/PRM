"""Inteligência proativa orientada a acontecimentos (baixo custo, deduplicada e sem mensagens inventadas).

- Regras determinísticas detectam acontecimentos reais do PRM e (quando conectado) do Outlook/Calendário.
- O modelo de IA não fica rodando em loop: só entra quando o funcionário clica numa ação contextual ou conversa.
- Respeita horário de silêncio, limite diário, preferências por tipo de aviso e isolamento estrito por ``user_id``.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, time as Time, timedelta, timezone
from types import SimpleNamespace
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import IntegrityError

from app.models import User
from app.models.intelligence import IntelligenceCalendarLink, IntelligenceEvent
from app.models.meetings import Activity, Meeting
from app.models.suppliers import Supplier, SupplierDocument, SupplierInteraction
from app.services.access import MANAGERS
from app.services.intelligence import calendar_sync, microsoft, scheduling
from app.services.intelligence.tools import Args, Tool, ToolContext, ToolError, activity_link, supplier_link

log = logging.getLogger("prm.intelligence.proactive")

PRIORITY_RANK = {"alta": 0, "normal": 1, "baixa": 2}


def _now():
    return datetime.now(timezone.utc)


def _aware(value):
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _events_ready(db) -> bool:
    return inspect(db.connection()).has_table("intelligence_events")


def _in_quiet_hours(local_now: datetime, start_hhmm: str, end_hhmm: str) -> bool:
    try:
        s = Time.fromisoformat(start_hhmm)
        e = Time.fromisoformat(end_hhmm)
    except ValueError:
        return False
    cur = local_now.time()
    if s == e:
        return False
    if s < e:
        return s <= cur < e
    return cur >= s or cur < e


def serialize_event(row: IntelligenceEvent) -> dict:
    created = _aware(row.created_at)
    return {
        "id": str(row.id),
        "tipo": row.event_type,
        "prioridade": row.priority,
        "status": row.status,
        "titulo": row.title,
        "mensagem": row.message,
        "origem_tipo": row.source_kind,
        "origem_id": row.source_id,
        "link": row.source_link or "/intelligence",
        "acoes": list(row.suggested_actions or []),
        "lido": row.read_at is not None,
        "criado_em": created.isoformat() if created else None,
    }


def record_event(
    db,
    user,
    *,
    event_type: str,
    dedup_key: str,
    title: str,
    message: str,
    priority: str = "normal",
    source_kind: str = "",
    source_id: str = "",
    source_link: str = "",
    payload: dict | None = None,
    suggested_actions: list | None = None,
    now: datetime | None = None,
) -> IntelligenceEvent | None:
    if not _events_ready(db):
        return None
    now = now or _now()
    prefs = scheduling.get_or_default_preferences(db, user)
    if not prefs.get("proactive_enabled", True):
        return None
    if event_type in (prefs.get("muted_event_types") or []):
        return None

    tz = ZoneInfo(prefs.get("timezone") or "America/Sao_Paulo")
    local_now = now.astimezone(tz)
    if priority != "alta" and _in_quiet_hours(local_now, prefs.get("quiet_hours_start", "19:00"), prefs.get("quiet_hours_end", "08:00")):
        return None

    day_start = datetime.combine(local_now.date(), Time.min, tz).astimezone(timezone.utc)
    today_count = db.scalar(select(func.count()).select_from(IntelligenceEvent).where(
        IntelligenceEvent.user_id == user.id,
        IntelligenceEvent.created_at >= day_start,
    )) or 0
    if priority != "alta" and today_count >= int(prefs.get("max_daily_proactive") or 20):
        return None

    existing = db.scalar(select(IntelligenceEvent).where(
        IntelligenceEvent.user_id == user.id,
        IntelligenceEvent.dedup_key == dedup_key[:200],
    ))
    if existing is not None:
        return None

    row = IntelligenceEvent(
        organization_id=user.organization_id,
        user_id=user.id,
        event_type=event_type[:60],
        dedup_key=dedup_key[:200],
        priority=priority,
        status="pendente",
        title=title[:240],
        message=message[:4000],
        source_kind=source_kind[:40],
        source_id=str(source_id)[:200],
        source_link=source_link[:400],
        payload=payload or {},
        suggested_actions=suggested_actions or [],
        ai_enriched=False,
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        return None
    return row


def run_for_user(db, settings, user, *, now: datetime | None = None, check_outlook: bool = True) -> dict:
    if not getattr(settings, "intelligence_proactive_enabled", True) or not _events_ready(db):
        return {"created": 0}
    prefs = scheduling.get_or_default_preferences(db, user)
    if not prefs.get("proactive_enabled", True):
        return {"created": 0}

    now = now or _now()
    tz = ZoneInfo(prefs.get("timezone") or "America/Sao_Paulo")
    local_now = now.astimezone(tz)
    today = local_now.date()
    today_iso = today.isoformat()
    first_name = (user.name or "").split(" ")[0] or "Olá"
    created = 0

    def emit(**kw):
        nonlocal created
        if record_event(db, user, now=now, **kw) is not None:
            created += 1

    has_activities = inspect(db.connection()).has_table("activities")
    meetings_today_count = 0
    overdue_count = 0

    if has_activities:
        # 1. Reunião próxima
        rem_min = int(prefs.get("meeting_reminder_minutes") or 30)
        horizon = now + timedelta(minutes=rem_min)
        future_limit = now + timedelta(days=7)
        open_events = list(db.scalars(select(Activity).where(
            Activity.organization_id == user.organization_id,
            Activity.kind == "event",
            Activity.status.not_in(("done", "cancelled")),
            Activity.due_at.is_not(None),
            Activity.due_at >= now - timedelta(hours=1),
            Activity.due_at <= future_limit,
        ).order_by(Activity.due_at)))

        my_events = []
        for ev in open_events:
            sched_p = [str(p).casefold() for p in ((ev.details or {}).get("schedule") or {}).get("participants") or []]
            if ev.assignee_user_id == user.id or user.name.casefold() in sched_p or (user.email and user.email.casefold() in sched_p):
                my_events.append(ev)

        for ev in my_events:
            s_utc = _aware(ev.due_at)
            if s_utc.astimezone(tz).date() == today and s_utc >= now:
                meetings_today_count += 1
            if now <= s_utc <= horizon:
                hhmm = s_utc.astimezone(tz).strftime("%H:%M")
                emit(
                    event_type="reuniao_em_breve",
                    dedup_key=f"meet_soon:{ev.id}:{today_iso}",
                    priority="alta",
                    title=f"Reunião às {hhmm}: {ev.title}",
                    message=f"{first_name}, sua reunião “{ev.title}” começa às {hhmm}. Posso preparar uma sugestão de pauta e o resumo das últimas negociações.",
                    source_kind="reuniao",
                    source_id=str(ev.meeting_id),
                    source_link=f"/planner?view=reunioes&meeting={ev.meeting_id}",
                    suggested_actions=[
                        {"label": "Preparar pauta e resumo", "prompt": f"Prepare uma sugestão de pauta e resumo para a reunião '{ev.title}' (reunião id {ev.meeting_id})."},
                        {"label": "Ver reunião", "href": f"/planner?view=reunioes&meeting={ev.meeting_id}"},
                    ],
                )

        # 2. Conflito entre reuniões do PRM
        for i in range(len(my_events)):
            a = my_events[i]
            a_s = _aware(a.due_at)
            a_e = _aware(a.end_at) or (a_s + timedelta(minutes=60))
            for j in range(i + 1, len(my_events)):
                b = my_events[j]
                b_s = _aware(b.due_at)
                b_e = _aware(b.end_at) or (b_s + timedelta(minutes=60))
                if a_s < b_e and a_e > b_s:
                    id1, id2 = sorted((str(a.id), str(b.id)))
                    emit(
                        event_type="conflito_agenda",
                        dedup_key=f"conflict:{id1}:{id2}",
                        priority="alta",
                        title=f"Conflito de agenda: {a.title} × {b.title}",
                        message=f"Identifiquei conflito entre “{a.title}” e “{b.title}” em {a_s.astimezone(tz).strftime('%d/%m às %H:%M')}. Posso sugerir um novo horário livre.",
                        source_kind="reuniao",
                        source_id=str(a.meeting_id),
                        source_link="/planner",
                        suggested_actions=[
                            {"label": "Sugerir novo horário", "prompt": f"Identifiquei conflito entre '{a.title}' e '{b.title}'. Verifique minha disponibilidade e sugira horários para remarcar."},
                            {"label": "Ver agenda", "href": "/planner"},
                        ],
                    )

        # 3. Tarefas atrasadas do funcionário
        overdue = list(db.scalars(select(Activity).where(
            Activity.organization_id == user.organization_id,
            Activity.assignee_user_id == user.id,
            Activity.approval == "published",
            Activity.kind == "task",
            Activity.status.not_in(("done", "cancelled")),
        )))
        for act in overdue:
            is_late = (act.due_date and act.due_date < today) or (act.due_at and _aware(act.due_at) < now)
            if is_late:
                overdue_count += 1
        if overdue_count:
            emit(
                event_type="tarefa_atrasada",
                dedup_key=f"overdue_summary:{today_iso}:{overdue_count}",
                priority="normal",
                title=f"Você tem {overdue_count} tarefa(s) atrasada(s)",
                message=f"{first_name}, há {overdue_count} tarefa(s) pendente(s) com prazo vencido no seu Planner.",
                source_kind="planner",
                source_id=str(user.id),
                source_link="/planner",
                suggested_actions=[
                    {"label": "Listar tarefas atrasadas", "prompt": "Quais são minhas tarefas atrasadas no momento?"},
                    {"label": "Abrir Planner", "href": "/planner"},
                ],
            )

        # 4. Para gestores: tarefas concluídas recentemente pela equipe
        if user.role in MANAGERS:
            since_24h = now - timedelta(hours=24)
            users_map = {u.id: u.name for u in db.scalars(select(User).where(User.organization_id == user.organization_id))}
            for done_act in db.scalars(select(Activity).where(
                Activity.organization_id == user.organization_id,
                Activity.completed_at >= since_24h,
                Activity.assignee_user_id.is_not(None),
                Activity.assignee_user_id != user.id,
                Activity.kind == "task",
            ).order_by(Activity.completed_at.desc()).limit(5)):
                actor_name = users_map.get(done_act.assignee_user_id, "Um colega")
                emit(
                    event_type="atividade_equipe",
                    dedup_key=f"team_done:{done_act.id}",
                    priority="baixa",
                    title=f"{actor_name} concluiu “{done_act.title}”",
                    message=f"{actor_name} concluiu a tarefa “{done_act.title}”.",
                    source_kind="planner",
                    source_id=str(done_act.id),
                    source_link=activity_link(done_act.id),
                    suggested_actions=[
                        {"label": "Ver atividade", "href": activity_link(done_act.id)},
                        {"label": "Resumo da equipe", "prompt": f"O que {actor_name} concluiu e tratou hoje?"},
                    ],
                )

    # 5. Fornecedores do funcionário: negociações paradas, quentes sem retorno e documentos novos
    stalled_count = 0
    if inspect(db.connection()).has_table("suppliers"):
        stalled_days = int(getattr(settings, "supplier_stalled_negotiation_days", 7))
        my_suppliers = list(db.scalars(select(Supplier).where(
            Supplier.organization_id == user.organization_id,
            Supplier.responsible_user_id == user.id,
            Supplier.archived_at.is_(None),
        ).order_by(Supplier.updated_at.desc())))
        for s in my_suppliers:
            d = s.data or {}
            last_iso = (d.get("last_interaction") or (s.created_at.isoformat() if s.created_at else ""))[:10]
            idle_days = None
            if last_iso:
                try:
                    idle_days = (today - datetime.fromisoformat(last_iso).date()).days
                except ValueError:
                    idle_days = None
            if s.stage in {"negociacao", "aguardando"} and idle_days is not None and idle_days >= stalled_days:
                stalled_count += 1
                emit(
                    event_type="negociacao_parada",
                    dedup_key=f"stalled:{s.id}:{today_iso}",
                    priority="normal",
                    title=f"Negociação parada: {s.name} ({idle_days} dias)",
                    message=f"A negociação com {s.name} está aguardando retorno há {idle_days} dias.",
                    source_kind="fornecedor",
                    source_id=str(s.id),
                    source_link=supplier_link(s.id),
                    suggested_actions=[
                        {"label": "Consultar negociação", "prompt": f"Mostre o histórico e a situação atual da negociação com {s.name} (id {s.id})."},
                        {"label": "Registrar interação", "prompt": f"Quero registrar uma interação com {s.name} (id {s.id})."},
                        {"label": "Ver fornecedor", "href": supplier_link(s.id)},
                    ],
                )
            elif s.score == "quente" and not d.get("next_action"):
                emit(
                    event_type="fornecedor_quente_sem_acao",
                    dedup_key=f"hot_no_next:{s.id}:{today_iso}",
                    priority="normal",
                    title=f"Fornecedor quente sem próxima ação: {s.name}",
                    message=f"{s.name} está classificado como quente e está sem próxima ação definida.",
                    source_kind="fornecedor",
                    source_id=str(s.id),
                    source_link=supplier_link(s.id),
                    suggested_actions=[
                        {"label": "Criar tarefa", "prompt": f"Crie uma tarefa de acompanhamento para {s.name} (id {s.id})."},
                        {"label": "Ver fornecedor", "href": supplier_link(s.id)},
                    ],
                )
        since_doc = now - timedelta(hours=24)
        sup_ids = [s.id for s in my_suppliers]
        sup_map = {s.id: s for s in my_suppliers}
        if sup_ids:
            for doc in db.scalars(select(SupplierDocument).where(
                SupplierDocument.supplier_id.in_(sup_ids),
                SupplierDocument.created_at >= since_doc,
            ).limit(5)):
                sup = sup_map.get(doc.supplier_id)
                if sup:
                    doc_name = (doc.data or {}).get("original_name") or (doc.data or {}).get("category") or "documento"
                    emit(
                        event_type="documento_recebido",
                        dedup_key=f"doc:{doc.id}",
                        priority="normal",
                        title=f"Novo documento de {sup.name}",
                        message=f"Recebemos o documento “{doc_name}” vinculado ao fornecedor {sup.name}.",
                        source_kind="fornecedor",
                        source_id=str(sup.id),
                        source_link=supplier_link(sup.id),
                        suggested_actions=[
                            {"label": "Ver fornecedor", "href": supplier_link(sup.id)},
                            {"label": "Consultar ficha", "prompt": f"Consulte os documentos e a ficha de {sup.name} (id {sup.id})."},
                        ],
                    )

    # 6. Outlook e Calendário Microsoft (somente se conectado)
    email_replies_count = 0
    if check_outlook and microsoft.configured(settings) and microsoft.account_for(db, user):
        ctx = ToolContext(db, SimpleNamespace(user=user), settings)
        since_mail = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            data = microsoft.graph(ctx, "GET", "/me/messages", params={
                "$filter": f"receivedDateTime ge {since_mail}",
                "$orderby": "receivedDateTime desc",
                "$top": 25,
                "$select": "id,conversationId,subject,from,toRecipients,receivedDateTime,isRead,hasAttachments,bodyPreview,webLink",
            })
            emails = [microsoft._message(m) for m in data.get("value", [])]
            from app.routers.intelligence_automation import supplier_matches
            matches = supplier_matches(ctx, emails)
            for m in matches:
                email_replies_count += 1
                emit(
                    event_type="resposta_fornecedor_email",
                    dedup_key=f"ms_reply:{m['email_id']}",
                    priority="alta",
                    title=f"Resposta de {m['fornecedor']}: {m['assunto'] or 'E-mail'}",
                    message=(
                        f"{first_name}, você recebeu uma resposta de {m['fornecedor']} sobre “{m['assunto']}”. "
                        "Posso resumir a resposta, registrar uma interação e preparar o retorno."
                    ),
                    source_kind="email",
                    source_id=m["email_id"],
                    source_link=m["link"],
                    payload={"fornecedor_id": m["fornecedor_id"], "email_id": m["email_id"]},
                    suggested_actions=[
                        {"label": "Resumir e-mail", "prompt": f"Leia e resuma o e-mail id {m['email_id']} da {m['fornecedor']}, destacando informações comerciais."},
                        {"label": "Registrar interação", "prompt": f"Leia o e-mail id {m['email_id']} e prepare o registro de interação em {m['fornecedor']} (id {m['fornecedor_id']})."},
                        {"label": "Preparar resposta", "prompt": f"Leia o e-mail id {m['email_id']} da {m['fornecedor']} e prepare um rascunho de resposta para eu confirmar."},
                        {"label": "Ver fornecedor", "href": m["link"]},
                    ],
                )
        except Exception as exc:
            log.info("Proativo Outlook e-mails ignorado para user=%s: %s", user.id, exc)

        # Alterações / cancelamentos / recusas no calendário vinculado
        try:
            cal_res = calendar_sync.pull_outlook_changes(ctx)
            for upd in cal_res.get("atualizadas", []):
                emit(
                    event_type="reuniao_remarcada_outlook",
                    dedup_key=f"cal_upd:{upd['meeting_id']}:{upd['dia']}:{upd['inicio']}",
                    priority="alta",
                    title=f"Reunião remarcada no Outlook: {upd['titulo']}",
                    message=f"{first_name}, a reunião “{upd['titulo']}” foi alterada no Outlook para {upd['dia']} às {upd['inicio']}.",
                    source_kind="reuniao",
                    source_id=upd["meeting_id"],
                    source_link=upd["link"],
                    suggested_actions=[{"label": "Ver reunião", "href": upd["link"]}],
                )
            for canc in cal_res.get("canceladas", []):
                emit(
                    event_type="reuniao_cancelada_outlook",
                    dedup_key=f"cal_canc:{canc['meeting_id']}",
                    priority="alta",
                    title=f"Reunião cancelada no Outlook: {canc['titulo']}",
                    message=f"{first_name}, a reunião “{canc['titulo']}” foi cancelada no Outlook.",
                    source_kind="reuniao",
                    source_id=canc["meeting_id"],
                    source_link=canc["link"],
                    suggested_actions=[{"label": "Ver reunião", "href": canc["link"]}],
                )
            for link_row in db.scalars(select(IntelligenceCalendarLink).where(
                IntelligenceCalendarLink.user_id == user.id,
                IntelligenceCalendarLink.sync_status == "synced",
            )):
                meeting = db.get(Meeting, link_row.meeting_id)
                declined = (((meeting.metadata_confirmed or {}).get("outlook") or {}).get("recusados") or []) if meeting else []
                for guest in declined:
                    emit(
                        event_type="convite_recusado",
                        dedup_key=f"declined:{link_row.meeting_id}:{guest}",
                        priority="alta",
                        title=f"{guest} recusou o convite: {meeting.title}",
                        message=f"{guest} recusou o convite da reunião “{meeting.title}”. Posso verificar outro horário disponível?",
                        source_kind="reuniao",
                        source_id=str(meeting.id),
                        source_link=f"/planner?view=reunioes&meeting={meeting.id}",
                        suggested_actions=[
                            {"label": "Sugerir outro horário", "prompt": f"O participante {guest} recusou a reunião '{meeting.title}'. Sugira outro horário livre."},
                        ],
                    )
        except Exception as exc:
            log.info("Proativo Outlook calendário ignorado para user=%s: %s", user.id, exc)

    # 7. Resumo matinal se houver pendências reais
    if prefs.get("digest_enabled", True) and (meetings_today_count or overdue_count or stalled_count or email_replies_count):
        emit(
            event_type="resumo_matinal",
            dedup_key=f"briefing:{today_iso}",
            priority="normal",
            title=f"Bom dia, {first_name}!",
            message=(
                f"Você tem {meetings_today_count} reunião(ões) hoje, {overdue_count} tarefa(s) atrasada(s), "
                f"{stalled_count} negociação(ões) parada(s) e {email_replies_count} resposta(s) recente(s) de fornecedores."
            ),
            source_kind="resumo",
            source_id=today_iso,
            source_link="/intelligence",
            suggested_actions=[
                {"label": "Ver minhas prioridades", "prompt": "Resuma minhas reuniões de hoje, tarefas atrasadas e negociações que precisam de atenção."},
            ],
        )

    db.flush()
    return {"created": created}


def run_cycle(db, settings, *, now: datetime | None = None, check_outlook: bool = True) -> dict:
    if not getattr(settings, "intelligence_proactive_enabled", True) or not _events_ready(db):
        return {"users": 0, "created": 0}
    total_created, checked = 0, 0
    for u in db.scalars(select(User).where(User.active.is_(True)).order_by(User.id)):
        checked += 1
        try:
            res = run_for_user(db, settings, u, now=now, check_outlook=check_outlook)
            total_created += res["created"]
        except Exception as exc:
            log.warning("Falha no ciclo proativo para user=%s: %s", u.id, exc)
    db.commit()
    return {"users": checked, "created": total_created}


def list_active_events(db, user, *, limit: int = 15) -> list[dict]:
    if not _events_ready(db):
        return []
    now = _now()
    rows = list(db.scalars(select(IntelligenceEvent).where(
        IntelligenceEvent.organization_id == user.organization_id,
        IntelligenceEvent.user_id == user.id,
        IntelligenceEvent.status.in_(("pendente", "adiado")),
    ).order_by(IntelligenceEvent.created_at.desc()).limit(limit * 3)))
    active = []
    for r in rows:
        if r.status == "adiado" and r.snooze_until and _aware(r.snooze_until) > now:
            continue
        active.append(r)
    active.sort(key=lambda r: (PRIORITY_RANK.get(r.priority, 9), -(_aware(r.created_at).timestamp())))
    return [serialize_event(r) for r in active[:limit]]


def dismiss_event(db, user, identifier: uuid.UUID) -> dict:
    row = db.scalar(select(IntelligenceEvent).where(
        IntelligenceEvent.id == identifier,
        IntelligenceEvent.user_id == user.id,
        IntelligenceEvent.organization_id == user.organization_id,
    ))
    if row is None:
        raise LookupError("Aviso proativo não encontrado.")
    row.status = "dispensado"
    row.read_at = row.read_at or _now()
    db.flush()
    return serialize_event(row)


def snooze_event(db, user, identifier: uuid.UUID, *, minutes: int = 60) -> dict:
    row = db.scalar(select(IntelligenceEvent).where(
        IntelligenceEvent.id == identifier,
        IntelligenceEvent.user_id == user.id,
        IntelligenceEvent.organization_id == user.organization_id,
    ))
    if row is None:
        raise LookupError("Aviso proativo não encontrado.")
    row.status = "adiado"
    row.snooze_until = _now() + timedelta(minutes=max(5, min(minutes, 1440)))
    db.flush()
    return serialize_event(row)


# ------------------------------------------------------------------------------------------------ ferramentas

class EmptyProactiveArgs(Args):
    atualizar: bool = True


def list_proactive_tool(ctx, args: EmptyProactiveArgs):
    if args.atualizar:
        run_for_user(ctx.db, ctx.settings, ctx.user, check_outlook=True)
        ctx.db.commit()
    items = list_active_events(ctx.db, ctx.user, limit=15)
    return {"total": len(items), "avisos": items}


class ProactiveActionArgs(Args):
    aviso_id: uuid.UUID
    acao: Literal["dispensar", "adiar"] = "dispensar"
    minutos: int = Field(default=60, ge=5, le=1440)


def act_proactive_tool(ctx, args: ProactiveActionArgs):
    try:
        res = dismiss_event(ctx.db, ctx.user, args.aviso_id) if args.acao == "dispensar" else snooze_event(ctx.db, ctx.user, args.aviso_id, minutes=args.minutos)
    except LookupError as exc:
        raise ToolError(str(exc)) from exc
    ctx.db.commit()
    return res


def proactive_tools() -> list[Tool]:
    return [
        Tool("consultar_avisos_proativos", "Lista os avisos proativos pendentes do funcionário (respostas de fornecedores, conflitos, reuniões próximas, negociações paradas).",
             EmptyProactiveArgs, "read", list_proactive_tool, "Verificando avisos proativos"),
        Tool("gerenciar_aviso_proativo", "Dispensa ou adia um aviso proativo do funcionário.",
             ProactiveActionArgs, "memory", act_proactive_tool, "Atualizando aviso proativo"),
    ]
