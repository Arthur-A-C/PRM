"""Adaptador de provedores de IA.

O motor (``engine``) só conhece esta interface neutra: ``open_session(system, history)`` devolve uma sessão que
faz um turno do modelo (com streaming de texto) e recebe resultados de ferramentas. O formato nativo das
mensagens fica dentro de cada provedor. Para usar outro provedor (OpenAI, Gemini, modelo local), basta
implementar ``Provider``/``ProviderSession`` e registrá-lo em ``make_provider``.

Hoje existe apenas o provedor Claude (SDK oficial ``anthropic``, Messages API com tool use e streaming).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Callable, Protocol


class ProviderUnavailable(Exception):
    """Provedor sem configuração (chave, modelo) ou desconhecido."""


class ProviderError(Exception):
    """Falha ao falar com o provedor (rede, limite, recusa). A mensagem é segura para o funcionário."""


@dataclass
class ToolSpec:
    name: str
    description: str
    schema: dict


@dataclass
class ToolCall:
    id: str
    name: str
    input: object


@dataclass
class TurnResult:
    text: str
    tool_calls: list[ToolCall]
    stop_reason: str
    usage: dict = field(default_factory=dict)
    model: str = ""


class ProviderSession(Protocol):
    def turn(self, on_text: Callable[[str], None]) -> TurnResult: ...

    def add_tool_results(self, results: list[tuple[str, dict, bool]]) -> None: ...

    def add_tools(self, new_tools: list[ToolSpec]) -> list[str]: ...


class Provider(Protocol):
    name: str
    model: str

    def open_session(self, system: str, history: list[dict], tools: list[ToolSpec]) -> ProviderSession: ...


# ------------------------------------------------------------------------------------------------ Claude

def anthropic_key(settings) -> str:
    key = settings.intelligence_api_key.get_secret_value().strip()
    if not key and settings.intelligence_allow_shared_key:
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    return key


class AnthropicProvider:
    name = "anthropic"
    FALLBACK_BETA = "server-side-fallback-2026-07-01"

    def __init__(self, settings, client=None):
        import anthropic
        self.settings = settings
        self.model = settings.intelligence_model.strip()
        if client is None:
            key = anthropic_key(settings)
            if not key or not self.model:
                raise ProviderUnavailable("PRM Intelligence sem chave de API ou modelo configurado.")
            client = anthropic.Anthropic(api_key=key, timeout=settings.intelligence_timeout_seconds,
                                         max_retries=settings.intelligence_max_retries)
        self.client = client

    def open_session(self, system, history, tools):
        return AnthropicSession(self, system, history, tools)


class AnthropicSession:
    def __init__(self, provider, system, history, tools):
        self.provider = provider
        # Ordem estável (ferramentas → system) e cache no system: o prefixo se repete em todas as rodadas e conversas.
        self.system = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        self.tools = [{"name": t.name, "description": t.description, "input_schema": t.schema, "eager_input_streaming": True}
                      for t in tools]
        self.messages = [{"role": m["role"], "content": _native(m["content"])} for m in history]

    def _stream(self):
        p, s = self.provider, self.provider.settings
        kwargs = dict(model=p.model, max_tokens=s.intelligence_max_output_tokens, system=self.system, tools=self.tools,
                      messages=self.messages, thinking={"type": "adaptive"})
        if s.intelligence_effort.strip():
            kwargs["output_config"] = {"effort": s.intelligence_effort.strip()}
        if s.intelligence_fallbacks:
            return p.client.beta.messages.stream(**kwargs, betas=[AnthropicProvider.FALLBACK_BETA], fallbacks="default")
        return p.client.messages.stream(**kwargs)

    def turn(self, on_text):
        import anthropic
        for attempt in range(3):
            pieces = []
            try:
                with self._stream() as stream:
                    for event in stream:
                        if event.type == "text":
                            pieces.append(event.text)
                            on_text(event.text)
                    message = stream.get_final_message()
                break
            except ValueError:
                # JSON de ferramenta que o SDK não conseguiu ler: repete o turno (limitado).
                if attempt == 2:
                    raise ProviderError("A IA devolveu uma chamada de ferramenta ilegível. Tente reformular o pedido.")
            except anthropic.RateLimitError as exc:
                raise ProviderError("Limite de uso da API de IA atingido. Tente novamente em alguns minutos.") from exc
            except anthropic.AuthenticationError as exc:
                raise ProviderError("A chave da API de IA foi recusada. Avise o administrador do PRM.") from exc
            except anthropic.NotFoundError as exc:
                raise ProviderError("O modelo de IA configurado não está disponível nesta conta. Avise o administrador.") from exc
            except anthropic.APIStatusError as exc:
                raise ProviderError(f"O serviço de IA respondeu com erro ({exc.status_code}). Tente novamente.") from exc
            except anthropic.APIConnectionError as exc:
                raise ProviderError("Sem conexão com o serviço de IA. Tente novamente.") from exc
        self.messages.append({"role": "assistant", "content": message.content})
        usage = getattr(message, "usage", None)
        usage = {k: getattr(usage, k, None) or 0 for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                                          "cache_creation_input_tokens")} if usage else {}
        calls = [ToolCall(b.id, b.name, b.input) for b in message.content if getattr(b, "type", "") == "tool_use"]
        stop = message.stop_reason or ""
        if stop == "max_tokens" and calls:
            raise ProviderError("A resposta da IA foi cortada no meio de uma ação; nada foi executado. Peça de novo, em partes.")
        if stop == "refusal":
            calls = []
        return TurnResult(text="".join(pieces), tool_calls=calls, stop_reason=stop, usage=usage, model=getattr(message, "model", "") or "")

    def add_tool_results(self, results):
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call_id, "content": json.dumps(payload, ensure_ascii=False, default=str),
             **({"is_error": True} if is_error else {})} for call_id, payload, is_error in results]})

    def add_tools(self, new_tools: list[ToolSpec]) -> list[str]:
        existing = {t["name"] for t in self.tools}
        added: list[str] = []
        for t in new_tools or []:
            if t.name in existing:
                continue
            existing.add(t.name)
            self.tools.append({"name": t.name, "description": t.description, "input_schema": t.schema, "eager_input_streaming": True})
            added.append(t.name)
        return added


def _native(content):
    """Partes neutras do motor -> blocos da Messages API (anexos viram image/document)."""
    if isinstance(content, str):
        return content
    out = []
    for part in content:
        if part.get("type") != "attachment":
            out.append(part)
        elif part["kind"] == "image":
            out.append({"type": "image", "source": {"type": "base64", "media_type": part["media_type"], "data": part["data"]}})
        elif part["kind"] == "pdf":
            out.append({"type": "document", "title": part["name"][:200],
                        "source": {"type": "base64", "media_type": "application/pdf", "data": part["data"]}})
        else:
            out.append({"type": "document", "title": part["name"][:200],
                        "source": {"type": "text", "media_type": "text/plain", "data": part.get("text") or "(sem texto)"}})
    return out


def make_provider(settings, client=None) -> Provider:
    name = (settings.intelligence_provider or "anthropic").strip().lower()
    if name == "anthropic":
        return AnthropicProvider(settings, client)
    raise ProviderUnavailable(f"Provedor de IA '{name}' não suportado. Implemente-o em app/services/intelligence/providers.py.")
