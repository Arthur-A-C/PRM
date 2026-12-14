"""Consumo do PRM Intelligence: tokens e custo estimado por resposta, por funcionário e por período.

O custo é uma ESTIMATIVA a partir da tabela de preços (US$ por milhão de tokens). A fatura real é a do painel da
Anthropic. Cada resposta grava o custo calculado no momento, então mudar a tabela não reescreve o histórico.
"""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone

from sqlalchemy import select

from app.models.intelligence import IntelligenceMessage
from app.services.intelligence.tools import ZONE

# US$ por milhão de tokens (preços públicos da Anthropic; conferir no painel antes de decisões de orçamento).
PRICES = {
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00},
    "claude-opus-5-5": {"input": 4.00, "output": 20.00},
    "claude-sonnet-5": {"input": 2.00, "output": 10.00},
    "claude-opus-5": {"input": 5.00, "output": 25.00},
    "claude-haiku-4-5": {"input": 1.00, "output": 5.00},
}
CACHE_READ, CACHE_WRITE = 0.10, 1.25  # multiplicadores sobre o preço de entrada
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def price_table(settings):
    table = dict(PRICES)
    raw = (getattr(settings, "intelligence_prices_json", "") or "").strip()
    if raw:
        try:
            for model, value in json.loads(raw).items():
                table[model] = {"input": float(value["input"]), "output": float(value["output"])}
        except (ValueError, KeyError, TypeError, AttributeError):
            pass  # tabela inválida: mantém a interna (o erro aparece como custo "sem preço" só se o modelo faltar)
    return table


def _price(settings, model):
    table = price_table(settings)
    if model in table:
        return table[model]
    for name, value in table.items():  # ids com sufixo de data ("claude-haiku-4-5-20251001")
        if model.startswith(name):
            return value
    return None


def cost(settings, model, usage) -> float | None:
    price = _price(settings, model or "")
    if price is None:
        return None
    per = lambda n, rate: (n or 0) * rate / 1_000_000
    return round(per(usage.get("input_tokens"), price["input"]) + per(usage.get("output_tokens"), price["output"])
                 + per(usage.get("cache_read_input_tokens"), price["input"] * CACHE_READ)
                 + per(usage.get("cache_creation_input_tokens"), price["input"] * CACHE_WRITE), 6)


def _bounds(start, end):
    return (datetime.combine(start, time.min, ZONE).astimezone(timezone.utc),
            datetime.combine(end + timedelta(days=1), time.min, ZONE).astimezone(timezone.utc))


def report(db, organization_id, start, end, user_id=None):
    """Totais por funcionário no período (dias no horário de Brasília). ``user_id`` restringe a uma pessoa."""
    from app.models import User
    lower, upper = _bounds(start, end)
    query = select(IntelligenceMessage).where(IntelligenceMessage.organization_id == organization_id,
                                              IntelligenceMessage.role.in_(("user", "assistant")),
                                              IntelligenceMessage.created_at >= lower, IntelligenceMessage.created_at < upper)
    if user_id:
        query = query.where(IntelligenceMessage.user_id == user_id)
    rows = {}
    categories = {}
    for message in db.scalars(query):
        entry = rows.setdefault(str(message.user_id), {"perguntas": 0, "respostas": 0, "custo_usd": 0.0, "sem_preco": 0, "modelos": {},
                                                       **{k: 0 for k in USAGE_KEYS}})
        if message.role == "user":
            entry["perguntas"] += 1
            continue
        data = message.data or {}
        cat = data.get("category") or "conversa"
        c_entry = categories.setdefault(cat, {"respostas": 0, "custo_usd": 0.0, **{k: 0 for k in USAGE_KEYS}})
        c_entry["respostas"] += 1
        entry["respostas"] += 1
        for key in USAGE_KEYS:
            val = int((data.get("usage") or {}).get(key) or 0)
            entry[key] += val
            c_entry[key] += val
        if data.get("cost_usd") is None and (data.get("usage") or {}):
            entry["sem_preco"] += 1
        msg_cost = float(data.get("cost_usd") or 0)
        entry["custo_usd"] = round(entry["custo_usd"] + msg_cost, 6)
        c_entry["custo_usd"] = round(c_entry["custo_usd"] + msg_cost, 6)
        if data.get("model"):
            entry["modelos"][data["model"]] = entry["modelos"].get(data["model"], 0) + 1
    names = {str(u.id): u.name for u in db.scalars(select(User).where(User.organization_id == organization_id))}
    people = [{"funcionario_id": key, "funcionario": names.get(key, "—"), **value} for key, value in rows.items()]
    people.sort(key=lambda p: -p["custo_usd"])
    total = {k: sum(p[k] for p in people) for k in ("perguntas", "respostas", *USAGE_KEYS)}
    total["custo_usd"] = round(sum(p["custo_usd"] for p in people), 6)
    return {"periodo": [start.isoformat(), end.isoformat()], "total": total, "funcionarios": people,
            "por_categoria": categories,
            "observacao": "Custo estimado pela tabela de preços do PRM; a cobrança real é a do painel da Anthropic."}
