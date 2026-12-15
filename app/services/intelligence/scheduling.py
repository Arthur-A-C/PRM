"""Motor centralizado de agenda executiva, preferências e prevenção obrigatória de conflitos.

Usado tanto pelas ferramentas do PRM Intelligence quanto pelas rotas existentes do Planner (``app/routers/meetings.py``),
reaproveitando ``microsoft.py`` e ``calendar_sync.py`` sem reconstruir a integração existente.

Regras:
- Verifica agenda do PRM (reuniões e tarefas com horário), reservas temporárias de concorrência, sala, horário de
  trabalho, almoço, férias/ausências no fuso horário de cada participante e livre/ocupado do Microsoft Graph.
- Nunca assume que um participante está livre quando sua agenda não pôde ser consultada: devolve em ``agendas_nao_verificadas``.
- Nunca expõe títulos/assuntos privados de compromissos de colegas (apenas estado livre/ocupado).
"""
from __future__ import annotations

import calendar
import re
import uuid
from datetime import date as Day, datetime, time as Time, timedelta, timezone
from types import SimpleNamespace
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import inspect, select

from app.models import User
from app.models.intelligence import IntelligenceScheduleHold, IntelligenceUserPreference
from app.models.meetings import Activity
from app.services.intelligence import dates as intel_dates, microsoft
from app.services.intelligence.dates import format_date_pt as scheduling_format_date, weekday_pt as scheduling_weekday
from app.services.intelligence.tools import Args, Tool, ToolContext, ToolError, ZONE

HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

DEFAULT_PREFS = {
    "work_start": "08:00",
    "work_end": "18:00",
    "work_days": [0, 1, 2, 3, 4],
    "lunch_start": "12:00",
    "lunch_end": "13:00",
    "buffer_minutes": 0,
    "min_meeting_start": None,
    "avoid_friday_afternoon": False,
    "preferred_supplier_period": "",
    "meeting_reminder_minutes": 30,
    "timezone": "America/Sao_Paulo",
    "unavailable_blocks": [],
    "proactive_enabled": True,
    "quiet_hours_start": "19:00",
    "quiet_hours_end": "08:00",
    "max_daily_proactive": 20,
    "digest_enabled": True,
    "muted_event_types": [],
    "outlook_monitoring_enabled": True,
    "unanswered_followup_days": 4,
    "daily_briefing_hour": "08:30",
}


def _now():
    return datetime.now(timezone.utc)


def _aware(value, default_tz=timezone.utc):
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=default_tz)


def _time_of(hhmm: str | None) -> Time | None:
    if not hhmm:
        return None
    return Time.fromisoformat(hhmm)


def _valid_hhmm(val: str | None, field: str) -> str | None:
    if val is None or val == "":
        return None if val is None else ""
    if not HHMM_RE.fullmatch(val.strip()):
        raise ToolError(f"Horário inválido em '{field}': use HH:MM (ex.: 09:00).")
    return val.strip()


def _prefs_table(db) -> bool:
    return inspect(db.connection()).has_table("intelligence_user_preferences")


def _holds_table(db) -> bool:
    return inspect(db.connection()).has_table("intelligence_schedule_holds")


def get_or_default_preferences(db, user) -> dict:
    if not _prefs_table(db):
        return dict(DEFAULT_PREFS)
    row = db.scalar(select(IntelligenceUserPreference).where(IntelligenceUserPreference.user_id == user.id))
    if row is None:
        return dict(DEFAULT_PREFS)
    return {
        "work_start": row.work_start,
        "work_end": row.work_end,
        "work_days": list(row.work_days or [0, 1, 2, 3, 4]),
        "lunch_start": row.lunch_start,
        "lunch_end": row.lunch_end,
        "buffer_minutes": row.buffer_minutes,
        "min_meeting_start": row.min_meeting_start,
        "avoid_friday_afternoon": row.avoid_friday_afternoon,
        "preferred_supplier_period": row.preferred_supplier_period,
        "meeting_reminder_minutes": row.meeting_reminder_minutes,
        "timezone": row.timezone or "America/Sao_Paulo",
        "unavailable_blocks": list(row.unavailable_blocks or []),
        "proactive_enabled": row.proactive_enabled,
        "quiet_hours_start": row.quiet_hours_start,
        "quiet_hours_end": row.quiet_hours_end,
        "max_daily_proactive": row.max_daily_proactive,
        "digest_enabled": row.digest_enabled,
        "muted_event_types": list(row.muted_event_types or []),
        "outlook_monitoring_enabled": getattr(row, "outlook_monitoring_enabled", True),
        "unanswered_followup_days": getattr(row, "unanswered_followup_days", 4),
        "daily_briefing_hour": getattr(row, "daily_briefing_hour", "08:30"),
    }


def _ensure_pref_row(db, user) -> IntelligenceUserPreference:
    row = db.scalar(select(IntelligenceUserPreference).where(IntelligenceUserPreference.user_id == user.id))
    if row is None:
        row = IntelligenceUserPreference(
            organization_id=user.organization_id,
            user_id=user.id,
            work_days=list(DEFAULT_PREFS["work_days"]),
            unavailable_blocks=[],
            muted_event_types=[],
        )
        db.add(row)
        db.flush()
    return row


def update_preferences(db, user, **fields) -> dict:
    row = _ensure_pref_row(db, user)
    for k in ("work_start", "work_end", "lunch_start", "lunch_end", "quiet_hours_start", "quiet_hours_end", "daily_briefing_hour"):
        if k in fields and fields[k] is not None:
            setattr(row, k, _valid_hhmm(fields[k], k))
    if "min_meeting_start" in fields:
        val = fields["min_meeting_start"]
        row.min_meeting_start = _valid_hhmm(val, "min_meeting_start") if val else None
    if "timezone" in fields and fields["timezone"]:
        try:
            ZoneInfo(fields["timezone"])
        except Exception as exc:
            raise ToolError(f"Fuso horário inválido: {fields['timezone']}") from exc
        row.timezone = fields["timezone"]
    if "work_days" in fields and fields["work_days"] is not None:
        days = sorted({int(d) for d in fields["work_days"] if 0 <= int(d) <= 6})
        if not days:
            raise ToolError("Informe ao menos um dia útil (0=segunda .. 6=domingo).")
        row.work_days = days
    for k in ("buffer_minutes", "meeting_reminder_minutes", "max_daily_proactive", "unanswered_followup_days",
              "avoid_friday_afternoon", "preferred_supplier_period", "proactive_enabled", "digest_enabled",
              "outlook_monitoring_enabled"):
        if k in fields and fields[k] is not None:
            setattr(row, k, fields[k])
    if "muted_event_types" in fields and fields["muted_event_types"] is not None:
        row.muted_event_types = list(dict.fromkeys(str(x).strip() for x in fields["muted_event_types"] if str(x).strip()))
    db.flush()
    return get_or_default_preferences(db, user)


def add_unavailable_block(db, user, *, start_date: Day, end_date: Day, kind: str, label: str = "") -> dict:
    if end_date < start_date:
        raise ToolError("A data final da ausência é anterior à data inicial.")
    row = _ensure_pref_row(db, user)
    blocks = [b for b in (row.unavailable_blocks or []) if isinstance(b, dict)]
    blocks.append({
        "id": uuid.uuid4().hex[:12],
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "kind": kind,
        "label": (label or kind)[:160],
    })
    row.unavailable_blocks = blocks[-50:]
    db.flush()
    return get_or_default_preferences(db, user)


def expand_recurrence(start_day: Day, recurrence: str | None, occurrences: int = 1) -> list[Day]:
    if not recurrence or recurrence == "unica" or occurrences <= 1:
        return [start_day]
    count = max(1, min(int(occurrences), 12))
    days = [start_day]
    for idx in range(1, count):
        if recurrence == "semanal":
            days.append(start_day + timedelta(days=7 * idx))
        elif recurrence == "quinzenal":
            days.append(start_day + timedelta(days=14 * idx))
        elif recurrence == "mensal":
            m0 = (start_day.month - 1) + idx
            y = start_day.year + m0 // 12
            m = (m0 % 12) + 1
            d = min(start_day.day, calendar.monthrange(y, m)[1])
            days.append(Day(y, m, d))
    return days


# ------------------------------------------------------------------------------------------------ verificação de conflitos

def _activity_window_utc(act: Activity) -> tuple[datetime, datetime] | None:
    tz = ZoneInfo(act.timezone or "America/Sao_Paulo")
    if act.due_at:
        s = _aware(act.due_at, tz).astimezone(timezone.utc)
        e = _aware(act.end_at, tz).astimezone(timezone.utc) if act.end_at else (s + timedelta(minutes=60))
        return s, e
    return None


def _graph_busy_for_window(db, settings, requester, emails: list[str], start_utc: datetime, end_utc: datetime) -> tuple[dict[str, list[tuple[datetime, datetime]]], dict[str, str]]:
    """Consulta apenas livre/ocupado no Graph (`getSchedule`). Retorna ``(ocupados_por_email, nao_verificados)``."""
    busy_map: dict[str, list[tuple[datetime, datetime]]] = {}
    unverified: dict[str, str] = {}
    clean = list(dict.fromkeys(e.strip().lower() for e in emails if e and "@" in e))
    if not clean:
        return busy_map, unverified
    if not (microsoft.configured(settings) and microsoft.account_for(db, requester)):
        for e in clean:
            unverified[e] = "Conta Microsoft não conectada para consultar Outlook."
        return busy_map, unverified

    # Alinha ao passo de 15 minutos em UTC para que availabilityView cubra exatamente os slots.
    q_start = start_utc.replace(minute=(start_utc.minute // 15) * 15, second=0, microsecond=0)
    rem = end_utc.minute % 15
    q_end = end_utc.replace(second=0, microsecond=0) + timedelta(minutes=(15 - rem) if rem else 0)
    if q_end <= q_start:
        q_end = q_start + timedelta(minutes=15)

    ctx = ToolContext(db, SimpleNamespace(user=requester), settings)
    try:
        data = microsoft.graph(
            ctx, "POST", "/me/calendar/getSchedule",
            body={
                "schedules": clean[:20],
                "startTime": {"dateTime": q_start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
                "endTime": {"dateTime": q_end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
                "availabilityViewInterval": 15,
            },
            headers={"Prefer": 'outlook.timezone="UTC"'},
        )
    except (ToolError, microsoft.MicrosoftError) as exc:
        for e in clean:
            unverified[e] = str(exc)
        return busy_map, unverified

    returned = {}
    for entry in data.get("value", []):
        sid = (entry.get("scheduleId") or "").strip().lower()
        returned[sid] = entry

    for e in clean:
        entry = returned.get(e)
        if not entry:
            unverified[e] = "Agenda não retornada pelo Microsoft Graph."
            continue
        view = entry.get("availabilityView") or ""
        err = (entry.get("error") or {}).get("message")
        if err or not view:
            unverified[e] = err or "Agenda externa/pessoal indisponível para leitura."
            continue
        slots = []
        for idx, mark in enumerate(view):
            if mark != "0":
                s = q_start + timedelta(minutes=15 * idx)
                slots.append((s, s + timedelta(minutes=15)))
        busy_map[e] = slots
    return busy_map, unverified


def check_availability(
    db,
    settings,
    requester,
    *,
    participant_user_ids: list[uuid.UUID] = (),
    external_emails: list[str] = (),
    start_dt: datetime,
    end_dt: datetime,
    room_name: str = "",
    ignore_meeting_id: uuid.UUID | None = None,
    ignore_action_id: uuid.UUID | None = None,
    is_supplier_meeting: bool = False,
    check_graph: bool = True,
    _preloaded_graph: tuple[dict, dict] | None = None,
) -> dict:
    """Validação central de disponibilidade, políticas individuais, sala, holds de concorrência e Outlook."""
    start_utc = _aware(start_dt, ZONE).astimezone(timezone.utc)
    end_utc = _aware(end_dt, ZONE).astimezone(timezone.utc)
    if end_utc <= start_utc:
        raise ToolError("O término da reunião deve ser posterior ao início.")

    user_ids = list(dict.fromkeys([requester.id, *(participant_user_ids or [])]))
    users = list(db.scalars(select(User).where(
        User.organization_id == requester.organization_id,
        User.active.is_(True),
        User.id.in_(user_ids),
    )))
    user_map = {u.id: u for u in users}
    missing = [str(uid) for uid in user_ids if uid not in user_map]
    if missing:
        raise ToolError("Participante interno não encontrado ou inativo nesta organização.")

    conflicts, warnings, unverified = [], [], []
    internal_emails = [u.email for u in users if u.email]
    all_emails = list(dict.fromkeys([*internal_emails, *(external_emails or [])]))

    # Carrega atividades do PRM na janela com margem máxima de buffer (2h)
    has_activities = inspect(db.connection()).has_table("activities")
    prm_activities = []
    if has_activities:
        margin_s, margin_e = start_utc - timedelta(hours=2), end_utc + timedelta(hours=2)
        for act in db.scalars(select(Activity).where(
            Activity.organization_id == requester.organization_id,
            Activity.status.not_in(("done", "cancelled")),
            Activity.due_at.is_not(None),
            Activity.due_at < margin_e,
        )):
            if ignore_meeting_id and act.meeting_id == ignore_meeting_id:
                continue
            win = _activity_window_utc(act)
            if win and win[0] < margin_e and win[1] > margin_s:
                prm_activities.append((act, win[0], win[1]))

    active_holds = []
    if _holds_table(db):
        now = _now()
        for hold in db.scalars(select(IntelligenceScheduleHold).where(
            IntelligenceScheduleHold.organization_id == requester.organization_id,
            IntelligenceScheduleHold.status == "active",
            IntelligenceScheduleHold.expires_at > now,
        )):
            if ignore_action_id and hold.action_id == ignore_action_id:
                continue
            active_holds.append(hold)

    # 1. Regras individuais + PRM + holds para cada participante interno
    for u in users:
        prefs = get_or_default_preferences(db, u)
        tz = ZoneInfo(prefs["timezone"])
        ls = start_utc.astimezone(tz)
        le = end_utc.astimezone(tz)
        who = u.name if u.id != requester.id else f"{u.name} (você)"

        if ls.weekday() not in prefs["work_days"]:
            conflicts.append({"tipo": "fora_expediente", "pessoa": who, "detalhe": "Dia fora da jornada de trabalho configurada."})
        elif ls.date() != le.date():
            conflicts.append({"tipo": "fora_expediente", "pessoa": who, "detalhe": "Reunião cruza a virada do dia."})
        else:
            ws = _time_of(prefs["work_start"]) or Time(8, 0)
            min_s = _time_of(prefs.get("min_meeting_start"))
            effective_start = max(ws, min_s) if min_s else ws
            we = _time_of(prefs["work_end"]) or Time(18, 0)
            if ls.time() < effective_start or le.time() > we:
                conflicts.append({
                    "tipo": "fora_expediente",
                    "pessoa": who,
                    "detalhe": f"Fora da janela permitida ({effective_start.strftime('%H:%M')}–{we.strftime('%H:%M')} em {prefs['timezone']}).",
                })
            l_start, l_end = _time_of(prefs.get("lunch_start")), _time_of(prefs.get("lunch_end"))
            if l_start and l_end and ls.time() < l_end and le.time() > l_start:
                conflicts.append({
                    "tipo": "horario_almoco",
                    "pessoa": who,
                    "detalhe": f"Conflita com horário de almoço ({l_start.strftime('%H:%M')}–{l_end.strftime('%H:%M')}).",
                })

        day_iso = ls.date().isoformat()
        for blk in prefs.get("unavailable_blocks") or []:
            if blk.get("start_date") and blk.get("end_date") and blk["start_date"] <= day_iso <= blk["end_date"]:
                label = blk.get("label") if u.id == requester.id else "Férias/ausência registrada"
                conflicts.append({"tipo": "ausencia_ou_ferias", "pessoa": who, "detalhe": label})
                break

        if prefs.get("avoid_friday_afternoon") and ls.weekday() == 4 and ls.hour >= 12:
            warnings.append({"tipo": "preferencia_sexta_tarde", "pessoa": who, "detalhe": "Preferência configurada para evitar reuniões na sexta à tarde."})
        if is_supplier_meeting and prefs.get("preferred_supplier_period"):
            pref_p = prefs["preferred_supplier_period"]
            if (pref_p == "tarde" and ls.hour < 12) or (pref_p == "manha" and ls.hour >= 12):
                warnings.append({"tipo": "preferencia_periodo_fornecedor", "pessoa": who, "detalhe": f"Prefere reuniões com fornecedores no período da {pref_p}."})

        buf = timedelta(minutes=int(prefs.get("buffer_minutes") or 0))
        w_start, w_end = start_utc - buf, end_utc + buf
        for act, a_s, a_e in prm_activities:
            sched_names = [str(p).casefold() for p in ((act.details or {}).get("schedule") or {}).get("participants") or []]
            involved = (act.assignee_user_id == u.id) or (u.name.casefold() in sched_names) or (u.email and u.email.casefold() in sched_names)
            if involved and a_s < w_end and a_e > w_start:
                conflicts.append({
                    "tipo": "ocupado_prm",
                    "pessoa": who,
                    "detalhe": "Ocupado no PRM no horário (considerando intervalo de descanso)." if buf else "Ocupado no PRM no horário solicitado.",
                })
                break

        for hold in active_holds:
            hs, he = _aware(hold.start_at), _aware(hold.end_at)
            if hold.participant_user_id == u.id and hs < w_end and he > w_start:
                conflicts.append({"tipo": "reserva_simultanea", "pessoa": who, "detalhe": "Horário temporariamente reservado por outro agendamento em andamento."})
                break

    # 2. Conflito de sala
    room_key = (room_name or "").strip().casefold()
    if room_key:
        for act, a_s, a_e in prm_activities:
            loc = (((act.details or {}).get("schedule") or {}).get("location") or "").strip().casefold()
            if act.kind == "event" and loc == room_key and a_s < end_utc and a_e > start_utc:
                conflicts.append({"tipo": "sala_ocupada", "pessoa": room_name, "detalhe": f"A sala “{room_name}” já está reservada no PRM neste horário."})
                break
        for hold in active_holds:
            hs, he = _aware(hold.start_at), _aware(hold.end_at)
            if (hold.room_name or "").strip().casefold() == room_key and hs < end_utc and he > start_utc:
                conflicts.append({"tipo": "sala_reservada", "pessoa": room_name, "detalhe": f"A sala “{room_name}” está em reserva simultânea."})
                break

    # 3. Microsoft Graph livre/ocupado
    if check_graph and all_emails:
        max_buf = max((int(get_or_default_preferences(db, u).get("buffer_minutes") or 0) for u in users), default=0)
        if _preloaded_graph is not None:
            busy_map, unv_map = _preloaded_graph
        else:
            busy_map, unv_map = _graph_busy_for_window(
                db, settings, requester, all_emails,
                start_utc - timedelta(minutes=max_buf),
                end_utc + timedelta(minutes=max_buf),
            )
        email_to_label = {u.email.lower(): (u.name if u.id != requester.id else f"{u.name} (você)") for u in users if u.email}
        for ext in external_emails or []:
            email_to_label.setdefault(ext.strip().lower(), ext.strip())
        for em, reason in unv_map.items():
            unverified.append({"email": em, "pessoa": email_to_label.get(em, em), "motivo": reason})
        for em, slots in busy_map.items():
            u_match = next((u for u in users if u.email and u.email.lower() == em), None)
            buf = timedelta(minutes=int(get_or_default_preferences(db, u_match).get("buffer_minutes") or 0)) if u_match else timedelta(0)
            ws, we = start_utc - buf, end_utc + buf
            if any(bs < we and be > ws for bs, be in slots):
                conflicts.append({"tipo": "ocupado_outlook", "pessoa": email_to_label.get(em, em), "detalhe": "Horário ocupado no calendário do Outlook."})

    return {
        "disponivel_para_todos": len(conflicts) == 0,
        "todas_agendas_verificadas": len(unverified) == 0,
        "conflitos": conflicts,
        "avisos": warnings,
        "agendas_nao_verificadas": unverified,
    }


def find_common_slots(
    db,
    settings,
    requester,
    *,
    participant_user_ids: list[uuid.UUID] = (),
    external_emails: list[str] = (),
    start_day: Day,
    end_day: Day | None = None,
    duration_minutes: int = 60,
    room_name: str = "",
    is_supplier_meeting: bool = False,
    limit: int = 6,
) -> dict:
    """Encontra horários livres em comum respeitando expediente, almoço, férias, buffer, PRM e Outlook."""
    end_day = end_day or (start_day + timedelta(days=4))
    if (end_day - start_day).days > 14:
        end_day = start_day + timedelta(days=14)
    user_ids = list(dict.fromkeys([requester.id, *(participant_user_ids or [])]))
    users = list(db.scalars(select(User).where(
        User.organization_id == requester.organization_id, User.active.is_(True), User.id.in_(user_ids)
    )))
    all_emails = list(dict.fromkeys([*(u.email for u in users if u.email), *(external_emails or [])]))

    slots, unverified_once = [], []
    day = start_day
    while day <= end_day and len(slots) < limit:
        day_start_utc = datetime.combine(day, Time(6, 0), ZONE).astimezone(timezone.utc)
        day_end_utc = datetime.combine(day, Time(21, 0), ZONE).astimezone(timezone.utc)
        preloaded = _graph_busy_for_window(db, settings, requester, all_emails, day_start_utc, day_end_utc)
        if not unverified_once and preloaded[1]:
            unverified_once = [{"email": em, "motivo": m} for em, m in preloaded[1].items()]
        cur = datetime.combine(day, Time(8, 0), ZONE)
        day_limit = datetime.combine(day, Time(19, 0), ZONE)
        while cur + timedelta(minutes=duration_minutes) <= day_limit:
            res = check_availability(
                db, settings, requester,
                participant_user_ids=participant_user_ids,
                external_emails=external_emails,
                start_dt=cur,
                end_dt=cur + timedelta(minutes=duration_minutes),
                room_name=room_name,
                is_supplier_meeting=is_supplier_meeting,
                check_graph=True,
                _preloaded_graph=preloaded,
            )
            if res["disponivel_para_todos"]:
                slots.append({
                    "dia": day.isoformat(),
                    "dia_semana": scheduling_weekday(day),
                    "data_formatada": scheduling_format_date(day),
                    "inicio": cur.strftime("%H:%M"),
                    "fim": (cur + timedelta(minutes=duration_minutes)).strftime("%H:%M"),
                    "avisos": [w["detalhe"] for w in res["avisos"]],
                })
                if len(slots) >= limit:
                    break
            cur += timedelta(minutes=30)
        day += timedelta(days=1)

    tz_name = get_or_default_preferences(db, requester).get("timezone") or "America/Sao_Paulo"
    return {"fuso_horario": tz_name, "horarios_sugeridos": slots, "agendas_nao_verificadas": unverified_once}


# ------------------------------------------------------------------------------------------------ concorrência (holds)

def acquire_hold(
    db,
    user,
    *,
    participant_user_ids: list[uuid.UUID],
    room_name: str,
    start_dt: datetime,
    end_dt: datetime,
    action_id: uuid.UUID,
    idempotency_key: str,
    ttl_minutes: int = 15,
) -> None:
    if not _holds_table(db):
        return
    start_utc = _aware(start_dt, ZONE).astimezone(timezone.utc)
    end_utc = _aware(end_dt, ZONE).astimezone(timezone.utc)
    uids = sorted({user.id, *(participant_user_ids or [])}, key=lambda x: str(x))
    # Trava determinística nas linhas dos usuários participantes evita corrida simultânea
    list(db.scalars(select(User).where(User.id.in_(uids)).order_by(User.id).with_for_update()))
    now = _now()
    existing_same = db.scalars(select(IntelligenceScheduleHold).where(
        IntelligenceScheduleHold.action_id == action_id,
        IntelligenceScheduleHold.status == "active",
    )).all()
    if existing_same:
        return
    # Verifica conflito contra holds ativos de outras ações
    for hold in db.scalars(select(IntelligenceScheduleHold).where(
        IntelligenceScheduleHold.organization_id == user.organization_id,
        IntelligenceScheduleHold.status == "active",
        IntelligenceScheduleHold.expires_at > now,
    )):
        hs, he = _aware(hold.start_at), _aware(hold.end_at)
        if not (hs < end_utc and he > start_utc):
            continue
        if hold.participant_user_id in uids:
            raise ToolError("Conflito simultâneo: este horário acabou de ser reservado por outro agendamento.")
        if room_name.strip() and (hold.room_name or "").strip().casefold() == room_name.strip().casefold():
            raise ToolError(f"Conflito simultâneo: a sala “{room_name}” acabou de ser reservada.")
    exp = now + timedelta(minutes=ttl_minutes)
    for uid in uids:
        db.add(IntelligenceScheduleHold(
            organization_id=user.organization_id,
            creator_user_id=user.id,
            participant_user_id=uid,
            room_name="",
            start_at=start_utc,
            end_at=end_utc,
            action_id=action_id,
            idempotency_key=f"{idempotency_key}:{uid}",
            status="active",
            expires_at=exp,
        ))
    if room_name.strip():
        db.add(IntelligenceScheduleHold(
            organization_id=user.organization_id,
            creator_user_id=user.id,
            participant_user_id=None,
            room_name=room_name.strip()[:120],
            start_at=start_utc,
            end_at=end_utc,
            action_id=action_id,
            idempotency_key=f"{idempotency_key}:room",
            status="active",
            expires_at=exp,
        ))
    db.flush()


def finish_hold(db, action_id: uuid.UUID, new_status: str) -> None:
    if not _holds_table(db):
        return
    for hold in db.scalars(select(IntelligenceScheduleHold).where(
        IntelligenceScheduleHold.action_id == action_id,
        IntelligenceScheduleHold.status == "active",
    )):
        hold.status = new_status
    db.flush()


# ------------------------------------------------------------------------------------------------ hook das rotas do Planner

def check_planner_meeting_conflicts(db, settings, user, payload, *, ignore_meeting_id: uuid.UUID | None = None) -> None:
    """Chamado por `POST /api/v1/planner/items` e `PATCH /meetings/{id}/schedule` quando há horário definido."""
    from fastapi import HTTPException
    if not getattr(payload, "time", None) or getattr(payload, "allow_conflict", False):
        return
    tz = ZoneInfo(getattr(payload, "timezone", "America/Sao_Paulo") or "America/Sao_Paulo")
    start_dt = datetime.combine(payload.date, payload.time, tz)
    dur = int(getattr(payload, "duration_minutes", None) or 60)
    end_dt = start_dt + timedelta(minutes=dur)
    ext_emails = [p for p in (getattr(payload, "participants", None) or []) if isinstance(p, str) and "@" in p]
    assignee = getattr(payload, "assignee_user_id", None)
    p_ids = [assignee] if assignee else []
    res = check_availability(
        db, settings, user,
        participant_user_ids=p_ids,
        external_emails=ext_emails,
        start_dt=start_dt,
        end_dt=end_dt,
        room_name=getattr(payload, "location", "") or "",
        ignore_meeting_id=ignore_meeting_id,
        check_graph=bool(settings and getattr(settings, "intelligence_enabled", False)),
    )
    if not res["disponivel_para_todos"]:
        sug = find_common_slots(
            db, settings, user,
            participant_user_ids=p_ids,
            external_emails=ext_emails,
            start_day=payload.date,
            end_day=payload.date + timedelta(days=3),
            duration_minutes=dur,
            room_name=getattr(payload, "location", "") or "",
            limit=4,
        )
        summary = "; ".join(f"{c['pessoa']}: {c['detalhe']}" for c in res["conflitos"][:3])
        raise HTTPException(409, {
            "code": "schedule_conflict",
            "message": f"Conflito de agenda detectado: {summary}",
            "conflicts": res["conflitos"],
            "suggestions": sug["horarios_sugeridos"],
        })


# ------------------------------------------------------------------------------------------------ ferramentas da IA

class VerifyAvailabilityArgs(Args):
    dia: Day
    inicio: Time
    duracao_minutos: int = Field(default=60, ge=15, le=480)
    funcionarios_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    participantes_externos: list[str] = Field(default_factory=list, max_length=20)
    sala: str = Field(default="", max_length=120)
    reuniao_fornecedor: bool = False


def verify_availability_tool(ctx, args: VerifyAvailabilityArgs):
    tz = intel_dates.user_zone(ctx.db, ctx.user)
    start_dt = datetime.combine(args.dia, args.inicio, tz)
    end_dt = start_dt + timedelta(minutes=args.duracao_minutos)
    res = check_availability(
        ctx.db, ctx.settings, ctx.user,
        participant_user_ids=args.funcionarios_ids,
        external_emails=args.participantes_externos,
        start_dt=start_dt, end_dt=end_dt, room_name=args.sala,
        is_supplier_meeting=args.reuniao_fornecedor,
    )
    res["dia"] = args.dia.isoformat()
    res["dia_semana"] = scheduling_weekday(args.dia)
    res["data_formatada"] = scheduling_format_date(args.dia)
    res["fuso_horario"] = intel_dates.user_timezone_name(ctx.db, ctx.user)
    if not res["disponivel_para_todos"]:
        sug = find_common_slots(
            ctx.db, ctx.settings, ctx.user,
            participant_user_ids=args.funcionarios_ids,
            external_emails=args.participantes_externos,
            start_day=args.dia, end_day=args.dia + timedelta(days=4),
            duration_minutes=args.duracao_minutos, room_name=args.sala,
            is_supplier_meeting=args.reuniao_fornecedor,
        )
        res["horarios_sugeridos"] = sug["horarios_sugeridos"]
    return res


class SuggestSlotsArgs(Args):
    de: Day
    ate: Day | None = None
    duracao_minutos: int = Field(default=60, ge=15, le=480)
    funcionarios_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    participantes_externos: list[str] = Field(default_factory=list, max_length=20)
    sala: str = Field(default="", max_length=120)
    reuniao_fornecedor: bool = False


def suggest_slots_tool(ctx, args: SuggestSlotsArgs):
    return find_common_slots(
        ctx.db, ctx.settings, ctx.user,
        participant_user_ids=args.funcionarios_ids,
        external_emails=args.participantes_externos,
        start_day=args.de, end_day=args.ate,
        duration_minutes=args.duracao_minutos, room_name=args.sala,
        is_supplier_meeting=args.reuniao_fornecedor,
    )


class UpdateSchedulePrefsArgs(Args):
    inicio_expediente: str | None = Field(default=None, description="HH:MM (ex.: 08:00)")
    fim_expediente: str | None = Field(default=None, description="HH:MM (ex.: 18:00)")
    horario_minimo_reuniao: str | None = Field(default=None, description="Ex.: 09:00 ou vazio para limpar.")
    almoco_inicio: str | None = None
    almoco_fim: str | None = None
    intervalo_entre_reunioes_min: int | None = Field(default=None, ge=0, le=120)
    evitar_sexta_tarde: bool | None = None
    periodo_preferido_fornecedores: Literal["", "manha", "tarde"] | None = None
    lembrete_minutos: int | None = Field(default=None, ge=5, le=240)
    fuso_horario: str | None = Field(default=None, max_length=64)
    proativo_ativo: bool | None = None
    monitorar_outlook: bool | None = None
    dias_sem_resposta_email: int | None = Field(default=None, ge=1, le=30)
    horario_resumo_diario: str | None = None


def update_schedule_prefs_tool(ctx, args: UpdateSchedulePrefsArgs):
    mapping = {
        "inicio_expediente": "work_start", "fim_expediente": "work_end",
        "horario_minimo_reuniao": "min_meeting_start", "almoco_inicio": "lunch_start",
        "almoco_fim": "lunch_end", "intervalo_entre_reunioes_min": "buffer_minutes",
        "evitar_sexta_tarde": "avoid_friday_afternoon",
        "periodo_preferido_fornecedores": "preferred_supplier_period",
        "lembrete_minutos": "meeting_reminder_minutes", "fuso_horario": "timezone",
        "proativo_ativo": "proactive_enabled", "monitorar_outlook": "outlook_monitoring_enabled",
        "dias_sem_resposta_email": "unanswered_followup_days", "horario_resumo_diario": "daily_briefing_hour",
    }
    sent = {en: getattr(args, pt) for pt, en in mapping.items() if pt in args.model_fields_set}
    prefs = update_preferences(ctx.db, ctx.user, **sent)
    ctx.db.commit()
    return {"preferencias": prefs}


def get_schedule_prefs_tool(ctx, args: Args):
    return {"preferencias": get_or_default_preferences(ctx.db, ctx.user)}


class EmptyPrefsArgs(Args):
    pass


class UnavailableBlockArgs(Args):
    inicio: Day
    fim: Day
    tipo: Literal["ferias", "ausencia", "feriado", "bloqueio"] = "ausencia"
    descricao: str = Field(default="", max_length=160)


def add_unavailable_tool(ctx, args: UnavailableBlockArgs):
    prefs = add_unavailable_block(ctx.db, ctx.user, start_date=args.inicio, end_date=args.fim, kind=args.tipo, label=args.descricao)
    ctx.db.commit()
    return {"indisponibilidades": prefs["unavailable_blocks"]}


def scheduling_tools() -> list[Tool]:
    return [
        Tool("verificar_disponibilidade", "Verifica disponibilidade completa (PRM, reservas simultâneas, sala, expediente, almoço, "
             "férias/ausências e Outlook via Microsoft Graph) antes de marcar qualquer reunião. Sugere horários alternativos se houver conflito.",
             VerifyAvailabilityArgs, "read", verify_availability_tool, "Verificando agendas e conflitos"),
        Tool("sugerir_horarios_reuniao", "Procura horários livres em comum para todos os participantes dentro de um intervalo de dias.",
             SuggestSlotsArgs, "read", suggest_slots_tool, "Buscando horários livres em comum"),
        Tool("consultar_preferencias_agenda", "Consulta as preferências individuais de agenda, expediente, almoço e lembretes do funcionário.",
             EmptyPrefsArgs, "read", get_schedule_prefs_tool, "Consultando preferências de agenda"),
        Tool("configurar_preferencias_agenda", "Configura preferências individuais de agendamento do próprio funcionário (ex.: não marcar antes "
             "das 9h, intervalo de 15 min, evitar sexta à tarde, lembrete de 30 min).",
             UpdateSchedulePrefsArgs, "memory", update_schedule_prefs_tool, "Salvando preferências de agenda"),
        Tool("registrar_ausencia_agenda", "Registra férias, ausência, feriado ou bloqueio na agenda individual do funcionário.",
             UnavailableBlockArgs, "memory", add_unavailable_tool, "Registrando indisponibilidade"),
    ]
