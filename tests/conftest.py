"""Garantias globais da suíte: nenhuma conexão de rede real e travas de loja explícitas.

* Toda conexão TCP/UDP para fora da máquina falha com RuntimeError: lojas, Brave, Anthropic e sites de
  fornecedores só podem ser exercitados com httpx.MockTransport ou monkeypatch. Loopback continua liberado.
* As travas de escrita nas lojas (PRM_PUBLISH_ENABLED, PRM_REMOVAL_PRODUCTION_ALLOWED) ficam LIGADAS por
  padrão nos testes, porque toda escrita aqui vai para um MockTransport; os testes da trava as desligam.
"""

import ipaddress
import socket

import pytest

_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _is_local(address) -> bool:
    if not isinstance(address, tuple):  # AF_UNIX etc.
        return True
    host = str(address[0])
    if host in {"localhost", ""}:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _guarded(real):
    def connect(sock, address):
        if not _is_local(address):
            raise RuntimeError(f"Conexão de rede real bloqueada nos testes: {address!r}")
        return real(sock, address)
    return connect


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _guarded(_real_connect))
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded(_real_connect_ex))


@pytest.fixture(autouse=True)
def _store_writes_enabled_for_mocks(monkeypatch):
    monkeypatch.setenv("PRM_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("PRM_REMOVAL_PRODUCTION_ALLOWED", "true")
    # Testes legados exercitam aprovação e execução pela mesma pessoa; os testes de quatro olhos religam a regra.
    monkeypatch.setenv("PRM_STORE_FOUR_EYES", "false")


@pytest.fixture(autouse=True)
def _store_waits_are_recorded_not_slept(monkeypatch):
    """Retentativas e ritmo do Cadastro via API nunca dormem nos testes; as esperas pedidas ficam registradas."""
    from app.services import store_resilience
    waits = []
    monkeypatch.setattr(store_resilience, "sleep", waits.append)
    return waits
