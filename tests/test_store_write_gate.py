"""Travas de escrita nas lojas e regra de quatro olhos na remoção."""

import httpx
import pytest

from registration_identity_fixture import mocked_registration_identity  # noqa: F401 (fixture)
from test_store_publish import Shop, policy, preview, settings  # noqa: F401 (fixtures)

from app.services import store_removal_production as production
from app.services import store_write_gate
from app.services.store_registration_jobs import Jobs, process_one

pytestmark = pytest.mark.usefixtures("mocked_registration_identity")


@pytest.mark.parametrize("value", ["", "false", "0", "yes", "TRUE "])
def test_gate_only_opens_with_exact_true(monkeypatch, value):
    monkeypatch.setenv("PRM_PUBLISH_ENABLED", value)
    if value.strip().lower() == "true":
        store_write_gate.require("publish")
    else:
        with pytest.raises(store_write_gate.StoreWritesDisabled):
            store_write_gate.require("publish")


def test_removal_gate_is_independent(monkeypatch):
    monkeypatch.setenv("PRM_PUBLISH_ENABLED", "true")
    monkeypatch.delenv("PRM_REMOVAL_PRODUCTION_ALLOWED", raising=False)
    with pytest.raises(store_write_gate.StoreWritesDisabled):
        store_write_gate.require("removal")


def test_confirmed_publication_sends_nothing_while_switch_is_off(monkeypatch, policy, settings):
    jobs = Jobs(policy)
    shop = Shop()
    identifier = preview(jobs, settings, shop)
    jobs.approve(identifier, "org", "owner")
    jobs.confirm(identifier, "org", "owner", settings, confirmed=True)
    monkeypatch.setenv("PRM_PUBLISH_ENABLED", "false")
    process_one(Jobs(policy), settings, httpx.MockTransport(shop.handle))
    item = jobs.detail(identifier, "org", "owner")["items"][0]
    assert item["state"] != "done"
    assert shop.uploads == 0 and shop.puts == 0
    assert all(method in {"GET", "OPTIONS"} for method in shop.calls)


def test_four_eyes_blocks_self_approved_removal_execution(monkeypatch):
    monkeypatch.setattr(production, "user_may", lambda *args: True)
    monkeypatch.setenv("PRM_STORE_FOUR_EYES", "true")
    with pytest.raises(production.PermissionDenied):
        production.check_approval(None, "ana", "org", "choice", "ana", "execute")
    assert production.check_approval(None, "ana", "org", "choice", "bruno", "execute") is False
    # Restaurar (desfazer) continua possível pela mesma pessoa, para não travar a recuperação.
    assert production.check_approval(None, "ana", "org", "choice", "ana", "restore") is True


def test_four_eyes_can_be_disabled_explicitly(monkeypatch):
    monkeypatch.setattr(production, "user_may", lambda *args: True)
    monkeypatch.setenv("PRM_STORE_FOUR_EYES", "false")
    assert production.check_approval(None, "ana", "org", "choice", "ana", "execute") is True


def test_status_reflects_switches(monkeypatch):
    monkeypatch.setenv("PRM_REMOVAL_PRODUCTION_ALLOWED", "false")
    monkeypatch.setenv("PRM_STORE_FOUR_EYES", "true")
    status = production.operation_status("choice")
    assert status["active"] is False and status["four_eyes"] is True
