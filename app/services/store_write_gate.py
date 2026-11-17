"""Trava global de escrita nas lojas reais (WooCommerce/WordPress).

Verificada imediatamente antes de cada gravação ser marcada como "enviando" no journal, em TODOS os fluxos:
publicação/cadastro (StagingPublisher.upload/execute/rollback) e remoção/restauração (RemovalExecutor).
Assim a trava nunca deixa uma operação em estado incerto: o item só fica bloqueado e pode ser repetido depois
de ligar a variável.

  PRM_PUBLISH_ENABLED=true             libera envio de mídia/arquivos e vínculos de cadastro (e o desfazer)
  PRM_REMOVAL_PRODUCTION_ALLOWED=true  libera remoção e restauração de vínculos

Qualquer outro valor (inclusive ausente) mantém a escrita desligada. Leituras (prévias, Dry Run, preflight)
continuam funcionando com a trava desligada.
"""

from __future__ import annotations

import os

SWITCHES = {
    "publish": "PRM_PUBLISH_ENABLED",
    "removal": "PRM_REMOVAL_PRODUCTION_ALLOWED",
}


class StoreWritesDisabled(ValueError):
    """Escrita nas lojas desligada por configuração; nada foi enviado."""


def enabled(kind: str) -> bool:
    return os.environ.get(SWITCHES[kind], "").strip().lower() == "true"


def require(kind: str) -> None:
    if not enabled(kind):
        raise StoreWritesDisabled(
            f"Gravação nas lojas desligada ({SWITCHES[kind]}=false); nada foi enviado. "
            "Um administrador precisa liberar a escrita no servidor."
        )
