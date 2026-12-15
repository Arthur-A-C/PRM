"""Central de notificações: leitura, por destinatário, dos avisos que o PRM já registra (Meus alertas).

- Fonte única: `activity_alerts`. Tarefas, cards, reuniões e follow-ups automáticos recebem avisos por
  `meeting_activities.sync_alerts`; tarefas internas de fornecedor, por `sync_task_alerts` (aqui).
- O polling só lê. Nunca cria avisos nem roda o motor de follow-ups; quem gera é a ação na tela ou o worker de alertas.
- Uma entrada por item (atividade ou tarefa): o aviso pendente mais relevante representa o item.
- Lido não é concluído: `read_at` só muda a marcação; a condição continua até ser resolvida no próprio item.
- Cada consulta filtra organização, destinatário atual (responsável) e o que a pessoa pode abrir.
"""
import hashlib
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import func, inspect, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.models import User
from app.models.meetings import Activity, ActivityAlert, ActivityAudit
from app.models.suppliers import Supplier, SupplierTask
from app.services.access import MANAGERS
from app.services.meeting_activities import aware, operational_activity

ZONE = ZoneInfo("America/Sao_Paulo")
HIDDEN = ("no_deadline",)                       # continua em Meus alertas; no sino seria ruído
EVENT_HIDDEN = frozenset({"overdue", "soon"})   # reunião que passou não está "vencida"; "agendada" já avisou
SELF_KINDS = frozenset({"assigned", "rescheduled", "review"})  # ação da própria pessoa não vira notificação
QUIET_KINDS = frozenset({"soon"})               # aparecem no sino, sem aviso flutuante
RANK = {k: i for i, k in enumerate(["starts_soon", "overdue", "cancelled", "review", "today", "rescheduled", "assigned", "soon"])}
PENDING_LIMIT, HISTORY_LIMIT, MAX_ITEMS = 500, 150, 100

SUPPLIER_HEADLINES = {
    "supplier_hot_no_next": ("Fornecedor quente precisa de atenção", "star"),
    "supplier_inactive": ("Fornecedor sem interação", "users"),
    "supplier_waiting_reply": ("Aguardando retorno do fornecedor", "users"),
    "supplier_missing_registration": ("Ficha cadastral pendente", "file"),
    "supplier_document_expiring": ("Documento do fornecedor vencendo", "file"),
    "supplier_next_action": ("Próxima ação do fornecedor", "clock"),
    "supplier_stalled_negotiation": ("Negociação parada precisa de atenção", "users"),
}
ACTIVITY_HEADLINES = {
    "meeting": {"assigned": "Reunião agendada", "rescheduled": "Reunião reagendada", "today": "Reunião hoje",
                "starts_soon": "Sua reunião começa em breve", "cancelled": "Reunião cancelada"},
    "card": {"review": "Card aguardando sua revisão", "assigned": "Nova atividade atribuída a você", "rescheduled": "Prazo de atividade alterado",
             "today": "Atividade vence hoje", "soon": "Atividade com prazo próximo", "overdue": "Atividade vencida"},
    "task": {"assigned": "Nova tarefa atribuída a você", "rescheduled": "Prazo de tarefa alterado", "today": "Tarefa vence hoje",
             "soon": "Tarefa com prazo próximo", "overdue": "Tarefa vencida", "review": "Card aguardando sua revisão"},
    "followup": {"assigned": "Follow-up atribuído a você", "rescheduled": "Prazo de follow-up alterado", "today": "Follow-up vence hoje",
                 "soon": "Follow-up com prazo próximo", "overdue": "Follow-up de fornecedor pendente"},
}
ICONS = {"meeting": "calendar", "card": "cards", "task": "list", "followup": "users"}
LABELS = {"assigned": "Atribuição", "rescheduled": "Alteração", "today": "Hoje", "soon": "Prazo próximo", "overdue": "Vencido",
          "review": "Revisão", "starts_soon": "Em 15 min", "cancelled": "Cancelada"}


# ------------------------------------------------------------------------------------------- tarefas de fornecedor

def local_today(now):
    return now.astimezone(ZONE).date()


def task_due(task):
    try:
        return date.fromisoformat((task.data or {}).get("due_date") or "")
    except ValueError:
        return None


def can_open_supplier(user, supplier):
    return bool(supplier and supplier.organization_id == user.organization_id and getattr(supplier, "archived_at", None) is None
                and (user.role in MANAGERS or supplier.responsible_user_id == user.id))


def ready(db):
    """O CRM funciona sem o módulo de Planner/avisos migrado: sem a coluna, nada é registrado."""
    connection = inspect(db.connection())  # mesma conexão da transação em curso
    return connection.has_table("activity_alerts") and "supplier_task_id" in {c["name"] for c in connection.get_columns("activity_alerts")}


def sync_task_alerts(db, task, actor=None, now=None):
    """Avisos da tarefa interna de fornecedor: atribuição (feita por outra pessoa) e vencimento. Idempotente."""
    if not ready(db):
        return
    now = now or datetime.now(timezone.utc)
    existing = db.scalars(select(ActivityAlert).where(ActivityAlert.supplier_task_id == task.id)).all()
    assignee = db.get(User, task.assignee_user_id) if task.assignee_user_id else None
    supplier = db.get(Supplier, task.supplier_id)
    eligible = bool(assignee and assignee.active and assignee.organization_id == task.organization_id and can_open_supplier(assignee, supplier))
    pending = eligible and (task.data or {}).get("status") == "pendente"
    due = task_due(task)
    wanted = set()
    if pending and due and due < local_today(now):
        wanted.add("overdue")
    if pending and actor is not None and actor.id != assignee.id:
        wanted.add("assigned")
    for alert in existing:
        keep = pending and alert.recipient_id == task.assignee_user_id and (alert.kind in wanted or (alert.kind == "assigned" and not alert.resolved))
        if not keep:
            alert.resolved = True
    for kind in wanted:
        match = next((a for a in existing if a.recipient_id == assignee.id and a.kind == kind), None)
        if match:
            if match.resolved:  # nova ocorrência (reatribuída ou venceu de novo): volta como não lida
                match.resolved, match.read_at = False, None
            continue
        try:
            with db.begin_nested():
                db.add(ActivityAlert(organization_id=task.organization_id, activity_id=None, supplier_task_id=task.id,
                                     recipient_id=assignee.id, deadline_version=1, kind=kind))
                db.flush()
        except IntegrityError:
            pass  # outra transação registrou o mesmo aviso


def scan_supplier_tasks(db, now=None):
    """Worker de alertas: tarefas pendentes vencidas e tarefas com aviso aberto. Retorna quantas foram avaliadas."""
    now = now or datetime.now(timezone.utc)
    overdue = select(SupplierTask.id).where(SupplierTask.data["status"].as_string() == "pendente",
                                            SupplierTask.data["due_date"].as_string() < local_today(now).isoformat())
    watched = select(ActivityAlert.supplier_task_id).where(ActivityAlert.supplier_task_id.is_not(None), ActivityAlert.resolved.is_(False))
    rows = db.scalars(select(SupplierTask).where(or_(SupplierTask.id.in_(overdue), SupplierTask.id.in_(watched)))
                      .order_by(SupplierTask.id).with_for_update(skip_locked=True)).all()
    for task in rows:
        sync_task_alerts(db, task, now=now)
    return len(rows)


# ------------------------------------------------------------------------------------------------------- leitura

def stamp(db, user):
    """Assinatura barata da caixa da pessoa (um agregado indexado): muda quando um aviso nasce, é lido ou resolvido."""
    row = db.execute(select(func.count(), func.count().filter(ActivityAlert.resolved.is_(True)), func.count().filter(ActivityAlert.read_at.is_(None)),
                            func.max(ActivityAlert.created_at), func.max(ActivityAlert.updated_at))
                     .where(ActivityAlert.recipient_id == user.id, ActivityAlert.organization_id == user.organization_id)).one()
    parts = [str(v) for v in row]
    if inspect(db.connection()).has_table("intelligence_events"):
        from app.models.intelligence import IntelligenceEvent
        pro = db.execute(select(func.count(), func.count().filter(IntelligenceEvent.read_at.is_(None)),
                                func.max(IntelligenceEvent.updated_at))
                         .where(IntelligenceEvent.user_id == user.id, IntelligenceEvent.organization_id == user.organization_id,
                                IntelligenceEvent.status.in_(("pendente", "adiado")))).one()
        parts.extend(str(v) for v in pro)
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def when_text(activity):
    if activity.due_at:
        return aware(activity.due_at).astimezone(ZoneInfo(activity.timezone)).strftime("%d/%m às %H:%M")
    return activity.due_date.strftime("%d/%m") if activity.due_date else ""


def activity_type(activity):
    from app.services.planner_hub import item_type
    return item_type(activity)


def describe_activity(alert, activity, user, suppliers):
    details = activity.details or {}
    supplier = suppliers.get(details.get("supplier_id"))
    if details.get("automation"):
        source = details.get("source_type")
        headline, icon = SUPPLIER_HEADLINES.get(source, ("Follow-up de fornecedor pendente", "users"))
        if alert.kind == "overdue":
            headline = "Documento do fornecedor vencido" if source == "supplier_document_expiring" else "Follow-up de fornecedor pendente"
        url = f"/fornecedores?fornecedor={supplier.id}" if can_open_supplier(user, supplier) else f"/planner?activity={activity.id}"
        name = details.get("supplier_name") or ""
        text = activity.title if name.casefold() in activity.title.casefold() else f"{activity.title} · {name}"
        return {"title": headline, "text": text, "icon": icon, "category": details.get("category") or "Fornecedores",
                "url": url, "priority": details.get("priority") or "normal"}
    kind = activity_type(activity)
    headline = ACTIVITY_HEADLINES[kind].get(alert.kind) or ACTIVITY_HEADLINES["task"].get(alert.kind) or "Atualização no Planner"
    when = when_text(activity)
    text = activity.title + (f" · {when}" if when else "")
    if kind == "meeting":
        url = f"/planner?view=reunioes&meeting={activity.meeting_id}"
    elif alert.kind == "review":
        url = f"/planner?view=revisao&activity={activity.id}"
    else:
        url = f"/planner?activity={activity.id}"
    category = {"meeting": "Reuniões", "card": "Cards", "task": "Planner", "followup": "Fornecedores"}[kind]
    return {"title": headline, "text": text, "icon": "cards" if alert.kind == "review" else ICONS[kind], "category": category,
            "url": url, "priority": details.get("priority") or "normal",
            "starts_at": aware(activity.due_at).isoformat() if kind == "meeting" and activity.due_at else None}


def describe_task(alert, task, supplier):
    data = task.data or {}
    due = task_due(task)
    title = "Follow-up vencido" if alert.kind == "overdue" else "Follow-up atribuído a você"
    text = " · ".join(filter(None, [data.get("title") or "Tarefa do fornecedor", supplier.name, f"vence {due.strftime('%d/%m')}" if due else ""]))
    return {"title": title, "text": text, "icon": "users", "category": "Fornecedores", "url": f"/fornecedores?fornecedor={supplier.id}",
            "priority": data.get("priority") or "normal"}


def self_made(alerts, db):
    """Avisos de atribuição/alteração/revisão gerados pela ação da própria pessoa (último registro de auditoria)."""
    ids = {a.activity_id for a in alerts if a.activity_id and a.kind in SELF_KINDS}
    if not ids:
        return set()
    history = {}
    for activity_id, actor_id, at in db.execute(select(ActivityAudit.activity_id, ActivityAudit.actor_id, ActivityAudit.created_at)
                                                .where(ActivityAudit.activity_id.in_(ids))):
        history.setdefault(activity_id, []).append((aware(at), actor_id))
    own = set()
    for alert in alerts:
        if alert.activity_id not in ids or alert.kind not in SELF_KINDS:
            continue
        created = aware(alert.created_at) + timedelta(seconds=2)  # mesma transação: auditoria e aviso têm o mesmo instante
        before = [entry for entry in history.get(alert.activity_id, []) if entry[0] <= created]
        if before and max(before, key=lambda entry: entry[0])[1] == alert.recipient_id:
            own.add(alert.id)
    return own


def entries(db, user):
    """Todas as entradas visíveis da pessoa (uma por item), mais recentes primeiro."""
    base = select(ActivityAlert).where(ActivityAlert.recipient_id == user.id, ActivityAlert.organization_id == user.organization_id,
                                       ActivityAlert.kind.not_in(HIDDEN))
    alerts = {a.id: a for a in [*db.scalars(base.where(ActivityAlert.resolved.is_(False)).order_by(ActivityAlert.created_at.desc()).limit(PENDING_LIMIT)),
                                *db.scalars(base.where(ActivityAlert.resolved.is_(True)).order_by(ActivityAlert.created_at.desc()).limit(HISTORY_LIMIT))]}.values()
    activity_ids = {a.activity_id for a in alerts if a.activity_id}
    task_ids = {a.supplier_task_id for a in alerts if a.supplier_task_id}
    activities = {a.id: a for a in db.scalars(select(Activity).where(
        Activity.id.in_(activity_ids), Activity.organization_id == user.organization_id,
        Activity.assignee_user_id == user.id, operational_activity()))} if activity_ids else {}
    tasks = {t.id: t for t in db.scalars(select(SupplierTask).where(
        SupplierTask.id.in_(task_ids), SupplierTask.organization_id == user.organization_id,
        SupplierTask.assignee_user_id == user.id))} if task_ids else {}
    supplier_ids = {t.supplier_id for t in tasks.values()}
    for activity in activities.values():
        try:
            supplier_ids.add(uuid.UUID(str((activity.details or {}).get("supplier_id"))))
        except ValueError:
            pass
    suppliers = {str(s.id): s for s in db.scalars(select(Supplier).where(Supplier.id.in_(supplier_ids), Supplier.organization_id == user.organization_id))} if supplier_ids else {}
    own = self_made(alerts, db)
    groups = {}
    for alert in alerts:
        if alert.id in own:
            continue
        if alert.activity_id:
            activity = activities.get(alert.activity_id)
            if not activity or (activity.kind == "event" and alert.kind in EVENT_HIDDEN):
                continue
            key, described = f"a:{activity.id}", lambda a=alert, x=activity: describe_activity(a, x, user, suppliers)
        else:
            task = tasks.get(alert.supplier_task_id)
            supplier = suppliers.get(str(task.supplier_id)) if task else None
            if not task or not can_open_supplier(user, supplier):
                continue
            key, described = f"t:{task.id}", lambda a=alert, x=task, s=supplier: describe_task(a, x, s)
        groups.setdefault(key, []).append((alert, described))
    output = []
    for key, members in groups.items():
        open_members = [m for m in members if not m[0].resolved]
        lead, described = min(open_members or members, key=lambda m: (RANK.get(m[0].kind, 99), -aware(m[0].created_at).timestamp()))
        unread = [a for a, _ in open_members if a.read_at is None]
        output.append({"key": key, "id": str(lead.id), "kind": lead.kind, "label": LABELS.get(lead.kind, lead.kind),
                       "at": max(aware(a.created_at) for a, _ in members).isoformat(), "unread": bool(unread),
                       "resolved": not open_members, "toast": bool(unread) and lead.kind not in QUIET_KINDS,
                       "tone": "alert" if lead.kind in {"overdue", "cancelled"} else "warn" if lead.kind in {"starts_soon", "today", "review"} else "info",
                       **described(), "_unread_ids": [a.id for a in unread]})
    output.sort(key=lambda e: e["at"], reverse=True)
    if inspect(db.connection()).has_table("intelligence_events"):
        from app.models.intelligence import IntelligenceEvent
        now = datetime.now(timezone.utc)
        for ev in db.scalars(select(IntelligenceEvent).where(
                IntelligenceEvent.user_id == user.id,
                IntelligenceEvent.organization_id == user.organization_id,
                IntelligenceEvent.status.in_(("pendente", "adiado")),
        ).order_by(IntelligenceEvent.created_at.desc()).limit(30)):
            if ev.status == "adiado" and ev.snooze_until and aware(ev.snooze_until) > now:
                continue
            unread_flag = ev.read_at is None
            is_conf = bool(getattr(ev, "is_confidential", False))
            title_txt = "Nova atualização privada no PRM Intelligence" if is_conf else ev.title
            msg_txt = (
                "Você recebeu uma mensagem confidencial. Abra o PRM Intelligence para visualizar com segurança."
                if is_conf else ev.message
            )
            url_txt = f"/intelligence?conversa={ev.conversation_id}" if getattr(ev, "conversation_id", None) else (ev.source_link or "/intelligence")
            output.append({
                "key": f"p:{ev.id}",
                "id": str(ev.id),
                "kind": ev.event_type,
                "label": "Privado" if is_conf else "Proativo",
                "at": aware(ev.created_at).isoformat(),
                "unread": unread_flag,
                "resolved": False,
                "toast": unread_flag and ev.priority == "alta" and not is_conf,
                "tone": "alert" if ev.priority == "alta" and not is_conf else "info",
                "title": title_txt,
                "text": msg_txt,
                "icon": "sparkle",
                "category": "PRM Intelligence",
                "url": url_txt,
                "priority": ev.priority,
                "_unread_ids": [],
                "_unread_proactive_id": ev.id if unread_flag else None,
            })
        output.sort(key=lambda e: e["at"], reverse=True)
    return output


def inbox(db, user, limit=20):
    items = entries(db, user)
    unread = [e for e in items if e["unread"]]
    shown = sorted(items, key=lambda e: not e["unread"])[:max(1, min(limit, MAX_ITEMS))]  # não lidas primeiro; ordem estável por data
    return {"now": datetime.now(timezone.utc).isoformat(), "unread": len(unread), "total": len(items),
            "items": [{k: v for k, v in e.items() if not k.startswith("_")} for e in shown]}


def mark_read(db, user, key, now=None):
    """Marca como lido o item (todos os avisos dele para a pessoa). Não conclui nem resolve nada."""
    kind, _, raw = key.partition(":")
    try:
        target = uuid.UUID(raw)
    except ValueError:
        raise HTTPException(404, "Notificação não encontrada")
    if kind == "p":
        if not inspect(db.connection()).has_table("intelligence_events"):
            raise HTTPException(404, "Notificação não encontrada")
        from app.models.intelligence import IntelligenceEvent
        ev = db.scalar(select(IntelligenceEvent).where(
            IntelligenceEvent.id == target,
            IntelligenceEvent.user_id == user.id,
            IntelligenceEvent.organization_id == user.organization_id,
        ))
        if ev is None:
            raise HTTPException(404, "Notificação não encontrada")
        if ev.read_at is None:
            ev.read_at = now or datetime.now(timezone.utc)
            return 1
        return 0
    column = {"a": ActivityAlert.activity_id, "t": ActivityAlert.supplier_task_id}.get(kind)
    if column is None:
        raise HTTPException(404, "Notificação não encontrada")
    mine = (ActivityAlert.recipient_id == user.id, ActivityAlert.organization_id == user.organization_id, column == target)
    if not db.scalar(select(func.count()).select_from(ActivityAlert).where(*mine)):
        raise HTTPException(404, "Notificação não encontrada")
    result = db.execute(update(ActivityAlert).where(*mine, ActivityAlert.read_at.is_(None)).values(read_at=now or datetime.now(timezone.utc)))
    return result.rowcount or 0


def mark_all_read(db, user, now=None):
    all_items = entries(db, user)
    ids = [i for e in all_items for i in e["_unread_ids"]]
    pro_ids = [e["_unread_proactive_id"] for e in all_items if e.get("_unread_proactive_id")]
    count = 0
    ts = now or datetime.now(timezone.utc)
    if ids:
        result = db.execute(update(ActivityAlert).where(ActivityAlert.id.in_(ids), ActivityAlert.recipient_id == user.id,
                                                        ActivityAlert.read_at.is_(None)).values(read_at=ts))
        count += result.rowcount or 0
    if pro_ids and inspect(db.connection()).has_table("intelligence_events"):
        from app.models.intelligence import IntelligenceEvent
        res_p = db.execute(update(IntelligenceEvent).where(IntelligenceEvent.id.in_(pro_ids), IntelligenceEvent.user_id == user.id,
                                                           IntelligenceEvent.read_at.is_(None)).values(read_at=ts))
        count += res_p.rowcount or 0
    return count
