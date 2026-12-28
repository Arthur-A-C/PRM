"""Files-only publication authorization. Reuses the removal module's central active-role rule."""
import hashlib
import json
import time

from app.services import store_removal_production as access

VERSION = "files-role-v1"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def binding(record, sku, plan):
    file_keys = ("images", "downloads", "videos") if plan.get("videos") else ("images", "downloads")
    bound = {"version": VERSION, "org": record["org"], "company": record["company"], "origin": record["origin"],
             "sku": sku, "product_id": plan["product_id"], "snapshot_hash": plan["snapshot_hash"],
             "protected_hash": plan.get("protected_hash"),
             "files_sha256": digest({k: plan[k] for k in file_keys})}
    if plan.get("create"):
        # Produto novo: o que será criado (payload) já está no Dry Run assinado; a intenção de criar também é selada.
        bound["create"] = True
    inputs = plan.get("input") or {}
    # Scope and chosen main are signed too: changing either after approval demands a new Dry Run.
    # Plans prepared without a scope keep their original binding.
    if inputs.get("scope") is not None:
        bound["scope_sha256"] = digest({"scope": inputs["scope"], "main_choice": inputs.get("main_choice") or None})
    return bound


def seal(record, sku, plan):
    dry = plan["dry_run"]
    dry["authorization"] = binding(record, sku, plan)
    dry["dry_run_sha256"] = digest({k: v for k, v in dry.items() if k != "dry_run_sha256"})


def validate(record, sku, plan, *, approval=True, recovery=False):
    dry = plan.get("dry_run") or {}
    if not dry or digest({k: v for k, v in dry.items() if k != "dry_run_sha256"}) != dry.get("dry_run_sha256"):
        raise ValueError("Hash do Dry Run inválido; refaça a prévia.")
    creating = dry.get("scope") == "create_product"
    if creating:
        if (not plan.get("create") or dry.get("action") != "create" or plan.get("product_id") is not None
                or dry.get("product_id") is not None or dry.get("sku") != sku or not isinstance(dry.get("payload"), dict)
                or dry["payload"].get("sku") != sku or dry.get("blockers")):
            raise ValueError("SKU ou plano de criação inválido; nada enviado.")
    elif (plan.get("create") or dry.get("scope") != "files_only" or set(dry.get("writable_keys", [])) != {"images", "meta_data"}
            or dry.get("sku") != sku or type(plan.get("product_id")) is not int
            or plan["product_id"] != dry.get("product_id") or dry.get("blockers")):
        raise ValueError("SKU, produto ou escopo de arquivos inválido; nada enviado.")
    if not recovery or dry.get("authorization"):
        if dry.get("authorization") != binding(record, sku, plan):
            raise ValueError("Prévia antiga ou plano alterado; refaça o Dry Run e aprove novamente.")
    if not recovery:
        from app.services.store_registration_plan import check_scope
        check_scope(plan)
    review = plan.get("approval") or {}
    if approval and (review.get("dry_run_sha256") != dry["dry_run_sha256"] or not review.get("by")
                     or type(review.get("replace_main")) is not bool):
        raise ValueError("Dry Run não aprovado ou aprovação inválida.")


def check_identity(actor, org, company, approver, *, session_factory=None):
    with (session_factory or access.session)() as db:
        access.check_approval(db, actor, org, company, approver, "execute")


def confirmation(record, sku, plan, actor, action, strong=None):
    data = {"version": VERSION, "confirmed": True, "by": str(actor), "at": time.time(), "action": action,
            "org": record["org"], "company": record["company"], "origin": record["origin"], "sku": sku,
            "product_id": plan["product_id"], "dry_run_sha256": plan["dry_run"]["dry_run_sha256"],
            "approval": plan["approval"]}
    if strong:
        # ID da autorização reforçada (Central de Segurança); conferida pelo worker no banco antes de gravar.
        data["strong_auth"] = str(strong)
    return data


def check_strong(request, job, action, session_factory=None):
    """Autenticação reforçada: a confirmação precisa apontar para uma autorização válida, do mesmo usuário,
    do mesmo lote e finalidade (PRM_STORE_STRONG_AUTH=enforce). Em 'audit' só registra; em 'off' não faz nada."""
    from app.config import get_settings
    from app.services import security_center
    settings = get_settings()
    if settings.store_strong_auth == "off":
        return
    purposes = ("store_publish",) if action == "publish" else ("store_rollback",)

    def check():
        with (session_factory or access.session)() as db:
            security_center.check_store_authorization(db, settings, request.get("strong_auth"), actor=request.get("by"),
                                                      organization_id=job["org"], purposes=purposes, scope=job["batch"])
    if settings.store_strong_auth == "enforce":
        check()  # falha fechada: sem banco ou sem autorização válida, nada é gravado
        return
    try:  # auditoria: nunca interrompe o envio
        check()
    except Exception as exc:  # noqa: BLE001
        security_center.audit_log.warning("store strong auth (audit) unavailable: %s", type(exc).__name__)


def recheck(jobs, job, plan, action, session_factory=None):
    validate(job, job["sku"], plan, recovery=action == "rollback")
    request = plan.get("execution" if action == "publish" else "rollback_request") or {}
    expected = confirmation(job, job["sku"], plan, job["owner"], action)
    if any(request.get(k) != v for k, v in expected.items() if k != "at"):
        raise ValueError("Confirmação ausente ou escopo alterado; revise e confirme novamente.")
    running = "running" if action == "publish" else "rollback_running"
    with jobs.db() as db:
        row = db.execute("SELECT state,token,plan FROM jobs WHERE batch=? AND sku=?", (job["batch"], job["sku"])).fetchone()
    if not row or row["state"] != running or row["token"] != job["token"] or json.loads(row["plan"]) != plan:
        raise ValueError("Operação da fila alterada ou interrompida; nada enviado.")
    check_identity(request["by"], job["org"], job["company"], plan["approval"]["by"], session_factory=session_factory)
    try:
        check_strong(request, job, action, session_factory)
    except PermissionError as exc:
        raise access.PermissionDenied(str(exc)) from None
    jobs.audit(job["batch"], job["sku"], request["by"], "file_role_verified", {"action": action, "policy": VERSION})
