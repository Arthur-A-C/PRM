"""Sincronização de reuniões entre Planner (PRM), Outlook e Microsoft Teams.

Regras:
- O registro principal da reunião vive no PRM (`Meeting` + `Activity` via `planner_hub`), ligado ao fornecedor quando houver.
- Quando o funcionário conectou a conta Microsoft com `Calendars.ReadWrite`, a reunião também é criada/atualizada/cancelada
  no calendário do Outlook (com link do Teams em conta corporativa).
- Prevenção de duplicidade no PRM e chave única (`user_id`, `provider`, `meeting_id`) em `intelligence_calendar_links`.
- O hook do Planner (`sync_planner_meeting_if_connected`) nunca interrompe a tela do Planner se o Microsoft Graph falhar.
"""
from __future__ import annotations

import logging
import uuid
from datetime import date as Day, datetime, time as Time, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import select

from app.models import User
from app.models.intelligence import IntelligenceCalendarLink
from app.models.meetings import Activity, Meeting
from app.services import planner_hub
from app.services.intelligence import microsoft
from app.services.intelligence.tools import ToolContext, ToolError, ZONE, _http, activity_link, supplier_link
from app.services.meeting_activities import get_meeting

log = logging.getLogger("prm.intelligence.calendar")


def _now():
    return datetime.now(timezone.utc)


def _has_calendar_write(ctx) -> bool:
    if not microsoft.configured(ctx.settings):
        return False
    account = microsoft.account_for(ctx.db, ctx.user)
    if account is None:
        return False
    granted = {s.lower() for s in (account.scopes or "").split()}
    return not granted or "calendars.readwrite" in granted or any(g.endswith("/calendars.readwrite") for g in granted)


def _resolve_participants(ctx, internal_ids: list[uuid.UUID], external_emails: list[str]):
    names, attendee_emails = [], []
    if internal_ids:
        rows = list(ctx.db.scalars(select(User).where(
            User.organization_id == ctx.user.organization_id,
            User.active.is_(True),
            User.id.in_(internal_ids),
        )))
        found = {u.id: u for u in rows}
        missing = [str(uid) for uid in internal_ids if uid not in found]
        if missing:
            raise ToolError("Funcionário participante não encontrado ou inativo nesta organização.")
        for uid in internal_ids:
            u = found[uid]
            names.append(u.name)
            if u.email and u.email.casefold() != (ctx.user.email or "").casefold():
                attendee_emails.append(u.email)
    cleaned_external = [e.strip() for e in (external_emails or []) if e and e.strip()]
    if cleaned_external:
        microsoft._valid_emails(cleaned_external)
        for email in cleaned_external:
            if email.casefold() != (ctx.user.email or "").casefold():
                attendee_emails.append(email)
            names.append(email)
    dedup_names = list(dict.fromkeys(names))[:30]
    dedup_emails = list(dict.fromkeys(attendee_emails))[:30]
    return dedup_names, dedup_emails


def _find_duplicate_meeting(db, user, title: str, day: Day, start_time: Time | None):
    needle = title.strip().casefold()
    rows = list(db.scalars(select(Activity).where(
        Activity.organization_id == user.organization_id,
        Activity.kind == "event",
        Activity.status != "cancelled",
    )))
    for act in rows:
        if (act.title or "").strip().casefold() != needle:
            continue
        act_day = act.due_date or (act.due_at.astimezone(ZONE).date() if act.due_at else None)
        if act_day != day:
            continue
        if start_time is None or act.due_at is None:
            return act
        act_time = act.due_at.astimezone(ZONE).time().replace(second=0, microsecond=0)
        if act_time == start_time.replace(second=0, microsecond=0):
            return act
    return None


def _upsert_link(db, user, meeting_id: uuid.UUID, activity_id: uuid.UUID | None, **fields) -> IntelligenceCalendarLink:
    link = db.scalar(select(IntelligenceCalendarLink).where(
        IntelligenceCalendarLink.user_id == user.id,
        IntelligenceCalendarLink.provider == "microsoft",
        IntelligenceCalendarLink.meeting_id == meeting_id,
    ))
    if link is None:
        link = IntelligenceCalendarLink(
            organization_id=user.organization_id,
            user_id=user.id,
            meeting_id=meeting_id,
            activity_id=activity_id,
            provider="microsoft",
        )
        db.add(link)
    elif activity_id is not None:
        link.activity_id = activity_id
    for k, v in fields.items():
        setattr(link, k, v)
    db.flush()
    return link


def _annotate_meeting_outlook(db, meeting_id: uuid.UUID, activity_id: uuid.UUID | None, info: dict):
    meeting = db.get(Meeting, meeting_id)
    if meeting is not None:
        meta = dict(meeting.metadata_confirmed or {})
        meta["outlook"] = info
        meeting.metadata_confirmed = meta
    if activity_id is not None:
        act = db.get(Activity, activity_id)
        if act is not None:
            det = dict(act.details or {})
            det["outlook"] = info
            act.details = det


def create_synced_meeting(
    ctx: ToolContext,
    *,
    titulo: str,
    dia: Day,
    inicio: Time,
    duracao_minutos: int = 60,
    participantes_internos: list[uuid.UUID] | None = None,
    participantes_externos: list[str] | None = None,
    fornecedor_id: uuid.UUID | None = None,
    local: str = "",
    pauta: str = "",
    sincronizar_outlook: bool = True,
    teams: bool = True,
) -> dict:
    from app.routers.meetings import PlannerItemInput

    names, attendee_emails = _resolve_participants(ctx, participantes_internos or [], participantes_externos or [])
    duplicate = _find_duplicate_meeting(ctx.db, ctx.user, titulo, dia, inicio)
    if duplicate is not None:
        raise ToolError(
            f"Já existe uma reunião aberta com o título “{titulo}” em {dia.strftime('%d/%m/%Y')} às {inicio.strftime('%H:%M')}."
        )

    payload = _http(lambda: PlannerItemInput(
        type="meeting",
        title=titulo,
        description=pauta,
        supplier_id=fornecedor_id,
        date=dia,
        time=inicio,
        duration_minutes=duracao_minutos,
        participants=names,
        location=local,
        origin="supplier" if fornecedor_id else "planner",
    ))
    created = _http(lambda: planner_hub.create_item(ctx.db, ctx.user, payload))
    meeting_id = uuid.UUID(created["meeting_id"])
    activity_id = uuid.UUID(created["activity_id"])

    out = {
        "meeting_id": str(meeting_id),
        "activity_id": str(activity_id),
        "titulo": titulo,
        "dia": dia.isoformat(),
        "inicio": inicio.strftime("%H:%M"),
        "duracao_minutos": duracao_minutos,
        "participantes": names,
        "link": f"/planner?view=reunioes&meeting={meeting_id}",
        "atividade_link": activity_link(activity_id),
        "outlook_sincronizado": False,
        "teams_link": None,
        "observacao": None,
    }
    if fornecedor_id:
        out["fornecedor_link"] = supplier_link(fornecedor_id)

    if not sincronizar_outlook:
        return out

    if not _has_calendar_write(ctx):
        out["observacao"] = "Reunião criada no Planner. Conta Microsoft não conectada (ou sem permissão de calendário) para sincronizar no Outlook."
        return out

    end_dt = datetime.combine(dia, inicio) + timedelta(minutes=duracao_minutos)
    try:
        ev = microsoft.create_event(ctx, microsoft.CreateEventArgs(
            assunto=titulo,
            dia=dia,
            inicio=inicio,
            fim=end_dt.time(),
            participantes=attendee_emails,
            local=local,
            descricao=pauta,
            teams=teams,
        ))
        info = {
            "event_id": ev.get("id") or "",
            "web_link": ev.get("link") or "",
            "teams_url": ev.get("teams") or "",
        }
        _upsert_link(
            ctx.db, ctx.user, meeting_id, activity_id,
            external_event_id=info["event_id"],
            external_web_link=info["web_link"],
            teams_join_url=info["teams_url"],
            sync_status="synced",
            last_synced_at=_now(),
            last_error="",
        )
        _annotate_meeting_outlook(ctx.db, meeting_id, activity_id, info)
        out["outlook_sincronizado"] = True
        out["outlook_link"] = info["web_link"] or None
        out["teams_link"] = info["teams_url"] or None
        if ev.get("observacao"):
            out["observacao"] = ev["observacao"]
    except (ToolError, microsoft.MicrosoftError) as exc:
        _upsert_link(
            ctx.db, ctx.user, meeting_id, activity_id,
            sync_status="error",
            last_error=str(exc)[:500],
        )
        out["observacao"] = f"Reunião criada no Planner, mas falhou ao sincronizar com o Outlook: {exc}"
    return out


def update_or_cancel_synced_meeting(
    ctx: ToolContext,
    *,
    meeting_id: uuid.UUID,
    acao: str,
    titulo: str | None = None,
    dia: Day | None = None,
    inicio: Time | None = None,
    duracao_minutos: int | None = None,
    local: str | None = None,
    pauta: str | None = None,
    motivo: str = "Atualização via PRM Intelligence",
) -> dict:
    from app.routers.meetings import ScheduleInput

    meeting = _http(lambda: get_meeting(ctx.db, ctx.user, meeting_id, lock=True))
    event = ctx.db.scalar(select(Activity).where(
        Activity.meeting_id == meeting.id,
        Activity.proposal_local_id == "meeting-event",
    ))
    if event is None:
        raise ToolError("Esta reunião não possui item de agenda editável no Planner.")

    sched = (meeting.metadata_confirmed or {}).get("schedule") or {}
    cur_time = None
    if sched.get("time"):
        try:
            cur_time = Time.fromisoformat(sched["time"])
        except ValueError:
            cur_time = None
    new_title = titulo or meeting.title
    new_day = dia or meeting.meeting_date
    if new_day is None:
        raise ToolError("A reunião não possui data definida.")
    new_time = inicio if inicio is not None else cur_time
    new_dur = duracao_minutos if duracao_minutos is not None else (sched.get("duration_minutes") or 60)
    new_local = local if local is not None else (sched.get("location") or "")
    new_desc = pauta if pauta is not None else (event.description or "")
    new_status = "cancelled" if acao == "cancelar" else ("todo" if event.status == "cancelled" else event.status)

    payload = _http(lambda: ScheduleInput(
        version=meeting.version,
        title=new_title,
        description=new_desc,
        date=new_day,
        time=new_time,
        duration_minutes=new_dur,
        participants=list(sched.get("participants") or []),
        location=new_local,
        assignee_user_id=event.assignee_user_id,
        priority=(event.details or {}).get("priority") or "normal",
        status=new_status if new_status in ("todo", "done", "cancelled") else "todo",
        timezone=meeting.timezone or "America/Sao_Paulo",
        reason=motivo,
    ))
    _http(lambda: planner_hub.reschedule(ctx.db, ctx.user, meeting, payload))

    out = {
        "meeting_id": str(meeting.id),
        "acao": acao,
        "titulo": new_title,
        "dia": new_day.isoformat(),
        "inicio": new_time.strftime("%H:%M") if new_time else None,
        "situacao": "cancelada" if acao == "cancelar" else "remarcada",
        "link": f"/planner?view=reunioes&meeting={meeting.id}",
        "outlook_sincronizado": False,
        "observacao": None,
    }

    link = ctx.db.scalar(select(IntelligenceCalendarLink).where(
        IntelligenceCalendarLink.user_id == ctx.user.id,
        IntelligenceCalendarLink.provider == "microsoft",
        IntelligenceCalendarLink.meeting_id == meeting.id,
    ))
    if link and link.external_event_id and _has_calendar_write(ctx):
        try:
            if acao == "cancelar":
                microsoft.cancel_event(ctx, link.external_event_id, comment=motivo)
                link.sync_status = "cancelled"
            else:
                end_dt = (datetime.combine(new_day, new_time) + timedelta(minutes=new_dur)) if new_time else None
                microsoft.update_event(ctx, microsoft.UpdateEventArgs(
                    evento_id=link.external_event_id,
                    assunto=new_title,
                    dia=new_day if new_time else None,
                    inicio=new_time,
                    fim=end_dt.time() if end_dt else None,
                    local=new_local,
                    descricao=new_desc,
                ))
                link.sync_status = "synced"
            link.last_synced_at = _now()
            link.last_error = ""
            out["outlook_sincronizado"] = True
        except (ToolError, microsoft.MicrosoftError) as exc:
            link.sync_status = "error"
            link.last_error = str(exc)[:500]
            out["observacao"] = f"Atualizada no Planner, mas falhou ao atualizar no Outlook: {exc}"
    return out


def sync_planner_meeting_if_connected(db, settings, user, meeting_id: str | uuid.UUID, *, action: str = "upsert", reason: str = "") -> None:
    """Hook não bloqueante chamado pelas rotas do Planner ao criar/reagendar reuniões."""
    try:
        if not settings.intelligence_enabled:
            return
        ctx = ToolContext(db, SimpleNamespace(user=user), settings)
        if not _has_calendar_write(ctx):
            return
        mid = uuid.UUID(str(meeting_id))
        meeting = db.get(Meeting, mid)
        if meeting is None or meeting.organization_id != user.organization_id:
            return
        event = db.scalar(select(Activity).where(Activity.meeting_id == mid, Activity.proposal_local_id == "meeting-event"))
        if event is None or meeting.meeting_date is None:
            return
        sched = (meeting.metadata_confirmed or {}).get("schedule") or {}
        if not sched.get("time"):
            return  # reunião sem horário marcado não cria evento com horário no Outlook
        start_time = Time.fromisoformat(sched["time"])
        duration = int(sched.get("duration_minutes") or 60)
        end_time = (datetime.combine(meeting.meeting_date, start_time) + timedelta(minutes=duration)).time()

        link = db.scalar(select(IntelligenceCalendarLink).where(
            IntelligenceCalendarLink.user_id == user.id,
            IntelligenceCalendarLink.provider == "microsoft",
            IntelligenceCalendarLink.meeting_id == mid,
        ))
        if event.status == "cancelled" or action == "cancel":
            if link and link.external_event_id and link.sync_status != "cancelled":
                microsoft.cancel_event(ctx, link.external_event_id, comment=reason)
                link.sync_status = "cancelled"
                link.last_synced_at = _now()
                link.last_error = ""
                db.commit()
            return

        if link and link.external_event_id:
            microsoft.update_event(ctx, microsoft.UpdateEventArgs(
                evento_id=link.external_event_id,
                assunto=meeting.title,
                dia=meeting.meeting_date,
                inicio=start_time,
                fim=end_time,
                local=sched.get("location") or "",
                descricao=event.description or "",
            ))
            link.sync_status = "synced"
            link.last_synced_at = _now()
            link.last_error = ""
            db.commit()
            return

        # Cria evento novo no Outlook se ainda não sincronizado.
        emails = [p for p in (sched.get("participants") or []) if isinstance(p, str) and "@" in p]
        ev = microsoft.create_event(ctx, microsoft.CreateEventArgs(
            assunto=meeting.title,
            dia=meeting.meeting_date,
            inicio=start_time,
            fim=end_time,
            participantes=emails[:30],
            local=sched.get("location") or "",
            descricao=event.description or "",
            teams=True,
        ))
        info = {"event_id": ev.get("id") or "", "web_link": ev.get("link") or "", "teams_url": ev.get("teams") or ""}
        _upsert_link(
            db, user, mid, event.id,
            external_event_id=info["event_id"],
            external_web_link=info["web_link"],
            teams_join_url=info["teams_url"],
            sync_status="synced",
            last_synced_at=_now(),
            last_error="",
        )
        _annotate_meeting_outlook(db, mid, event.id, info)
        db.commit()
    except Exception as exc:
        log.warning("Sincronização Planner -> Outlook falhou (meeting=%s): %s", meeting_id, exc)
        try:
            db.rollback()
        except Exception:
            pass


def pull_outlook_changes(ctx: ToolContext) -> dict:
    """Sincroniza alterações e cancelamentos feitos no Outlook para as reuniões vinculadas do Planner."""
    from app.routers.meetings import ScheduleInput

    if not microsoft.configured(ctx.settings) or microsoft.account_for(ctx.db, ctx.user) is None:
        raise ToolError("Conta Microsoft não conectada.")

    links = list(ctx.db.scalars(select(IntelligenceCalendarLink).where(
        IntelligenceCalendarLink.organization_id == ctx.user.organization_id,
        IntelligenceCalendarLink.user_id == ctx.user.id,
        IntelligenceCalendarLink.provider == "microsoft",
        IntelligenceCalendarLink.sync_status == "synced",
        IntelligenceCalendarLink.external_event_id != "",
    )))
    updated, cancelled, unchanged, errors = [], [], 0, []
    for link in links:
        meeting = ctx.db.get(Meeting, link.meeting_id)
        event = ctx.db.scalar(select(Activity).where(Activity.meeting_id == link.meeting_id, Activity.proposal_local_id == "meeting-event"))
        if meeting is None or event is None or event.status == "cancelled":
            continue
        try:
            remote = microsoft.graph(
                ctx, "GET", f"/me/events/{microsoft._gid(link.external_event_id)}",
                params={"$select": "id,subject,start,end,location,isCancelled,webLink"},
                headers={"Prefer": 'outlook.timezone="E. South America Standard Time"'},
            )
            remote_cancelled = bool(remote.get("isCancelled"))
        except ToolError as exc:
            if "Item não encontrado" in str(exc):
                remote, remote_cancelled = {}, True
            else:
                errors.append({"meeting_id": str(meeting.id), "erro": str(exc)})
                continue

        sched = (meeting.metadata_confirmed or {}).get("schedule") or {}
        if remote_cancelled:
            payload = ScheduleInput(
                version=meeting.version,
                title=meeting.title,
                description=event.description or "",
                date=meeting.meeting_date or datetime.now(ZONE).date(),
                time=Time.fromisoformat(sched["time"]) if sched.get("time") else None,
                duration_minutes=sched.get("duration_minutes") or 60,
                participants=list(sched.get("participants") or []),
                location=sched.get("location") or "",
                assignee_user_id=event.assignee_user_id,
                priority=(event.details or {}).get("priority") or "normal",
                status="cancelled",
                timezone=meeting.timezone or "America/Sao_Paulo",
                reason="Reunião cancelada no Outlook",
            )
            planner_hub.reschedule(ctx.db, ctx.user, meeting, payload)
            link.sync_status = "cancelled"
            link.last_synced_at = _now()
            cancelled.append({"meeting_id": str(meeting.id), "titulo": meeting.title, "link": f"/planner?view=reunioes&meeting={meeting.id}"})
            continue

        start_raw = ((remote.get("start") or {}).get("dateTime") or "")[:19]
        end_raw = ((remote.get("end") or {}).get("dateTime") or "")[:19]
        if not start_raw:
            unchanged += 1
            continue
        start_dt = datetime.fromisoformat(start_raw)
        end_dt = datetime.fromisoformat(end_raw) if end_raw else start_dt + timedelta(minutes=60)
        new_day = start_dt.date()
        new_time = start_dt.time().replace(second=0, microsecond=0)
        new_dur = max(5, min(720, int((end_dt - start_dt).total_seconds() // 60) or 60))
        new_title = (remote.get("subject") or meeting.title)[:240]
        new_loc = ((remote.get("location") or {}).get("displayName") or sched.get("location") or "")[:500]

        changed = (
            new_title != meeting.title
            or new_day != meeting.meeting_date
            or new_time.strftime("%H:%M") != (sched.get("time") or "")
            or new_dur != int(sched.get("duration_minutes") or 60)
            or new_loc != (sched.get("location") or "")
        )
        if not changed:
            link.last_synced_at = _now()
            unchanged += 1
            continue

        payload = ScheduleInput(
            version=meeting.version,
            title=new_title,
            description=event.description or "",
            date=new_day,
            time=new_time,
            duration_minutes=new_dur,
            participants=list(sched.get("participants") or []),
            location=new_loc,
            assignee_user_id=event.assignee_user_id,
            priority=(event.details or {}).get("priority") or "normal",
            status="todo" if event.status not in ("todo", "done", "cancelled") else event.status,
            timezone=meeting.timezone or "America/Sao_Paulo",
            reason="Alteração sincronizada do Outlook",
        )
        planner_hub.reschedule(ctx.db, ctx.user, meeting, payload)
        link.last_synced_at = _now()
        updated.append({"meeting_id": str(meeting.id), "titulo": new_title, "dia": new_day.isoformat(),
                        "inicio": new_time.strftime("%H:%M"), "link": f"/planner?view=reunioes&meeting={meeting.id}"})

    ctx.db.flush()
    return {
        "vinculos_verificados": len(links),
        "atualizadas": updated,
        "canceladas": cancelled,
        "sem_alteracao": unchanged,
        "erros": errors,
    }
