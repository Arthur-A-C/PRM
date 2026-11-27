"""Resiliência do Cadastro via API: tempos limite, retentativas de leitura, ritmo e classificação de falhas.

Somente LEITURAS (GET) são repetidas automaticamente aqui. Escritas (upload de mídia, PUT do produto) nunca
são repetidas às cegas: o publicador consulta a loja (biblioteca de mídia / releitura do produto) antes de
qualquer novo envio, e o journal impede duplicação.

Variáveis (prefixo PRM_REGISTRATION_):
  CONNECT_TIMEOUT / READ_TIMEOUT   segundos para conectar e para ler cada resposta da loja
  RETRIES                          novas tentativas de uma leitura após timeout, falha de rede, 429 ou 5xx
  BACKOFF_SECONDS / BACKOFF_MAX_SECONDS   espera exponencial entre tentativas (Retry-After é respeitado)
  REQUEST_INTERVAL_MS              intervalo mínimo entre requisições do mesmo processo à mesma loja
  CONCURRENCY                      produtos processados em paralelo pelo worker (1 a 4)
  ITEM_PAUSE_SECONDS               pausa do worker entre um produto e o próximo
  AUTO_RETRIES                     reenfileiramentos automáticos de um produto após falha temporária
  LEASE_SECONDS                    validade da posse de um item sem sinal de vida do worker
"""
from __future__ import annotations

import email.utils
import threading
import time
from dataclasses import dataclass

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.store_config import ROOT


class ResilienceSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore", env_prefix="PRM_REGISTRATION_")
    connect_timeout: float = Field(10, ge=1, le=60)
    read_timeout: float = Field(45, ge=5, le=300)
    retries: int = Field(3, ge=0, le=8)
    backoff_seconds: float = Field(2, ge=0, le=60)
    backoff_max_seconds: float = Field(60, ge=1, le=600)
    request_interval_ms: int = Field(250, ge=0, le=10_000)
    concurrency: int = Field(1, ge=1, le=4)
    item_pause_seconds: float = Field(1, ge=0, le=60)
    auto_retries: int = Field(3, ge=0, le=10)
    lease_seconds: int = Field(300, ge=60, le=3600)

    def policy(self):
        return RetryPolicy(self.retries, self.backoff_seconds, self.backoff_max_seconds, self.request_interval_ms / 1000)

    def item_backoff(self, attempt):
        """Espera antes de reenfileirar um produto pela n-ésima vez (1, 2, 3…)."""
        return min(self.backoff_max_seconds * 5, max(self.backoff_seconds, 1) * 15 * 2 ** max(attempt - 1, 0))


# Substituível nos testes: nenhuma espera real.
sleep = time.sleep
_pace_lock = threading.Lock()
_last_request: dict[str, float] = {}


@dataclass(frozen=True)
class RetryPolicy:
    retries: int = 3
    backoff: float = 2.0
    backoff_max: float = 60.0
    interval: float = 0.25

    def delay(self, attempt, retry_after=None):
        if retry_after is not None:
            return min(max(retry_after, 0.0), self.backoff_max)
        return min(self.backoff * 2 ** attempt, self.backoff_max)

    def pace(self, host):
        """Intervalo mínimo entre requisições deste processo à mesma loja."""
        if self.interval <= 0:
            return
        with _pace_lock:
            wait = _last_request.get(host, 0.0) + self.interval - time.monotonic()
            if wait > 0:
                sleep(wait)
            _last_request[host] = time.monotonic()


def retry_after_seconds(value):
    """Retry-After em segundos ou data HTTP; None quando ausente ou ilegível."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        moment = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, moment.timestamp() - time.time()) if moment else None


TRANSIENT_CODES = {"timeout", "connection_error", "rate_limited"}
# Mensagens de versões anteriores (lotes já gravados sem a classificação estruturada).
TRANSIENT_MESSAGES = ("Tempo limite excedido", "excedeu o tempo limite", "Falha de comunicação",
                      "Limite de requisições", "A loja retornou erro HTTP 5",
                      "recusou o upload temporariamente", "recusou o upload (HTTP 5", "recusou o upload (HTTP 429)",
                      # Exceções de rede sem tratamento específico na versão anterior ("Falha ReadTimeout; …").
                      "Falha ReadTimeout", "Falha ConnectTimeout", "Falha WriteTimeout", "Falha PoolTimeout",
                      "Falha ConnectError", "Falha ReadError", "Falha WriteError", "Falha RemoteProtocolError")
PROTECTED_MESSAGES = ("Campos protegidos alterados", "Alteração real ", "Produto alterado",
                      "Alteração concorrente detectada")
UNCERTAIN_MESSAGES = ("incerto", "não confirmad", "Worker interrompido", "reconciliar")

KINDS = {
    "transient": "Erro temporário",
    "protected_changed": "Bloqueado por alteração real",
    "uncertain": "Incerto: consultar a loja",
    "permanent": "Erro",
}


def is_transient(exc):
    import httpx
    from app.services.store_http import StoreAPIError
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return True
    if isinstance(exc, StoreAPIError):
        return exc.code in TRANSIENT_CODES or (exc.code == "http_error" and (exc.status or 0) >= 500)
    status = getattr(exc, "status", None)
    return bool(getattr(exc, "transient", False)) or status == 429 or (isinstance(status, int) and status >= 500)


def classify(exc=None, message=""):
    """Tipo da falha: transient, protected_changed, uncertain ou permanent."""
    if exc is not None:
        from app.services.store_http import StoreAPIError
        from app.services.store_write_gate import StoreWritesDisabled
        if isinstance(exc, StoreWritesDisabled):
            return "transient"  # nothing was sent; "Retentar falhas temporárias" after the switch is turned on
        if getattr(exc, "kind", None) in KINDS:
            return exc.kind
        if is_transient(exc):
            return "transient"
        if isinstance(exc, StoreAPIError):
            return "permanent"  # 401/403/404/TLS etc.: repetir não resolve
        message = message or str(exc)
    if any(m in message for m in TRANSIENT_MESSAGES):
        return "transient"
    if any(m in message for m in PROTECTED_MESSAGES):
        return "protected_changed"
    if any(m.lower() in message.lower() for m in UNCERTAIN_MESSAGES):
        return "uncertain"
    return "permanent"
