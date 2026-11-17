"""Radar 2.0 — seleção obrigatória de segmentos antes da pesquisa automática.

Nenhuma chamada paga: a prévia não toca o buscador; a execução usa o FakeSearch (URLs fixas) e sites via MockTransport.
"""
import uuid

from sqlalchemy import func, select

from app.config import Settings
from app.models.product_radar import RadarMarketProfile, RadarProduct, RadarSearch
from app.services import radar_service
from app.services.radar_profile import plan_queries, refresh_profile, segment_fit

from tests.test_radar_discovery import SITES, H, FakeSearch, crawler, env, page  # noqa: F401  (fixture)

SITES["loja3.com.br"] = {"/produto/sw": page("Switch Ethernet Industrial Gerenciável 8 portas PoE NS-8", brand="Netsys",
                                                mpn="NS-8-POE")}
SCOPED_URLS = ["https://loja1.com.br/produto/arc-1", "https://loja1.com.br/produto/bx100", "https://loja3.com.br/produto/sw",
               "https://loja2.com.br/produto/s71200"]

BOX, SWITCH, BOTOEIRA = "family:box_pc", "family:switch", "cat:conectar-e-automatizar/caixas-botoeiras"
SETTINGS = dict(_env_file=None, radar_brave_api_key="test-key-not-real", radar_brave_max_queries_per_search=8,
                radar_brave_daily_query_limit=20)


def use_settings(env, **extra):
    env.settings.value = Settings(**{**SETTINGS, **extra})


def plan(env, segments, strategy="mixed", max_queries=None, max_products=10):
    body = {"segments": segments, "strategy": strategy, "max_products": max_products}
    if max_queries: body["max_queries"] = max_queries
    return env.web.post("/api/v1/radar/searches/plan", json=body, headers=H)


def start(env, segments, strategy="mixed", max_queries=None, confirm=False, plan_id=None, max_products=10):
    preview = plan(env, segments, strategy, max_queries, max_products).json()
    body = {"mode": "auto", "segments": segments, "strategy": strategy, "max_products": max_products,
            "plan_id": plan_id if plan_id is not None else preview["plan_id"], "confirm_uncovered": confirm}
    if max_queries: body["max_queries"] = max_queries
    return preview, env.web.post("/api/v1/radar/searches", json=body, headers=H)


def run(env, search_id, provider=None):
    provider = provider or FakeSearch()
    done = radar_service.execute_search(env.db, uuid.UUID(str(search_id)), env.settings.value, provider_factory=crawler([]),
                                        search_provider=provider)
    return done, provider


def profile_state(env):
    value = env.db.scalar(select(RadarMarketProfile).where(RadarMarketProfile.organization_id == env.org.id))
    env.db.refresh(value)
    return (value.data or {}).get("segment_cursors"), (value.data or {}).get("segment_rotation"), value.query_cursor


def test_segments_come_from_the_real_catalog_with_counts_and_groups(env):
    use_settings(env)
    segments = env.web.get("/api/v1/radar/profile").json()["profile"]["segments"]
    by_key = {s["key"]: s for s in segments}
    assert {BOX, SWITCH, BOTOEIRA} <= set(by_key)
    assert by_key[BOX]["count"] == 3 and by_key[BOX]["group"] == "Pcs Industriais"
    assert by_key[SWITCH]["equivalence_ready"] is True and by_key[BOX]["equivalence_ready"] is False


def test_a_segment_is_mandatory_and_the_preview_spends_nothing(env):
    use_settings(env)
    assert plan(env, []).status_code == 422
    response = env.web.post("/api/v1/radar/searches", json={"mode": "auto"}, headers=H)
    assert response.status_code == 422 and "segmento" in response.json()["detail"]
    refresh_profile(env.db, env.org.id); env.db.commit()
    before = profile_state(env)
    preview = plan(env, [SWITCH], "equivalents").json()
    assert preview["total"] == len(preview["queries"]) > 0 and preview["estimated_cost_usd"] == round(preview["total"] * 0.005, 4)
    assert profile_state(env) == before                          # a prévia não gira cursores nem cria pesquisa
    assert env.db.scalar(select(func.count()).select_from(RadarSearch)) == 0
    # sem plano confirmado, nada começa
    response = env.web.post("/api/v1/radar/searches", json={"mode": "auto", "segments": [SWITCH]}, headers=H)
    assert response.status_code == 422 and "planejamento" in response.json()["detail"]


def test_single_segment_uses_every_query_on_that_segment_only(env):
    use_settings(env)
    preview, response = start(env, [SWITCH], "equivalents")
    assert response.status_code == 202, response.text
    assert {q["segment"] for q in preview["queries"]} == {"Switch"}
    assert all(q["kind"] == "equivalence" for q in preview["queries"])
    done, provider = run(env, response.json()["id"])
    assert done.status == "completed"
    assert provider.queries == [q["query"] for q in preview["queries"]]          # exatamente o plano confirmado
    assert done.criteria["segments"] == [SWITCH] and done.metrics["segments"] == 1


def test_several_segments_share_the_budget_evenly(env):
    use_settings(env)
    preview = plan(env, [BOX, SWITCH], "discovery", max_queries=6).json()
    assert {s["label"]: s["queries"] for s in preview["segments"]} == {"Box PC": 3, "Switch": 3}
    assert preview["total"] == 6 and not preview["uncovered"]
    assert {q["segment"] for q in preview["queries"]} == {"Box PC", "Switch"}


def test_select_all_with_small_budget_warns_requires_confirmation_and_rotates(env):
    use_settings(env)
    everything = [s["key"] for s in env.web.get("/api/v1/radar/profile").json()["profile"]["segments"]]
    preview, response = start(env, everything, "discovery", max_queries=2)
    assert len(preview["uncovered"]) == len(everything) - 2 and preview["requires_confirmation"]
    assert any("não alcança" in w for w in preview["warnings"])
    assert response.status_code == 422                                          # precisa confirmar
    first, response = start(env, everything, "discovery", max_queries=2, confirm=True)
    assert response.status_code == 202
    covered_first = {s["label"] for s in first["segments"] if s["queries"]}
    second = plan(env, everything, "discovery", max_queries=2).json()
    covered_second = {s["label"] for s in second["segments"] if s["queries"]}
    assert covered_first != covered_second                                       # rodízio entre segmentos


def test_stale_plan_is_refused(env):
    use_settings(env)
    _, response = start(env, [SWITCH], plan_id="0" * 24)
    assert response.status_code == 409 and "mudou" in response.json()["detail"]


def test_rotation_inside_the_segment_changes_queries_between_runs(env):
    use_settings(env)
    first, response = start(env, [BOX], "discovery", max_queries=2)
    assert response.status_code == 202
    second = plan(env, [BOX], "discovery", max_queries=2).json()
    assert [q["query"] for q in first["queries"]] != [q["query"] for q in second["queries"]]


def test_small_segment_and_segment_without_equivalence_profile_are_explained(env):
    use_settings(env)
    preview = plan(env, [BOX], "equivalents").json()
    box = preview["segments"][0]
    assert box["fallback"] is True and box["discovery"] == box["queries"] > 0
    assert any("Sem perfil técnico de equivalência: Box PC" in w for w in preview["warnings"])
    assert preview["total"] < preview["budget"] and any("consulta(s) distintas" in w for w in preview["warnings"])


def test_daily_limit_and_reserved_queries_are_respected(env):
    use_settings(env)
    done = RadarSearch(organization_id=env.org.id, created_by_id=env.manager.id, query_hash="x" * 64, status="completed",
                       criteria={"mode": "auto"}, max_products=10, metrics={"queries": 17})
    env.db.add(done); env.db.commit()
    preview = plan(env, [BOX, SWITCH], "discovery").json()
    assert preview["remaining_today"] == 3 and preview["budget"] == 3 and preview["total"] == 3
    assert any("Restam 3" in w for w in preview["warnings"])
    _, response = start(env, [BOX, SWITCH], "discovery")
    assert response.status_code == 202
    after = plan(env, [BOX], "discovery").json()                 # as 3 ficaram reservadas para a pesquisa na fila
    assert after["remaining_today"] == 0 and after["total"] == 0 and after["can_start"] is False
    done.metrics = {"queries": 20}; env.db.commit()
    _, response = start(env, [BOX], "discovery")
    assert response.status_code == 429


def test_history_keeps_selected_segments_and_distribution(env):
    use_settings(env)
    preview, response = start(env, [BOX, SWITCH], "mixed")
    items = env.web.get("/api/v1/radar/searches").json()["items"]
    criteria = items[0]["criteria"]
    assert criteria["segments"] == sorted([BOX, SWITCH]) and criteria["segment_labels"] == {BOX: "Box PC", SWITCH: "Switch"}
    assert criteria["plan"]["plan_id"] == preview["plan_id"] and sum(d["queries"] for d in criteria["plan"]["distribution"]) == preview["total"]
    assert "cursors" not in criteria["plan"]


def test_other_organization_segments_and_permissions(env):
    use_settings(env)
    assert plan(env, ["family:drive"]).status_code == 422          # segmento só existe na outra organização
    env.holder.user = env.outsider
    assert plan(env, [SWITCH]).status_code == 422                   # e o nosso não existe para ela
    env.holder.user = env.seller
    assert plan(env, [SWITCH]).status_code == 403
    assert env.web.post("/api/v1/radar/searches", json={"mode": "auto", "segments": [SWITCH], "plan_id": "x"},
                        headers=H).status_code == 403
    env.holder.user = env.manager
    assert env.web.post("/api/v1/radar/searches/plan", json={"segments": [SWITCH]}).status_code == 403   # sem CSRF
    env.web.put("/api/v1/radar/profile/exclusions", json={"excluded": [SWITCH]}, headers=H)
    response = plan(env, [SWITCH])
    assert response.status_code == 422 and "desativado" in response.json()["detail"]


def test_results_outside_the_selected_segments_are_discarded_and_ambiguous_flagged(env):
    use_settings(env)
    _, response = start(env, [BOX], "discovery", max_queries=1)
    done, _ = run(env, response.json()["id"], FakeSearch(urls=SCOPED_URLS))
    assert done.status == "completed"
    products = {p.title: p for p in env.db.scalars(select(RadarProduct))}
    assert not any("Switch" in t for t in products)                              # outro segmento do catálogo: descartado
    assert done.metrics["out_of_scope_discarded"] == 1 and "Switch" in done.metrics["out_of_scope_examples"][0]
    assert any("Advantech" in t or "BX100" in t for t in products)              # Box PCs mantidos
    states = radar_service.discovery_states(env.db, env.org.id, [p.id for p in products.values()], done.id)
    s7 = next(p for t, p in products.items() if "S7-1200" in t)                  # sem evidência de tipo: mantido e sinalizado
    assert states[s7.id]["scope"] == "ambiguous" and done.metrics["scope_ambiguous"] >= 1
    profile = env.db.scalar(select(RadarMarketProfile).where(RadarMarketProfile.organization_id == env.org.id))
    assert segment_fit({"title": "Câmera Termográfica Industrial TX-200"}, profile, [BOX]) in ("out", "ambiguous")
    assert segment_fit({"title": "Mini PC Industrial Fanless Advantech ARK"}, profile, [BOX]) in ("in", "ambiguous")


def test_searches_created_before_the_selection_still_run(env):
    use_settings(env)
    legacy, _ = radar_service.create_auto_search(env.db, env.manager, {"region": "Brasil", "segments": []}, 10)
    done, provider = run(env, legacy.id)
    assert done.status == "completed" and provider.requests_made > 0
    assert "plan" not in done.criteria and "out_of_scope_discarded" not in done.metrics


def test_comparison_weights_do_not_depend_on_the_selection(env):
    from app.services.radar_equivalence import PROFILES
    snapshot = repr(PROFILES)
    use_settings(env)
    start(env, [BOX], "equivalents")
    assert repr(PROFILES) == snapshot


def test_preview_works_without_provider_but_start_is_blocked(env):
    from app.config import Settings as S
    env.settings.value = S(_env_file=None)
    preview = plan(env, [SWITCH], "equivalents")
    assert preview.status_code == 200 and preview.json()["can_start"] is False
    assert any("Prévia apenas" in w for w in preview.json()["warnings"])
    body = {"mode": "auto", "segments": [SWITCH], "plan_id": preview.json()["plan_id"]}
    assert env.web.post("/api/v1/radar/searches", json=body, headers=H).status_code == 409



def test_plan_never_exceeds_the_budget_in_any_mode(env):
    # Deploy 04/11: no modo misto, segmentos sem cota (orçamento < segmentos) recebiam 1 consulta cada.
    use_settings(env)
    everything = [s["key"] for s in env.web.get("/api/v1/radar/profile").json()["profile"]["segments"]]
    for strategy in ("mixed", "equivalents", "discovery"):
        for budget in (1, 2, 3, 8):
            preview = plan(env, everything, strategy, max_queries=budget).json()
            assert preview["total"] <= budget, (strategy, budget, preview["total"])
            assert sum(s["queries"] for s in preview["segments"]) == preview["total"]
            assert all(s["queries"] == s["equivalence"] + s["discovery"] for s in preview["segments"])
