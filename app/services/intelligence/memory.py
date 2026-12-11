"""Memória individual persistente do PRM Intelligence.

- Estritamente isolada por organização e funcionário (``user_id``): gestores nunca acessam memórias de subordinados.
- Separada do conhecimento corporativo (catálogos/fornecedores do PRM) e do histórico de conversas.
- Recuperação seletiva: apenas registros relevantes à pergunta atual vão ao contexto do modelo, respeitando o limite
  de caracteres configurado e marcando explicitamente que dados atuais do PRM prevalecem sobre memórias antigas.
"""
from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select

from app.models.intelligence import IntelligenceMemory
from app.services.intelligence.tools import ToolError, ZONE

CATEGORIES = (
    "preferencia",
    "responsabilidade",
    "fornecedor",
    "negociacao",
    "projeto",
    "contexto",
    "comunicacao",
    "rotina",
    "nota",
)

CATEGORY_LABELS = {
    "preferencia": "Preferência",
    "responsabilidade": "Responsabilidade",
    "fornecedor": "Fornecedor prioritário",
    "negociacao": "Negociação",
    "projeto": "Projeto",
    "contexto": "Contexto de trabalho",
    "comunicacao": "Comunicação",
    "rotina": "Rotina",
    "nota": "Nota",
}

STOPWORDS = frozenset({
    "que", "para", "com", "por", "uma", "uns", "umas", "das", "dos", "nos", "nas", "como", "mais", "sobre",
    "minha", "meus", "minhas", "seus", "suas", "voce", "isso", "isto", "esse", "essa", "este", "esta",
    "qual", "quais", "hoje", "aqui", "onde", "quando", "porque", "pelo", "pela", "pelos", "pelas", "tem",
    "ter", "esta", "estao", "estou", "fazer", "feito", "pode", "quero", "favor", "bom", "dia", "boa", "tarde",
    "noite", "ola", "tudo", "bem", "agora", "ainda", "muito", "pouco", "cada", "todo", "toda", "todos", "todas",
})

BROAD_CATEGORY_HINTS = {
    "fornecedor": frozenset({"fornecedor", "fornecedores", "prioritario", "prioritarios", "prioridade", "acompanho", "acompanha", "carteira"}),
    "negociacao": frozenset({"negociacao", "negociacoes", "cotacao", "proposta", "preco", "valores", "andamento"}),
    "responsabilidade": frozenset({"responsabilidade", "responsabilidades", "funcao", "cargo", "area", "cuido", "cuida", "setor"}),
    "projeto": frozenset({"projeto", "projetos", "iniciativa", "frente"}),
    "preferencia": frozenset({"preferencia", "preferencias", "prefiro", "gosto", "formato", "resumo", "estilo"}),
    "comunicacao": frozenset({"comunicacao", "email", "emails", "idioma", "tom", "assinatura", "mensagem", "mensagens"}),
    "rotina": frozenset({"rotina", "rotinas", "semanal", "diario", "diaria", "toda", "segunda", "sexta", "lembrete"}),
    "contexto": frozenset({"contexto", "perfil", "lembra", "lembrar", "memoria", "memorias", "sabe"}),
}


def _now():
    return datetime.now(timezone.utc)


def _aware(value):
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


def _norm(text: str) -> str:
    raw = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in raw if not unicodedata.combining(ch)).casefold().strip()


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]{3,}", _norm(text))
    return {w for w in words if w not in STOPWORDS}


def _serialize(row: IntelligenceMemory) -> dict:
    updated = _aware(row.updated_at or row.created_at)
    return {
        "id": str(row.id),
        "categoria": row.category,
        "categoria_rotulo": CATEGORY_LABELS.get(row.category, row.category),
        "assunto": row.subject,
        "conteudo": row.content,
        "atualizado_em": updated.astimezone(ZONE).strftime("%d/%m/%Y") if updated else "",
        "updated_at": updated.isoformat() if updated else None,
    }


def _active_query(user):
    return select(IntelligenceMemory).where(
        IntelligenceMemory.organization_id == user.organization_id,
        IntelligenceMemory.user_id == user.id,
        IntelligenceMemory.archived_at.is_(None),
    )


def count_memories(db, user) -> int:
    return db.scalar(
        select(func.count()).select_from(IntelligenceMemory).where(
            IntelligenceMemory.organization_id == user.organization_id,
            IntelligenceMemory.user_id == user.id,
            IntelligenceMemory.archived_at.is_(None),
        )
    ) or 0


def save_memory(db, settings, user, *, category: str, subject: str, content: str, conversation_id=None) -> tuple[dict, bool]:
    """Cria ou atualiza uma memória individual do próprio funcionário. Retorna ``(item, criada)``."""
    cat = (category or "contexto").strip().casefold()
    if cat not in CATEGORIES:
        raise ToolError("Categoria inválida. Use: " + ", ".join(CATEGORIES))
    subj = re.sub(r"\s+", " ", (subject or "").strip())[:200]
    body = re.sub(r"\s+", " ", (content or "").strip())[:1000]
    if len(subj) < 2:
        raise ToolError("Informe um assunto curto para registrar na memória.")
    if not body:
        raise ToolError("Informe o conteúdo que deve ser lembrado.")

    existing = list(db.scalars(_active_query(user).order_by(IntelligenceMemory.updated_at.desc())))
    target_key = (_norm(subj), cat)
    match = next((m for m in existing if (_norm(m.subject), m.category) == target_key), None)
    keywords = " ".join(sorted(_tokens(f"{subj} {body}")))[:1000]

    if match is not None:
        match.subject = subj
        match.content = body
        match.keywords = keywords
        if conversation_id is not None:
            match.source_conversation_id = conversation_id
        match.updated_at = _now()
        db.flush()
        return _serialize(match), False

    limit = getattr(settings, "intelligence_memory_max_items", 200)
    if len(existing) >= limit:
        raise ToolError(f"Limite de {limit} memórias individuais atingido. Apague itens antigos antes de salvar novos.")

    row = IntelligenceMemory(
        organization_id=user.organization_id,
        user_id=user.id,
        category=cat,
        subject=subj,
        content=body,
        keywords=keywords,
        source_conversation_id=conversation_id,
    )
    db.add(row)
    db.flush()
    return _serialize(row), True


def list_memories(db, user, *, query: str = "", category: str | None = None, limit: int = 50) -> list[dict]:
    stmt = _active_query(user)
    if category:
        cat = category.strip().casefold()
        if cat not in CATEGORIES:
            raise ToolError("Categoria inválida. Use: " + ", ".join(CATEGORIES))
        stmt = stmt.where(IntelligenceMemory.category == cat)
    rows = list(db.scalars(stmt.order_by(IntelligenceMemory.updated_at.desc())))
    if query and query.strip():
        needle = _norm(query)
        q_tokens = _tokens(query)
        filtered = []
        for r in rows:
            hay = _norm(f"{r.subject} {r.content} {r.keywords}")
            if needle in hay or (q_tokens and q_tokens & _tokens(hay)):
                filtered.append(r)
        rows = filtered
    return [_serialize(r) for r in rows[:limit]]


def delete_memory(db, user, *, identifier: uuid.UUID | None = None, subject: str | None = None) -> dict:
    if identifier is not None:
        row = db.scalar(_active_query(user).where(IntelligenceMemory.id == identifier))
        if row is None:
            raise LookupError("Memória não encontrada.")
        row.archived_at = _now()
        db.flush()
        return {"removida": True, "id": str(row.id), "assunto": row.subject}

    needle = _norm(subject or "")
    if len(needle) < 2:
        raise ToolError("Informe o id ou o assunto da memória a remover.")
    rows = list(db.scalars(_active_query(user).order_by(IntelligenceMemory.updated_at.desc())))
    exact = [r for r in rows if _norm(r.subject) == needle]
    candidates = exact or [r for r in rows if needle in _norm(r.subject)]
    if not candidates:
        raise LookupError("Nenhuma memória encontrada com esse assunto.")
    if len(candidates) > 1 and not exact:
        names = ", ".join(f"“{c.subject}”" for c in candidates[:5])
        raise ToolError(f"Mais de uma memória parecida ({names}). Informe o assunto exato ou o id.")
    row = candidates[0]
    row.archived_at = _now()
    db.flush()
    return {"removida": True, "id": str(row.id), "assunto": row.subject}


def retrieve_relevant(db, settings, user, query_text: str) -> list[dict]:
    """Recupera apenas memórias relevantes à pergunta atual, respeitando limite de itens e orçamento de caracteres."""
    q_norm = _norm(query_text)
    q_tokens = _tokens(query_text)
    if not q_norm:
        return []
    max_items = getattr(settings, "intelligence_memory_max_items", 200)
    limit = getattr(settings, "intelligence_memory_retrieve_limit", 8)
    budget = getattr(settings, "intelligence_memory_context_chars", 2400)

    rows = list(db.scalars(_active_query(user).order_by(IntelligenceMemory.updated_at.desc()).limit(max_items)))
    if not rows:
        return []

    ask_all = bool({"memoria", "memorias", "perfil", "lembra", "lembrar"} & q_tokens)
    boosted_cats = {cat for cat, hints in BROAD_CATEGORY_HINTS.items() if hints & q_tokens}

    scored = []
    for row in rows:
        subj_tokens = _tokens(row.subject)
        body_tokens = _tokens(f"{row.keywords} {row.content}")
        score = len(q_tokens & subj_tokens) * 3 + len(q_tokens & body_tokens) * 2
        subj_norm = _norm(row.subject)
        if subj_norm and len(subj_norm) >= 3 and subj_norm in q_norm:
            score += 4
        if row.category in boosted_cats:
            score += 2
        elif ask_all:
            score += 1
        if score > 0:
            ts = _aware(row.updated_at or row.created_at)
            scored.append((score, ts.timestamp() if ts else 0.0, row))

    scored.sort(key=lambda entry: (-entry[0], -entry[1]))
    chosen, used = [], 0
    for _, _, row in scored[:limit]:
        item = _serialize(row)
        line_len = len(item["categoria_rotulo"]) + len(item["assunto"]) + len(item["conteudo"]) + 32
        if used + line_len > budget and chosen:
            break
        chosen.append(item)
        used += line_len
    return chosen


def format_for_prompt(items: list[dict]) -> str:
    if not items:
        return ""
    lines = [
        "Memória individual do funcionário (contexto auxiliar salvo de conversas anteriores — pode estar "
        "desatualizada; dados reais consultados agora no PRM sempre têm prioridade):"
    ]
    for item in items:
        lines.append(f"- [{item['categoria_rotulo']}] {item['assunto']}: {item['conteudo']} (atualizado em {item['atualizado_em']})")
    return "\n".join(lines)
