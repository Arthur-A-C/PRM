"""Endurecimento do Radar/coleta web: prazo absoluto por resposta, orçamento total da pesquisa, pesquisas órfãs,
mensagem de erro genérica, bloqueio NAT64 e neutralização de fórmulas em CSV. Sem rede e sem esperas reais."""
import csv
import logging
import socket
import uuid
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.models.product_radar import RadarSearch, RadarSource
from app.services import radar_service, supplier_web as web
from app.services.catalog_comparison import report
from app.services.catalog_comparison.adapters import ManufacturerCatalogAdapter
from app.services.radar_discovery import ConfiguredSiteProvider, DiscoveryError, DiscoveryResult, PublicClient
from scripts import product_radar_worker as worker

from test_product_radar import radar_db, radar_api, create_source  # noqa: F401  (fixtures reaproveitadas)
from test_manufacturer_catalog import world  # noqa: F401
from test_radar_catalogs import SV, source as catalog_source, transport as catalog_transport


class FakeClock:
    def __init__(self, step=0.0, start=1000.0):
        self.now, self.step = start, step

    def __call__(self):
        self.now += self.step
        return self.now


def endless_html():
    while True:  # servidor "gota a gota": nunca termina o corpo
        yield b"<p>x</p>"


def drip_transport(calls=None):
    def handler(request):
        if calls is not None: calls.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "text/html"}, content=endless_html())
    return httpx.MockTransport(handler)


# 1. Prazo absoluto por resposta ------------------------------------------------------------------------------------------

def test_supplier_fetch_has_absolute_deadline_per_response(monkeypatch):
    monkeypatch.setattr(web, "resolve", lambda host, port, **_: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))])
    clock = FakeClock(step=1.0)
    with httpx.Client(transport=drip_transport(), timeout=httpx.Timeout(10)) as client:
        with pytest.raises(web.FetchError, match="Tempo esgotado"):
            web.fetch(client, "https://fornecedor.example/", max_bytes=10**12, clock=clock)
    assert clock.now - 1000.0 <= 2 * 10 + 3   # parou logo após 2x o timeout de leitura, não "para sempre"


def test_radar_public_client_has_absolute_deadline_per_response():
    clock = FakeClock(step=1.0)
    client = PublicClient(Settings(_env_file=None, radar_fetch_timeout_seconds=5), drip_transport(), guard=lambda u: u, clock=clock)
    try:
        with pytest.raises(DiscoveryError, match="Tempo esgotado"):
            client.get("https://loja.example/produto/x", max_bytes=10**12)
    finally:
        client.close()
    assert clock.now - 1000.0 <= 2 * 5 + 3


# 2. Orçamento total da pesquisa ------------------------------------------------------------------------------------------

def test_sites_search_respects_total_time_budget(radar_api, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(radar_service, "time", SimpleNamespace(monotonic=clock))
    first, second = create_source(radar_api.db, radar_api.org, "Alfa"), create_source(radar_api.db, radar_api.org, "Beta")
    search, _ = radar_service.create_search(radar_api.db, radar_api.user, {"keyword": "ipc"}, [first.id, second.id], 5)
    seen = []

    class Slow:
        def discover(self, source, criteria, limit, cancelled=lambda: False, deadline=None):
            seen.append((source.name, deadline))
            clock.now += 120   # esta fonte consumiu mais que o orçamento inteiro
            return DiscoveryResult(pages=1)
    settings = Settings(_env_file=None, radar_max_search_seconds=60)
    done = radar_service.execute_search(radar_api.db, search.id, settings, provider_factory=Slow)
    assert done.status == "completed"
    assert [name for name, _ in seen] == ["Alfa"]                 # a segunda fonte não foi coletada
    assert seen[0][1] == pytest.approx(1000.0 + 60)               # o prazo é repassado ao provedor de coleta
    assert any("Tempo máximo da pesquisa (60s)" in x for x in done.metrics["limitations"])


def test_catalog_crawl_stops_gracefully_at_search_deadline():
    clock = FakeClock(step=1.0)
    calls = []
    provider = ConfiguredSiteProvider(Settings(_env_file=None), transport=catalog_transport(SV, "www.sincevision.com", calls),
                                      guard=lambda u: u, sleeper=lambda _: None, clock=clock)
    full_calls = []
    full = ConfiguredSiteProvider(Settings(_env_file=None), transport=catalog_transport(SV, "www.sincevision.com", full_calls),
                                  guard=lambda u: u, sleeper=lambda _: None).discover(
        catalog_source("sincevision", "https://www.sincevision.com/", "SinceVision"), {"full_catalog": True}, 3000)
    result = provider.discover(catalog_source("sincevision", "https://www.sincevision.com/", "SinceVision"),
                               {"full_catalog": True}, 3000, deadline=1000.0 + 4)
    assert any("Tempo máximo da pesquisa" in x for x in result.limitations)
    assert len(calls) < len(full_calls) and len(result.products) < len(full.products)


def test_generic_site_crawl_stops_at_search_deadline():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.path in ("/robots.txt", "/sitemap.xml"): return httpx.Response(404)
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html><body>ok</body></html>")
    provider = ConfiguredSiteProvider(Settings(_env_file=None), transport=httpx.MockTransport(handler), guard=lambda u: u,
                                      sleeper=lambda _: None, clock=lambda: 5000.0)
    target = SimpleNamespace(name="Loja", base_url="https://loja.example/", rate_limit_seconds=0,
                             config={"seed_urls": ["https://loja.example/produto/a"]})
    result = provider.discover(target, {}, 5, deadline=10.0)   # prazo já vencido
    assert any("tempo máximo da pesquisa" in x for x in result.limitations)
    assert not any("/produto/" in c for c in calls)


# 3. Pesquisas órfãs ------------------------------------------------------------------------------------------------------

def test_worker_claim_fails_orphaned_running_searches_and_releases_reservation(radar_api):
    db, settings = radar_api.db, Settings(_env_file=None, radar_max_search_seconds=900)
    source = create_source(db, radar_api.org)
    stuck, _ = radar_service.create_search(db, radar_api.user, {"keyword": "ipc"}, [source.id], 5)
    plan = {"queries": [{"query": f"q{n}", "segment": "s"} for n in range(5)]}
    auto, _ = radar_service.create_auto_search(db, radar_api.user, {"plan": plan}, 5)
    recent, _ = radar_service.create_search(db, radar_api.user, {"keyword": "outro"}, [source.id], 5)
    old = radar_service.now() - timedelta(seconds=900 + radar_service.ORPHAN_MARGIN_SECONDS + 60)
    for value, started in ((stuck, old), (auto, old), (recent, radar_service.now())):
        value.status, value.started_at = "running", started
    auto.metrics = {**auto.metrics, "queries": 2}
    db.commit()
    assert radar_service.queries_reserved(db) == 3 and radar_service.queries_used_today(db) == 2

    assert worker.claim(db, settings) is None          # nada na fila; mas as órfãs foram liberadas
    db.refresh(stuck); db.refresh(auto); db.refresh(recent)
    assert stuck.status == auto.status == "failed" and stuck.error == radar_service.ORPHAN_FAILURE and stuck.finished_at
    assert recent.status == "running"                  # dentro do prazo: não é tocada
    assert radar_service.queries_reserved(db) == 0     # reserva liberada
    assert radar_service.queries_used_today(db) == 2   # só o que foi de fato consultado continua contando
    again, created = radar_service.create_search(db, radar_api.user, {"keyword": "ipc"}, [source.id], 5)
    assert created and again.id != stuck.id            # deduplicação não devolve mais a pesquisa travada


# 4. Erro genérico para o usuário -----------------------------------------------------------------------------------------

def test_unexpected_failure_shows_generic_message_and_logs_details(radar_api, monkeypatch, caplog):
    source = create_source(radar_api.db, radar_api.org)
    search, _ = radar_service.create_search(radar_api.db, radar_api.user, {"keyword": "ipc"}, [source.id], 5)

    def boom(*_a, **_k): raise RuntimeError("detalhe interno /srv/segredo")
    monkeypatch.setattr(radar_service, "_execute_sites", boom)
    with caplog.at_level(logging.ERROR, logger=radar_service.__name__):
        done = radar_service.execute_search(radar_api.db, search.id, Settings(_env_file=None))
    assert done.status == "failed" and done.error == radar_service.GENERIC_FAILURE
    assert "segredo" not in done.error and "RuntimeError" not in done.error
    assert any("segredo" in (r.exc_text or "") or (r.exc_info and "segredo" in str(r.exc_info[1])) for r in caplog.records)


# 5. NAT64 ----------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("address", ["64:ff9b::a9fe:a9fe", "64:ff9b::7f00:1", "64:ff9b::808:808", "64:ff9b:1::1"])
def test_nat64_prefixes_are_blocked(address, monkeypatch):
    assert web.public_ip(address) is False
    with pytest.raises(web.Blocked):
        web.check_url(f"https://[{address}]/")
    monkeypatch.setattr(web, "resolve", lambda host, port, **_: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port, 0, 0))])
    with pytest.raises(web.Blocked):
        web.check_url("https://fornecedor.example/")


def test_regular_global_ipv6_is_still_allowed():
    assert web.public_ip("2001:4860:4860::8888") is True


# 6. Injeção de fórmula em CSV --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("=CMD()", "'=CMD()"), ("+1", "'+1"), ("-2+3", "'-2+3"), ("@SUM(A1)", "'@SUM(A1)"), ("  =1", "'  =1"),
    ("\t=1", "'\t=1"), ("\r=1", "'\r=1"), ("\tabc", "'\tabc"), ("abc", "abc"), ("", ""), ("1-2", "1-2"),
])
def test_safe_cell_neutralizes_formulas(value, expected):
    assert report.safe_cell(value) == expected


def test_safe_cell_keeps_numbers_as_numbers():
    assert report.safe_cell(-5) == -5 and report.safe_cell(1.5) == 1.5 and report.safe_cell(None) is None


def test_report_csv_is_neutralized(tmp_path):
    path = tmp_path / "x.csv"
    report._csv(path, ["a", "b", "c"], [["=HYPERLINK(\"http://x\")", "ok", -3]])
    with open(path, encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream, delimiter=";"))
    assert rows[1] == ["'=HYPERLINK(\"http://x\")", "ok", "-3"]


def test_comparator_file_is_neutralized_and_round_trips_unchanged(world, tmp_path):
    from app.services import manufacturer_catalog
    product = next(p for p in world.db.scalars(select(manufacturer_catalog.RadarProduct)) if p.part_number == "=CMD()")
    product.title, product.description = "@Sensor", "-20 °C a +60 °C"
    world.db.commit()
    content, name = manufacturer_catalog.comparator_file(world.db, world.manager, "sincevision")
    rows = list(csv.reader(content.lstrip("﻿").splitlines(), delimiter=";"))
    suspicious = next(r for r in rows if "'=CMD()" in r)
    assert "'@Sensor" in suspicious and "'-20 °C a +60 °C" in suspicious
    assert not any(cell.lstrip(" \t").startswith(("=", "+", "-", "@")) for row in rows for cell in row)
    path = tmp_path / name; path.write_text(content, encoding="utf-8")
    result = ManufacturerCatalogAdapter().read(path)
    variant = next(v for v in result.variants if v.local_key == "sincevision:=CMD()")
    assert variant.title == "@Sensor"   # leitura devolve o dado original, sem o apóstrofo
