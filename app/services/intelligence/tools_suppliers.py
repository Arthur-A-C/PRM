"""Ferramentas completas do módulo de Fornecedores para o PRM Intelligence.

Reutilizam diretamente ``app.routers.suppliers``, ``app.services.suppliers`` e ``app.services.supplier_profile``
mantendo todas as validações, auditorias, permissões por cargo e bloqueios optimistas (``expected_updated_at``).
"""
from __future__ import annotations

import re
import uuid
from datetime import date as Day
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field
from sqlalchemy import select

from app.models.suppliers import Supplier, SupplierContact, SupplierDocument, SupplierTask
from app.services.access import MANAGERS
from app.services.intelligence.tools import Args, Tool, ToolError, _http, _scope_supplier, _supplier_config, _users, supplier_link

UF_CODES = frozenset({
    "AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG",
    "PA", "PB", "PR", "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO",
})
PUBLIC_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "outlook.com.br", "hotmail.com", "hotmail.com.br",
    "live.com", "msn.com", "yahoo.com", "yahoo.com.br", "icloud.com", "me.com",
    "uol.com.br", "bol.com.br", "terra.com.br", "ig.com.br", "proton.me", "protonmail.com",
})
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[a-z]{2,}$", re.I)

SUPPLIER_EDIT_FIELD_MAP = {
    "nome": "name",
    "razao_social": "legal_name",
    "nome_fantasia": "trade_name",
    "cnpj": "cnpj",
    "inscricao_estadual": "state_registration",
    "endereco": "address",
    "numero": "number",
    "complemento": "complement",
    "bairro": "neighborhood",
    "cidade": "city",
    "uf": "uf",
    "cep": "cep",
    "pais": "country",
    "registro_internacional": "company_registration",
    "provincia": "province",
    "site": "website",
    "telefone": "phone",
    "celular": "mobile",
    "whatsapp": "whatsapp",
    "email": "email",
    "email_comercial": "email_commercial",
    "email_financeiro": "email_financial",
    "segmento": "segment",
    "categoria": "category",
    "produtos": "products",
    "marcas": "brands",
    "condicoes_pagamento": "payment_terms",
    "prazo_medio_entrega": "average_lead_time",
    "transportadora": "carrier",
    "moeda": "currency",
    "redes_sociais": "social_links",
    "observacoes": "notes",
    "proxima_acao": "next_action",
    "data_proxima_acao": "next_action_date",
    "horario_proxima_acao": "next_action_time",
    "etapa": "stage",
    "score": "score",
    "responsavel_id": "responsible_user_id",
}

FIELD_LABELS_PT = {
    "name": "Nome", "legal_name": "Razão social", "trade_name": "Nome fantasia", "cnpj": "CNPJ",
    "state_registration": "Inscrição estadual", "address": "Endereço", "number": "Número", "complement": "Complemento",
    "neighborhood": "Bairro", "city": "Cidade", "uf": "UF", "cep": "CEP", "country": "País",
    "company_registration": "Registro internacional", "province": "Província", "website": "Site",
    "phone": "Telefone", "mobile": "Celular", "whatsapp": "WhatsApp", "email": "E-mail",
    "email_comercial": "E-mail comercial", "email_commercial": "E-mail comercial", "email_financial": "E-mail financeiro",
    "segment": "Segmento", "category": "Categoria", "products": "Produtos", "brands": "Marcas",
    "payment_terms": "Condições de pagamento", "average_lead_time": "Prazo médio", "carrier": "Transportadora",
    "currency": "Moeda", "social_links": "Redes sociais", "notes": "Observações",
    "next_action": "Próxima ação", "next_action_date": "Data da próxima ação", "next_action_time": "Horário da próxima ação",
    "stage": "Etapa", "score": "Score", "responsible_user_id": "Responsável",
}


def validate_cnpj(raw: str) -> str:
    """Valida dígitos verificadores de CNPJ brasileiro e devolve formatado (``XX.XXX.XXX/XXXX-XX``)."""
    digits = re.sub(r"\D", "", raw or "")
    if not digits:
        return ""
    if len(digits) != 14 or len(set(digits)) == 1:
        raise ToolError("CNPJ inválido: informe os 14 dígitos corretos.")
    for size, weights in ((12, (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)), (13, (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2))):
        total = sum(int(digits[i]) * weights[i] for i in range(size))
        rem = total % 11
        check = 0 if rem < 2 else 11 - rem
        if int(digits[size]) != check:
            raise ToolError("CNPJ inválido: os dígitos verificadores não conferem.")
    return f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"


def _norm_cnpj(raw: str) -> str:
    return re.sub(r"\D", "", raw or "")


def _validate_uf(uf: str) -> str:
    val = (uf or "").strip().upper()
    if val and val not in UF_CODES:
        raise ToolError(f"UF inválida: '{val}'. Use uma sigla de estado brasileiro válida (ex.: SP, MG, RS).")
    return val


def _validate_email(email: str, label: str = "E-mail") -> str:
    val = (email or "").strip()
    if val and not EMAIL_RE.fullmatch(val):
        raise ToolError(f"{label} inválido: '{val}'.")
    return val


def _site_host(site: str) -> str:
    s = (site or "").strip().lower()
    if not s:
        return ""
    host = (urlsplit(s if "//" in s else "//" + s).hostname or "").removeprefix("www.")
    return "" if host in PUBLIC_EMAIL_DOMAINS else host


def _tokens(text: str) -> set[str]:
    from app.services.supplier_profile import plain
    return {t for t in plain(text).split() if len(t) >= 3 and t not in {"ltda", "eireli", "industria", "comercio", "maquinas", "equipamentos"}}


def find_duplicates(db, user, *, name: str = "", cnpj: str = "", website: str = "", exclude_id: uuid.UUID | None = None) -> list[dict]:
    """Procura possíveis fornecedores duplicados na organização por CNPJ, domínio do site ou nome/razão social."""
    cnpj_digits = _norm_cnpj(cnpj)
    host = _site_host(website)
    q_tokens = _tokens(name)
    name_norm = " ".join(sorted(q_tokens))
    rows = db.scalars(select(Supplier).where(Supplier.organization_id == user.organization_id))
    matches = []
    for s in rows:
        if exclude_id and s.id == exclude_id:
            continue
        d = s.data or {}
        reasons = []
        if cnpj_digits and _norm_cnpj(d.get("cnpj", "")) == cnpj_digits:
            reasons.append("Mesmo CNPJ")
        if host and _site_host(d.get("website", "")) == host:
            reasons.append(f"Mesmo site ({host})")
        cand_tokens = _tokens(f"{s.name} {d.get('legal_name', '')} {d.get('trade_name', '')}")
        if q_tokens and cand_tokens:
            overlap = len(q_tokens & cand_tokens)
            ratio = overlap / max(len(q_tokens), len(cand_tokens))
            if (name_norm and name_norm == " ".join(sorted(cand_tokens))) or (overlap >= 2 and ratio >= 0.6):
                reasons.append("Nome ou razão social muito parecido")
        if reasons:
            visible = user.role in MANAGERS or s.responsible_user_id == user.id
            matches.append({
                "id": str(s.id) if visible else None,
                "nome": s.name,
                "cnpj": d.get("cnpj") or None,
                "motivos": reasons,
                "arquivado": bool(s.archived_at),
                "link": supplier_link(s.id) if visible else None,
            })
    return matches[:10]


# ------------------------------------------------------------------------------------------------ duplicatas e criação

class DuplicateCheckArgs(Args):
    nome: str = Field(default="", max_length=200)
    cnpj: str = Field(default="", max_length=30)
    site: str = Field(default="", max_length=400)


def check_duplicates_tool(ctx, args: DuplicateCheckArgs):
    if not (args.nome or args.cnpj or args.site):
        raise ToolError("Informe ao menos nome, CNPJ ou site para verificar duplicidade.")
    cnpj_fmt = validate_cnpj(args.cnpj) if args.cnpj else ""
    items = find_duplicates(ctx.db, ctx.user, name=args.nome, cnpj=cnpj_fmt, website=args.site)
    return {"duplicados_encontrados": len(items), "candidatos": items}


class CreateSupplierArgs(Args):
    nome: str = Field(min_length=2, max_length=200)
    razao_social: str = Field(default="", max_length=300)
    nome_fantasia: str = Field(default="", max_length=300)
    cnpj: str = Field(default="", max_length=30)
    inscricao_estadual: str = Field(default="", max_length=60)
    endereco: str = Field(default="", max_length=300)
    numero: str = Field(default="", max_length=40)
    complemento: str = Field(default="", max_length=150)
    bairro: str = Field(default="", max_length=150)
    cidade: str = Field(default="", max_length=150)
    uf: str = Field(default="", max_length=2)
    cep: str = Field(default="", max_length=20)
    pais: str = Field(default="", max_length=100)
    registro_internacional: str = Field(default="", max_length=100)
    provincia: str = Field(default="", max_length=120)
    site: str = Field(default="", max_length=400)
    telefone: str = Field(default="", max_length=60)
    celular: str = Field(default="", max_length=60)
    whatsapp: str = Field(default="", max_length=60)
    email: str = Field(default="", max_length=255)
    email_comercial: str = Field(default="", max_length=255)
    email_financeiro: str = Field(default="", max_length=255)
    segmento: str = Field(default="", max_length=200)
    categoria: str = Field(default="", max_length=200)
    produtos: str = Field(default="", max_length=1000)
    marcas: str = Field(default="", max_length=500)
    condicoes_pagamento: str = Field(default="", max_length=500)
    prazo_medio_entrega: str = Field(default="", max_length=200)
    transportadora: str = Field(default="", max_length=200)
    moeda: str = Field(default="", max_length=20)
    observacoes: str = Field(default="", max_length=2000)
    etapa: str = Field(default="em_analise", max_length=50)
    score: Literal["quente", "morno", "frio", "congelando"] = "morno"
    responsavel_id: uuid.UUID | None = None
    contato_principal: str = Field(default="", max_length=200)
    proxima_acao: str = Field(default="", max_length=300)
    data_proxima_acao: Day | None = None
    horario_proxima_acao: str = Field(default="", pattern=r"^$|^(?:[01]\d|2[0-3]):[0-5]\d$")


def _build_create_payload(ctx, args: CreateSupplierArgs):
    from app.routers import suppliers as routes
    cnpj_fmt = validate_cnpj(args.cnpj) if args.cnpj else ""
    uf = _validate_uf(args.uf)
    email = _validate_email(args.email, "E-mail")
    email_com = _validate_email(args.email_comercial, "E-mail comercial")
    email_fin = _validate_email(args.email_financeiro, "E-mail financeiro")
    stages, _ = _supplier_config()
    if args.etapa not in stages:
        raise ToolError("Etapa inválida. Use: " + ", ".join(stages))
    return _http(lambda: routes.SupplierInput(
        name=args.nome,
        responsible_user_id=args.responsavel_id,
        stage=args.etapa,
        score=args.score,
        legal_name=args.razao_social,
        trade_name=args.nome_fantasia,
        cnpj=cnpj_fmt,
        state_registration=args.inscricao_estadual,
        address=args.endereco,
        number=args.numero,
        complement=args.complemento,
        neighborhood=args.bairro,
        city=args.cidade,
        uf=uf,
        cep=args.cep,
        website=args.site,
        phone=args.telefone,
        email=email,
        segment=args.segmento,
        category=args.categoria,
        payment_terms=args.condicoes_pagamento,
        average_lead_time=args.prazo_medio_entrega,
        carrier=args.transportadora,
        notes=args.observacoes,
        next_action=args.proxima_acao,
        next_action_date=args.data_proxima_acao,
        next_action_time=args.horario_proxima_acao,
        primary_contact=args.contato_principal,
        country=args.pais,
        company_registration=args.registro_internacional,
        province=args.provincia,
        mobile=args.celular,
        whatsapp=args.whatsapp,
        email_commercial=email_com,
        email_financial=email_fin,
        products=args.produtos,
        currency=args.moeda,
        brands=args.marcas,
    ))


def _create_supplier_preview(ctx, args: CreateSupplierArgs):
    payload = _build_create_payload(ctx, args)
    dups = find_duplicates(ctx.db, ctx.user, name=args.nome, cnpj=payload.cnpj, website=args.site)
    if any("Mesmo CNPJ" in d["motivos"] for d in dups):
        dup = next(d for d in dups if "Mesmo CNPJ" in d["motivos"])
        raise ToolError(f"Já existe um fornecedor cadastrado com este CNPJ: {dup['nome']}.")
    details = [f"nome: {args.nome}"]
    if payload.cnpj:
        details.append(f"CNPJ: {payload.cnpj}")
    if args.cidade or payload.uf:
        details.append(f"local: {'/'.join(x for x in (args.cidade, payload.uf) if x)}")
    if args.contato_principal:
        details.append(f"contato principal: {args.contato_principal}")
    warn = f" (Atenção: possível cadastro parecido: {', '.join(d['nome'] for d in dups[:2])})" if dups else ""
    return "Cadastrar fornecedor (" + ", ".join(details) + ")" + warn


def create_supplier_tool(ctx, args: CreateSupplierArgs):
    from app.routers import suppliers as routes
    payload = _build_create_payload(ctx, args)
    dups = find_duplicates(ctx.db, ctx.user, name=args.nome, cnpj=payload.cnpj, website=args.site)
    if any("Mesmo CNPJ" in d["motivos"] for d in dups):
        raise ToolError("Já existe um fornecedor cadastrado com este CNPJ.")
    row = _http(lambda: routes.create(payload, ctx.db, ctx.auth))
    return {"id": row["id"], "nome": row["name"], "etapa": row["stage"], "score": row["score"], "link": supplier_link(row["id"])}


# ------------------------------------------------------------------------------------------------ edição completa

class EditSupplierArgs(Args):
    fornecedor_id: uuid.UUID
    nome: str | None = Field(default=None, min_length=1, max_length=200)
    razao_social: str | None = Field(default=None, max_length=300)
    nome_fantasia: str | None = Field(default=None, max_length=300)
    cnpj: str | None = Field(default=None, max_length=30)
    inscricao_estadual: str | None = Field(default=None, max_length=60)
    endereco: str | None = Field(default=None, max_length=300)
    numero: str | None = Field(default=None, max_length=40)
    complemento: str | None = Field(default=None, max_length=150)
    bairro: str | None = Field(default=None, max_length=150)
    cidade: str | None = Field(default=None, max_length=150)
    uf: str | None = Field(default=None, max_length=2)
    cep: str | None = Field(default=None, max_length=20)
    pais: str | None = Field(default=None, max_length=100)
    registro_internacional: str | None = Field(default=None, max_length=100)
    provincia: str | None = Field(default=None, max_length=120)
    site: str | None = Field(default=None, max_length=400)
    telefone: str | None = Field(default=None, max_length=60)
    celular: str | None = Field(default=None, max_length=60)
    whatsapp: str | None = Field(default=None, max_length=60)
    email: str | None = Field(default=None, max_length=255)
    email_comercial: str | None = Field(default=None, max_length=255)
    email_financeiro: str | None = Field(default=None, max_length=255)
    segmento: str | None = Field(default=None, max_length=200)
    categoria: str | None = Field(default=None, max_length=200)
    produtos: str | None = Field(default=None, max_length=1000)
    marcas: str | None = Field(default=None, max_length=500)
    condicoes_pagamento: str | None = Field(default=None, max_length=500)
    prazo_medio_entrega: str | None = Field(default=None, max_length=200)
    transportadora: str | None = Field(default=None, max_length=200)
    moeda: str | None = Field(default=None, max_length=20)
    redes_sociais: str | None = Field(default=None, max_length=1000)
    observacoes: str | None = Field(default=None, max_length=2000)
    proxima_acao: str | None = Field(default=None, max_length=300)
    data_proxima_acao: Day | None = None
    horario_proxima_acao: str | None = Field(default=None, pattern=r"^$|^(?:[01]\d|2[0-3]):[0-5]\d$")
    etapa: str | None = Field(default=None, max_length=50)
    score: Literal["quente", "morno", "frio", "congelando"] | None = None
    responsavel_id: uuid.UUID | None = None


def _supplier_diff(ctx, args: EditSupplierArgs):
    from app.routers import suppliers as routes
    from app.services import suppliers as svc
    s = _scope_supplier(ctx, args.fornecedor_id)
    d = dict(s.data or {})
    merged = {
        "name": s.name,
        "responsible_user_id": s.responsible_user_id,
        "stage": s.stage,
        "score": s.score,
    }
    for key in routes.SupplierInput.model_fields:
        if key in routes.EXCLUDED:
            continue
        if key == "next_action_date":
            raw_d = d.get("next_action_date")
            try:
                merged[key] = Day.fromisoformat(raw_d) if raw_d else None
            except ValueError:
                merged[key] = None
        else:
            merged[key] = d.get(key, "") or ""

    changes = []
    users = _users(ctx)
    stages, scores = _supplier_config()
    for pt_key, en_key in SUPPLIER_EDIT_FIELD_MAP.items():
        val = getattr(args, pt_key)
        if val is None:
            continue
        if en_key == "cnpj":
            val = validate_cnpj(val or "")
            if val:
                dups = find_duplicates(ctx.db, ctx.user, cnpj=val, exclude_id=s.id)
                if any("Mesmo CNPJ" in x["motivos"] for x in dups):
                    raise ToolError("Já existe outro fornecedor cadastrado com este CNPJ.")
        elif en_key == "uf":
            val = _validate_uf(val or "")
        elif en_key in ("email", "email_commercial", "email_financial"):
            val = _validate_email(val or "", FIELD_LABELS_PT[en_key])
        elif en_key == "stage":
            if val not in stages:
                raise ToolError("Etapa inválida.")
            _http(lambda: svc.check_transition(s, val, ctx.user))
        elif en_key == "responsible_user_id":
            if val is None:
                raise ToolError("Responsável não pode ficar vazio.")
            if ctx.user.role not in MANAGERS and val != ctx.user.id:
                raise ToolError("Você pode atribuir fornecedores apenas a si mesmo.")
            _http(lambda: svc.responsible(ctx.db, ctx.user, val))

        old_val = merged.get(en_key)
        if old_val != val:
            if en_key == "responsible_user_id":
                o_txt = users.get(str(old_val)).name if str(old_val) in users else str(old_val)
                n_txt = users.get(str(val)).name if str(val) in users else str(val)
            elif en_key == "stage":
                o_txt, n_txt = stages.get(old_val, old_val), stages.get(val, val)
            elif en_key == "score":
                o_txt, n_txt = scores.get(old_val, old_val), scores.get(val, val)
            else:
                o_txt, n_txt = str(old_val or "(vazio)"), str(val or "(vazio)")
            changes.append((FIELD_LABELS_PT.get(en_key, en_key), o_txt[:120], n_txt[:120]))
            merged[en_key] = val

    if not changes:
        raise ToolError("Nenhuma alteração detectada na ficha do fornecedor.")
    payload = _http(lambda: routes.SupplierInput(**merged))
    return s, payload, changes


def _edit_supplier_preview(ctx, args: EditSupplierArgs):
    s, _, changes = _supplier_diff(ctx, args)
    lines = [f"{lbl}: {before} → {after}" for lbl, before, after in changes[:10]]
    return f"Atualizar cadastro de {s.name}:\n" + "\n".join(f"• {line}" for line in lines)


def edit_supplier_tool(ctx, args: EditSupplierArgs):
    from app.routers import suppliers as routes
    s, payload, changes = _supplier_diff(ctx, args)
    row = _http(lambda: routes.update(s.id, payload, ctx.db, ctx.auth))
    return {
        "id": row["id"],
        "nome": row["name"],
        "alteracoes": [{"campo": c[0], "antes": c[1], "depois": c[2]} for c in changes],
        "link": supplier_link(row["id"]),
    }


# ------------------------------------------------------------------------------------------------ ficha comercial

class CommercialUpdateArgs(Args):
    fornecedor_id: uuid.UUID
    pais_iso: str | None = Field(default=None, max_length=2, description="Código ISO de 2 letras (ex.: BR, DE, CN, US).")
    regiao: str | None = Field(default=None, max_length=100)
    bus_alvo: list[Literal["choice", "sag", "portwell", "multiplas", "a_definir"]] | None = None
    fonte_evento: str | None = Field(default=None, max_length=200)
    classificacao: str | None = Field(default=None, max_length=10)
    grau_importancia: int | None = Field(default=None, ge=1, le=5)
    potencial_mercado: Literal["alto", "medio", "verificar", "baixo"] | None = None
    status_relacionamento: Literal["novo", "identificado", "inicio", "em_andamento", "parado", "pausado"] | None = None
    maturidade: Literal["madura", "scale_up", "startup", "emergente"] | None = None
    fase: str | None = Field(default=None, max_length=200)
    proximas_acoes: str | None = Field(default=None, max_length=2000)
    comentarios: str | None = Field(default=None, max_length=2000)
    score_parceiro: float | None = Field(default=None, ge=0, le=10)


def _commercial_body(ctx, args: CommercialUpdateArgs):
    from app.routers import suppliers as routes
    s = _scope_supplier(ctx, args.fornecedor_id)
    mapping = {
        "pais_iso": "country_code", "regiao": "region", "bus_alvo": "target_bus", "fonte_evento": "source_event",
        "classificacao": "classification", "grau_importancia": "importance", "potencial_mercado": "market_potential",
        "status_relacionamento": "relationship_status", "maturidade": "maturity", "fase": "phase",
        "proximas_acoes": "next_actions", "comentarios": "comments", "score_parceiro": "partner_score",
    }
    sent = {}
    for pt, en in mapping.items():
        val = getattr(args, pt)
        if val is not None:
            sent[en] = val
    if not sent:
        raise ToolError("Informe ao menos um campo comercial para atualizar.")
    body = _http(lambda: routes.CommercialInput(expected_updated_at=s.updated_at, **sent))
    return s, body, sent


def _commercial_preview(ctx, args: CommercialUpdateArgs):
    s, _, sent = _commercial_body(ctx, args)
    cur = ((s.data or {}).get("commercial") or {})
    diffs = [f"{k}: {cur.get(k) or '(vazio)'} → {v}" for k, v in sent.items()]
    return f"Atualizar ficha comercial de {s.name}: " + "; ".join(diffs[:8])


def update_commercial_tool(ctx, args: CommercialUpdateArgs):
    from app.routers import suppliers as routes
    s, body, _ = _commercial_body(ctx, args)
    row = _http(lambda: routes.commercial(s.id, body, ctx.db, ctx.auth))
    return {"id": row["id"], "nome": row["name"], "ficha_comercial": (row["data"] or {}).get("commercial"), "link": supplier_link(row["id"])}


# ------------------------------------------------------------------------------------------------ contatos, tarefas e fluxo

class ManageContactArgs(Args):
    fornecedor_id: uuid.UUID
    contato_id: uuid.UUID | None = Field(default=None, description="Opcional: id do contato existente para editar.")
    nome: str = Field(min_length=1, max_length=200)
    cargo: str = Field(default="", max_length=200)
    tipo: Literal["Comercial", "Financeiro", "Fiscal", "Suporte", "Logística", "Diretoria", "Outro"] = "Comercial"
    email: str = Field(default="", max_length=255)
    telefone: str = Field(default="", max_length=60)
    whatsapp: str = Field(default="", max_length=60)
    principal: bool = False
    observacoes: str = Field(default="", max_length=1000)


def _resolve_contact_id(ctx, supplier, args: ManageContactArgs) -> uuid.UUID | None:
    if args.contato_id:
        return args.contato_id
    existing = list(ctx.db.scalars(select(SupplierContact).where(
        SupplierContact.supplier_id == supplier.id,
        SupplierContact.organization_id == ctx.user.organization_id,
    )))
    needle = args.nome.strip().casefold()
    matched = [c for c in existing if ((c.data or {}).get("name") or "").strip().casefold() == needle]
    return matched[0].id if len(matched) == 1 else None


def _contact_preview(ctx, args: ManageContactArgs):
    _validate_email(args.email, "E-mail do contato")
    s = _scope_supplier(ctx, args.fornecedor_id)
    cid = _resolve_contact_id(ctx, s, args)
    verb = "Atualizar" if cid else "Cadastrar"
    extra = [x for x in (args.tipo, args.cargo, args.telefone, args.whatsapp, args.email) if x]
    return f"{verb} contato de {s.name}: {args.nome}" + (f" ({' · '.join(extra)})" if extra else "")


def manage_contact_tool(ctx, args: ManageContactArgs):
    from app.routers import suppliers as routes
    _validate_email(args.email, "E-mail do contato")
    s = _scope_supplier(ctx, args.fornecedor_id)
    cid = _resolve_contact_id(ctx, s, args)
    body = _http(lambda: routes.ContactInput(
        name=args.nome, role=args.cargo, type=args.tipo, email=args.email,
        phone=args.telefone, whatsapp=args.whatsapp, is_primary=args.principal, notes=args.observacoes,
    ))
    row = _http(lambda: routes.contact(s.id, body, ctx.db, ctx.auth, contact_id=cid))
    return {"id": row["id"], "fornecedor": s.name, "contato": row["data"], "link": supplier_link(s.id)}


class ManageSupplierTaskArgs(Args):
    fornecedor_id: uuid.UUID
    tarefa_id: uuid.UUID | None = Field(default=None, description="Opcional: id da tarefa interna do fornecedor para editar.")
    titulo: str = Field(min_length=1, max_length=300)
    descricao: str = Field(default="", max_length=2000)
    responsavel_id: uuid.UUID | None = None
    prazo: Day | None = None
    prioridade: Literal["baixa", "normal", "alta"] = "normal"
    status: Literal["pendente", "concluida"] = "pendente"


def _supplier_task_preview(ctx, args: ManageSupplierTaskArgs):
    s = _scope_supplier(ctx, args.fornecedor_id)
    verb = "Atualizar" if args.tarefa_id else "Criar"
    when = args.prazo.strftime("%d/%m/%Y") if args.prazo else "sem prazo"
    return f"{verb} tarefa interna em {s.name}: “{args.titulo}” ({when}, {args.status})"


def manage_supplier_task_tool(ctx, args: ManageSupplierTaskArgs):
    from app.routers import suppliers as routes
    s = _scope_supplier(ctx, args.fornecedor_id)
    body = _http(lambda: routes.TaskInput(
        title=args.titulo, description=args.descricao, assignee_user_id=args.responsavel_id,
        due_date=args.prazo, priority=args.prioridade, status=args.status,
    ))
    row = _http(lambda: routes.task(s.id, body, ctx.db, ctx.auth, task_id=args.tarefa_id))
    return {"id": row["id"], "fornecedor": s.name, "tarefa": row["data"], "link": supplier_link(s.id)}


class QuickStageOwnerArgs(Args):
    fornecedor_id: uuid.UUID
    etapa: str | None = Field(default=None, max_length=50)
    responsavel_id: uuid.UUID | None = None
    proxima_acao: str | None = Field(default=None, max_length=300)
    data_proxima_acao: Day | None = None
    horario_proxima_acao: str | None = Field(default=None, pattern=r"^$|^(?:[01]\d|2[0-3]):[0-5]\d$")


def _quick_stage_preview(ctx, args: QuickStageOwnerArgs):
    from app.services import suppliers as svc
    s = _scope_supplier(ctx, args.fornecedor_id)
    stages, _ = _supplier_config()
    users = _users(ctx)
    parts = []
    if args.etapa is not None:
        if args.etapa not in stages:
            raise ToolError("Etapa inválida.")
        _http(lambda: svc.check_transition(s, args.etapa, ctx.user))
        parts.append(f"etapa: {stages.get(s.stage, s.stage)} → {stages[args.etapa]}")
    if args.responsavel_id is not None:
        if ctx.user.role not in MANAGERS and args.responsavel_id != ctx.user.id:
            raise ToolError("Você pode atribuir fornecedores apenas a si mesmo.")
        _http(lambda: svc.responsible(ctx.db, ctx.user, args.responsavel_id))
        old_n = users.get(str(s.responsible_user_id)).name if str(s.responsible_user_id) in users else str(s.responsible_user_id)
        new_n = users.get(str(args.responsavel_id)).name if str(args.responsavel_id) in users else str(args.responsavel_id)
        parts.append(f"responsável: {old_n} → {new_n}")
    if args.proxima_acao is not None:
        parts.append(f"próxima ação → “{args.proxima_acao or '(limpar)'}”")
    if not parts:
        raise ToolError("Informe ao menos etapa, responsável ou próxima ação.")
    return f"Atualizar {s.name}: " + "; ".join(parts)


def quick_stage_owner_tool(ctx, args: QuickStageOwnerArgs):
    from app.routers import suppliers as routes
    s = _scope_supplier(ctx, args.fornecedor_id)
    payload = {}
    if args.etapa is not None:
        payload["stage"] = args.etapa
    if args.responsavel_id is not None:
        payload["responsible_user_id"] = args.responsavel_id
    if args.proxima_acao is not None:
        payload["next_action"] = args.proxima_acao
    if args.data_proxima_acao is not None:
        payload["next_action_date"] = args.data_proxima_acao
    if args.horario_proxima_acao is not None:
        payload["next_action_time"] = args.horario_proxima_acao
    row = _http(lambda: routes.quick_update(s.id, routes.QuickUpdate(**payload), ctx.db, ctx.auth))
    return {"id": row["id"], "nome": row["name"], "etapa": row["stage"], "link": supplier_link(row["id"])}


class AnalyzeOrApproveArgs(Args):
    fornecedor_id: uuid.UUID
    acao: Literal["atualizar_checklist", "aprovar_para_base_ativa"] = "atualizar_checklist"
    info_revisada: bool | None = None
    documentos_revisados: bool | None = None
    responsavel_confirmado: bool | None = None
    observacoes: str = Field(default="", max_length=1500)


def _analyze_approve_preview(ctx, args: AnalyzeOrApproveArgs):
    s = _scope_supplier(ctx, args.fornecedor_id)
    if args.acao == "aprovar_para_base_ativa":
        if ctx.user.role not in MANAGERS:
            raise ToolError("Somente gestores e desenvolvedores podem aprovar fornecedores para a Base ativa.")
        return f"Aprovar fornecedor {s.name} da etapa Em análise para a Base ativa"
    return f"Atualizar checklist de avaliação do fornecedor {s.name}"


def analyze_or_approve_tool(ctx, args: AnalyzeOrApproveArgs):
    from app.routers import suppliers as routes
    s = _scope_supplier(ctx, args.fornecedor_id)
    if args.acao == "aprovar_para_base_ativa":
        body = routes.ApprovalInput(expected_updated_at=s.updated_at, notes=args.observacoes)
        row = _http(lambda: routes.approve(s.id, body, ctx.db, ctx.auth))
        return {"id": row["id"], "nome": row["name"], "etapa": row["stage"], "link": supplier_link(row["id"])}
    body = routes.AnalysisInput(
        info_reviewed=args.info_revisada,
        documents_reviewed=args.documentos_revisados,
        owner_confirmed=args.responsavel_confirmado,
        notes=args.observacoes or None,
    )
    row = _http(lambda: routes.analysis(s.id, body, ctx.db, ctx.auth))
    return {"id": row["id"], "nome": row["name"], "analise": row.get("analysis"), "link": supplier_link(row["id"])}


class ArchiveRestoreArgs(Args):
    fornecedor_id: uuid.UUID
    acao: Literal["arquivar", "restaurar"]
    motivo: str = Field(default="", max_length=500)


def _archive_restore_preview(ctx, args: ArchiveRestoreArgs):
    s = _scope_supplier(ctx, args.fornecedor_id)
    if args.acao == "arquivar" and s.archived_at is not None:
        raise ToolError(f"{s.name} já está arquivado.")
    if args.acao == "restaurar" and s.archived_at is None:
        raise ToolError(f"{s.name} não está arquivado.")
    verb = "Arquivar" if args.acao == "arquivar" else "Restaurar"
    return f"{verb} o fornecedor {s.name}" + (f" (motivo: {args.motivo})" if args.motivo else "")


def archive_restore_tool(ctx, args: ArchiveRestoreArgs):
    from app.routers import suppliers as routes
    s = _scope_supplier(ctx, args.fornecedor_id)
    body = routes.ArchiveInput(expected_updated_at=s.updated_at, reason=args.motivo)
    row = _http(lambda: routes.archive(s.id, body, ctx.db, ctx.auth) if args.acao == "arquivar" else routes.restore(s.id, body, ctx.db, ctx.auth))
    return {"id": row["id"], "nome": row["name"], "arquivado": bool(row.get("archived_at")), "link": supplier_link(row["id"])}


class OrganizeDocArgs(Args):
    fornecedor_id: uuid.UUID
    documento_id: uuid.UUID
    categoria: str = Field(default="Outros", max_length=80)
    descricao: str = Field(default="", max_length=1000)
    status: Literal["Vigente", "Vencido", "Substituído", "Em revisão"] = "Vigente"
    validade: Day | None = None
    inicio_vigencia: Day | None = None
    versao: str = Field(default="", max_length=60)


def _doc_preview(ctx, args: OrganizeDocArgs):
    from app.services import suppliers as svc
    if args.categoria not in svc.CATEGORIES:
        raise ToolError("Categoria inválida. Use: " + ", ".join(svc.CATEGORIES))
    s = _scope_supplier(ctx, args.fornecedor_id)
    return f"Organizar documento do fornecedor {s.name}: categoria {args.categoria}, situação {args.status}"


def organize_doc_tool(ctx, args: OrganizeDocArgs):
    from app.routers import suppliers as routes
    s = _scope_supplier(ctx, args.fornecedor_id)
    body = routes.DocumentInput(
        category=args.categoria, description=args.descricao, status=args.status,
        valid_until=args.validade, start_date=args.inicio_vigencia, version=args.versao,
    )
    row = _http(lambda: routes.organize(s.id, args.documento_id, body, ctx.db, ctx.auth))
    return {"id": row["id"], "fornecedor": s.name, "documento": row["data"], "link": supplier_link(s.id)}


class LinkPlannerArgs(Args):
    fornecedor_id: uuid.UUID
    atividade_id: uuid.UUID


def _link_planner_preview(ctx, args: LinkPlannerArgs):
    s = _scope_supplier(ctx, args.fornecedor_id)
    return f"Vincular tarefa do Planner ({args.atividade_id}) ao fornecedor {s.name}"


def link_planner_tool(ctx, args: LinkPlannerArgs):
    from app.routers import suppliers as routes
    res = _http(lambda: routes.planner_link(args.fornecedor_id, routes.PlannerLinkInput(activity_id=args.atividade_id), ctx.db, ctx.auth))
    return {**res, "link": supplier_link(args.fornecedor_id)}


def supplier_tools() -> list[Tool]:
    return [
        Tool("detectar_duplicatas_fornecedor", "Verifica se já existe fornecedor semelhante na organização por CNPJ, site ou nome.",
             DuplicateCheckArgs, "read", check_duplicates_tool, "Verificando duplicidade"),
        Tool("cadastrar_fornecedor", "Cadastra um novo fornecedor completo no PRM (valida CNPJ, UF, e-mails e duplicidade). Sempre pede confirmação.",
             CreateSupplierArgs, "write", create_supplier_tool, "Preparando cadastro de fornecedor", _create_supplier_preview, always_confirm=True),
        Tool("editar_fornecedor", "Edita qualquer campo cadastral de um fornecedor existente (razão social, nome fantasia, CNPJ, endereço, "
             "telefone, e-mail, site, responsável, condições comerciais) mostrando antes → depois. Sempre pede confirmação.",
             EditSupplierArgs, "write", edit_supplier_tool, "Preparando edição de fornecedor", _edit_supplier_preview, always_confirm=True),
        Tool("atualizar_ficha_comercial_fornecedor", "Atualiza campos da ficha comercial do fornecedor (país ISO, região, BUs, fonte/evento, "
             "classificação, importância, potencial, status de relacionamento, fase, comentários).",
             CommercialUpdateArgs, "write", update_commercial_tool, "Preparando ficha comercial", _commercial_preview),
        Tool("gerenciar_contato_fornecedor", "Cadastra ou atualiza um contato do fornecedor (nome, cargo, tipo, e-mail, telefone, WhatsApp, principal).",
             ManageContactArgs, "write", manage_contact_tool, "Preparando contato do fornecedor", _contact_preview),
        Tool("gerenciar_tarefa_fornecedor", "Cria ou atualiza uma tarefa interna de follow-up dentro da ficha do fornecedor.",
             ManageSupplierTaskArgs, "write", manage_supplier_task_tool, "Preparando tarefa do fornecedor", _supplier_task_preview),
        Tool("atualizar_etapa_ou_responsavel_fornecedor", "Altera etapa do funil, responsável ou próxima ação de um fornecedor.",
             QuickStageOwnerArgs, "write", quick_stage_owner_tool, "Preparando alteração do fornecedor", _quick_stage_preview, always_confirm=True),
        Tool("avaliar_ou_aprovar_fornecedor", "Atualiza o checklist de avaliação ou aprova um fornecedor em análise para a Base ativa (gestores).",
             AnalyzeOrApproveArgs, "write", analyze_or_approve_tool, "Preparando avaliação/aprovação", _analyze_approve_preview, always_confirm=True),
        Tool("arquivar_ou_restaurar_fornecedor", "Arquiva ou restaura um fornecedor do PRM (com motivo auditado). Sempre pede confirmação.",
             ArchiveRestoreArgs, "write", archive_restore_tool, "Preparando arquivamento", _archive_restore_preview, always_confirm=True),
        Tool("organizar_documento_fornecedor", "Atualiza categoria, validade e situação de um documento anexado ao fornecedor.",
             OrganizeDocArgs, "write", organize_doc_tool, "Preparando atualização de documento", _doc_preview),
        Tool("vincular_tarefa_planner_fornecedor", "Liga uma tarefa existente do Planner a um fornecedor.",
             LinkPlannerArgs, "write", link_planner_tool, "Vinculando tarefa", _link_planner_preview),
    ]
