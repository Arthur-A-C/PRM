"""Resultados separados por pesquisa: abas, indicadores, exportações e selos usam SÓ a execução escolhida no histórico.

Três pesquisas, um produto que reaparece (nova fonte), outro que reaparece na mesma fonte (já conhecido), oportunidades
e uma segunda organização. Sem buscador nem rede: dados gravados diretamente, como o worker os deixa.
"""
import csv
import io
import uuid
from datetime import datetime, timedelta, timezone

from openpyxl import load_workbook
from sqlalchemy import func, select

from app.models.product_radar import RadarEvidence, RadarOpportunity, RadarProduct, RadarSearch, RadarSource

from tests.test_radar_discovery import H, env  # noqa: F401  (fixture)

T0 = datetime(2026, 11, 4, 10, 0, tzinfo=timezone.utc)


def seed(env):
    db = env.db

    def search(org, user, labels, hours):
        value = RadarSearch(organization_id=org.id, created_by_id=user.id, query_hash=uuid.uuid4().hex * 2, status="completed",
                            criteria={"mode": "auto", "segments": list(labels), "segment_labels": labels}, max_products=20,
                            metrics={"queries": 2, "errors": hours}, started_at=T0 + timedelta(hours=hours),
                            finished_at=T0 + timedelta(hours=hours, minutes=5))
        db.add(value); db.flush(); return value

    def source(org, host):
        value = RadarSource(organization_id=org.id, name=host, base_url=f"https://{host}/", source_type="discovered",
                            region="Brasil", active=True, rate_limit_seconds=2, config={})
        db.add(value); db.flush(); return value

    def product(org, title, **extra):
        value = RadarProduct(organization_id=org.id, canonical_key=uuid.uuid4().hex, title=title, source_url="https://x/" + title,
                             first_seen_at=T0, last_seen_at=T0, **extra)
        db.add(value); db.flush(); return value

    def seen(org, item, src, srch, hours, path):
        db.add(RadarEvidence(organization_id=org.id, product_id=item.id, source_id=src.id, search_id=srch.id,
                             url=f"{src.base_url}{path}", source_company=src.name, payload={},
                             first_seen_at=T0 + timedelta(hours=hours), last_seen_at=T0 + timedelta(hours=hours)))

    s1 = search(env.org, env.manager, {"family:box_pc": "Box PC"}, 1)
    s2 = search(env.org, env.manager, {"family:box_pc": "Box PC", "family:switch": "Switch"}, 2)
    s3 = search(env.org, env.manager, {"family:switch": "Switch"}, 3)
    x, y = source(env.org, "loja-x.com.br"), source(env.org, "loja-y.com.br")
    a = product(env.org, "Box PC A", equivalence_level="possible", comparison_status="potential_novelty",
                novelty_kind="possible_equiv_other_brand", source_count=2)
    b = product(env.org, "Box PC B", comparison_status="potential_novelty", novelty_kind="new_model")
    c = product(env.org, "Switch C", comparison_status="undetermined")
    d = product(env.org, "Switch D", equivalence_level="confirmed", comparison_status="equivalent",
                novelty_kind="equivalent_other_brand")
    seen(env.org, a, x, s1, 1, "a"); seen(env.org, b, x, s1, 1, "b")
    seen(env.org, a, y, s2, 2, "a-y"); seen(env.org, c, x, s2, 2, "c")
    seen(env.org, c, x, s3, 3, "c"); seen(env.org, d, y, s3, 3, "d")
    db.add_all([RadarOpportunity(organization_id=env.org.id, product_id=a.id, status="interesting", priority="high",
                                 created_by_id=env.manager.id, updated_by_id=env.manager.id),
                RadarOpportunity(organization_id=env.org.id, product_id=b.id, status="discarded", priority="normal",
                                 created_by_id=env.manager.id, updated_by_id=env.manager.id)])
    other = search(env.other, env.outsider, {"family:drive": "Acionamentos"}, 4)
    z = source(env.other, "loja-z.com.br")
    e = product(env.other, "Inversor E")
    seen(env.other, e, z, other, 4, "e")
    db.commit()
    return {"s1": s1, "s2": s2, "s3": s3, "other": other, "a": a, "b": b, "c": c, "d": d}


def titles(response):
    return sorted(x["title"] for x in response.json()["items"])


def test_each_search_lists_only_its_products_with_the_right_seal_and_no_duplicates(env):
    data = seed(env)
    get = lambda sid, **p: env.web.get("/api/v1/radar/products", params={"search_id": str(sid), **p})
    assert titles(get(data["s1"].id)) == ["Box PC A", "Box PC B"]
    assert titles(get(data["s2"].id)) == ["Box PC A", "Switch C"]
    assert titles(get(data["s3"].id)) == ["Switch C", "Switch D"]
    seals = {x["title"]: x["discovery_label"] for x in get(data["s2"].id).json()["items"]}
    assert seals == {"Box PC A": "Nova fonte encontrada", "Switch C": "Novo nesta pesquisa"}
    seals = {x["title"]: x["discovery_label"] for x in get(data["s3"].id).json()["items"]}
    assert seals == {"Switch C": "Já conhecido", "Switch D": "Novo nesta pesquisa"}
    a_in_s2 = next(x for x in get(data["s2"].id).json()["items"] if x["title"] == "Box PC A")
    assert a_in_s2["search_evidence"] == [{"url": "https://loja-y.com.br/a-y", "source_company": "loja-y.com.br"}]
    assert env.db.scalar(select(func.count()).select_from(RadarProduct).where(RadarProduct.organization_id == env.org.id)) == 4
    page = get(data["s2"].id, page_size=1, order="recent").json()                      # paginação dentro da pesquisa
    assert page["total"] == 2 and page["pages"] == 2 and len(page["items"]) == 1
    assert len(env.web.get("/api/v1/radar/products").json()["items"]) == 4             # visão acumulada intacta


def test_equivalents_and_opportunities_follow_the_selected_search(env):
    data = seed(env)
    eq = lambda sid: env.web.get("/api/v1/radar/equivalents", params={"search_id": str(sid)}).json()
    s1, s2, s3 = eq(data["s1"].id), eq(data["s2"].id), eq(data["s3"].id)
    assert [x["product"]["title"] for x in s1["items"]] == ["Box PC A"] and s1["counts"] == {"confirmed": 0, "possible": 1, "incompatible": 0}
    assert [x["product"]["title"] for x in s3["items"]] == ["Switch D"] and s3["counts"]["confirmed"] == 1
    assert s2["items"][0]["product"]["discovery_label"] == "Nova fonte encontrada"
    assert env.web.get("/api/v1/radar/equivalents").json()["total"] == 2
    opp = lambda sid: titles(env.web.get("/api/v1/radar/products", params={"search_id": str(sid), "opportunity_status": "interesting"}))
    assert opp(data["s1"].id) == ["Box PC A"] and opp(data["s2"].id) == ["Box PC A"] and opp(data["s3"].id) == []


def test_indicators_are_scoped_when_a_search_is_selected(env):
    data = seed(env)
    general = env.web.get("/api/v1/radar/overview").json()
    assert general["scope"] == "all" and general["products"] == 4 and general["searches"] == 3
    scoped = env.web.get("/api/v1/radar/overview", params={"search_id": str(data["s2"].id)}).json()
    assert scoped["scope"] == "search" and scoped["search_id"] == str(data["s2"].id)
    assert (scoped["products"], scoped["new_products"], scoped["new_sources"], scoped["known_products"]) == (2, 1, 1, 0)
    assert (scoped["equivalents"], scoped["opportunities"], scoped["discovered_sites"], scoped["searches"]) == (1, 1, 2, 1)
    assert scoped["catalog_items"] == general["catalog_items"]                       # catálogo é do perfil, não da pesquisa
    s1 = env.web.get("/api/v1/radar/overview", params={"search_id": str(data["s1"].id)}).json()
    assert s1["opportunities"] == 1 and s1["novelties"] == 1                           # B descartada não conta; B é novidade


def test_exports_respect_the_selected_search_and_filters(env):
    data = seed(env)
    response = env.web.get("/api/v1/radar/export.csv", params={"search_id": str(data["s3"].id)})
    assert "pesquisa-" + str(data["s3"].id)[:8] in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.text.lstrip("﻿")), delimiter=";"))
    assert rows[0][-1] == "Situação na pesquisa"
    assert sorted((r[0], r[-1]) for r in rows[1:]) == [("Switch C", "Já conhecido"), ("Switch D", "Novo nesta pesquisa")]
    rows = list(csv.reader(io.StringIO(env.web.get("/api/v1/radar/export.csv", params={"search_id": str(data["s2"].id)}).text.lstrip("﻿")), delimiter=";"))
    a = next(r for r in rows if r[0] == "Box PC A")
    assert a[6] == "loja-y.com.br" and a[7] == "https://loja-y.com.br/a-y"            # fonte DAQUELA pesquisa
    filtered = env.web.get("/api/v1/radar/export.csv", params={"search_id": str(data["s3"].id), "equivalence": "confirmed"})
    assert [r[0] for r in list(csv.reader(io.StringIO(filtered.text.lstrip("﻿")), delimiter=";"))[1:]] == ["Switch D"]
    book = load_workbook(io.BytesIO(env.web.get("/api/v1/radar/export.xlsx", params={"search_id": str(data["s1"].id)}).content))
    assert sorted(r[0] for r in book.active.iter_rows(min_row=2, values_only=True)) == ["Box PC A", "Box PC B"]
    everything = env.web.get("/api/v1/radar/export.csv").text.lstrip("﻿").strip().splitlines()
    assert len(everything) == 5                                                       # cabeçalho + 4 produtos da organização


def test_other_organization_search_is_never_visible(env):
    data = seed(env)
    foreign = str(data["other"].id)
    for path in ("/api/v1/radar/products", "/api/v1/radar/equivalents", "/api/v1/radar/overview", "/api/v1/radar/export.csv"):
        assert env.web.get(path, params={"search_id": foreign}).status_code == 404, path
    assert env.web.get(f"/api/v1/radar/products/{data['a'].id}", params={"search_id": foreign}).status_code == 404
    env.holder.user = env.outsider
    assert env.web.get("/api/v1/radar/products", params={"search_id": str(data["s1"].id)}).status_code == 404
    assert titles(env.web.get("/api/v1/radar/products", params={"search_id": foreign})) == ["Inversor E"]
    env.holder.user = env.seller                                                      # leitura permitida ao vendedor
    assert titles(env.web.get("/api/v1/radar/products", params={"search_id": str(data["s1"].id)})) == ["Box PC A", "Box PC B"]


def test_detail_marks_the_evidence_of_the_selected_search(env):
    data = seed(env)
    detail = env.web.get(f"/api/v1/radar/products/{data['a'].id}", params={"search_id": str(data["s2"].id)}).json()
    assert detail["discovery_label"] == "Nova fonte encontrada"
    flags = {e["url"]: e["in_selected_search"] for e in detail["evidence"]}
    assert flags == {"https://loja-x.com.br/a": False, "https://loja-y.com.br/a-y": True}
    assert env.web.get(f"/api/v1/radar/products/{data['a'].id}").json()["discovery_label"] == "Nova fonte encontrada"
