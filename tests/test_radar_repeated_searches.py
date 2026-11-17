"""Pesquisas automáticas repetidas (Radar 2.0): nada de "nova descoberta" repetida, fontes agrupadas, fornecedor
conhecido com produto novo, equivalentes de outros fabricantes separados e prioridade para o que ainda não foi visto.

Nenhuma chamada real: o buscador devolve um roteiro fixo de URLs por execução e os sites são servidos por
httpx.MockTransport, passando pelo coletor, extrator, comparação e ranking reais do Radar.
"""
import httpx
from sqlalchemy import func, select

from app.models.product_radar import RadarEvidence, RadarProduct
from app.services import radar_service
from app.services.radar_discovery import ConfiguredSiteProvider
from app.services.radar_extract import canonical_key, legacy_canonical_key
from app.services.radar_search import CACHE, SearchHit, SearchProvider, group_candidates

from tests.test_radar_equivalence_search import SETTINGS, environment, product_page

PAGES = {
    # mesmo produto (Schneider XB5AG03) em três fornecedores; no terceiro a página não informa a marca
    "https://loja-a.com.br/produto/xb5ag03": product_page("Chave Seletora 22mm 3 Posições Fixas Com Chave XB5AG03", "Schneider", "XB5AG03"),
    "https://loja-b.com.br/produto/chave-xb5ag03": product_page("Seletor 22mm com chave 3 posições fixas XB5AG03", "Schneider Electric", "XB5AG-03"),
    "https://loja-c.com.br/produto/seletora-xb5ag03": product_page("Seletora com chave 3 posições XB5AG03", "", "XB5AG03"),
    # fornecedor já conhecido (loja-a) com um produto novo
    "https://loja-a.com.br/produto/3su1150": product_page("Comutador Seletor 22mm Com Chave 3 Posições Fixas 3SU1150-4BF11", "Siemens", "3SU1150-4BF11"),
    # equivalente de outro fabricante: precisa continuar sendo um produto separado
    "https://loja-d.com.br/produto/cs3": product_page("Chave Seletora 22mm 3 Posições Fixas Com Chave CS-3K22", "Metaltex", "CS-3K22"),
    # dois mini PCs diferentes cujo "código" extraído é só o processador
    "https://loja-e.com.br/produto/minipc": product_page("Mini PC Industrial Coslitech Intel Core i5-1235U 3 portas", "", "I5-1235U"),
    "https://loja-f.com.br/produto/boxpc": product_page("Mini PC Fanless Acme Intel Core i5-1235U 2 portas", "", "I5-1235U"),
}
ROUNDS = [
    ["https://loja-a.com.br/produto/xb5ag03", "https://loja-d.com.br/produto/cs3", "https://loja-e.com.br/produto/minipc",
     "https://loja-f.com.br/produto/boxpc"],
    ["https://loja-a.com.br/produto/xb5ag03", "https://loja-b.com.br/produto/chave-xb5ag03",
     "https://loja-c.com.br/produto/seletora-xb5ag03", "https://loja-a.com.br/produto/3su1150", "https://loja-d.com.br/produto/cs3"],
    list(PAGES)[:1] + ["https://loja-d.com.br/produto/cs3"],
]


class ScriptedSearch(SearchProvider):
    code, name = "brave", "Roteiro de teste"

    def __init__(self):
        self.requests_made, self.round = 0, 0

    @property
    def available(self):
        return True

    def search(self, query, *, count=5):
        self.requests_made += 1
        return [SearchHit(url=url, title="", query=query, rank=i) for i, url in enumerate(ROUNDS[self.round])]


def transport(calls):
    def handler(request):
        calls.append(str(request.url))
        if request.url.path == "/robots.txt": return httpx.Response(200, text="User-agent: *\nAllow: /")
        body = PAGES.get(f"https://{request.url.host}{request.url.path}")
        return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)
    return httpx.MockTransport(handler)


def run_rounds(rounds=3):
    CACHE.clear()
    env, provider, calls = environment(), ScriptedSearch(), []
    crawler = lambda: ConfiguredSiteProvider(SETTINGS, transport=transport(calls), guard=lambda u: u, sleeper=lambda _: None)
    searches = []
    for index in range(rounds):
        provider.round = index
        CACHE.clear()
        search, _ = radar_service.create_auto_search(env.db, env.manager, {"region": "Brasil", "segments": [],
                                                                          "strategy": "equivalents", "round": index}, 50)
        done = radar_service.execute_search(env.db, search.id, SETTINGS, provider_factory=crawler, search_provider=provider)
        assert done.status == "completed", done.error
        searches.append(done)
    return env, searches, calls


def product_by_url(env, url):
    return env.db.scalar(select(RadarProduct).join(RadarEvidence, RadarEvidence.product_id == RadarProduct.id)
                         .where(RadarEvidence.url == url).limit(1))


def test_repeated_searches_group_sources_and_never_repeat_new_discoveries():
    env, (first, second, third), _ = run_rounds()
    db = env.db
    selector = product_by_url(env, "https://loja-a.com.br/produto/xb5ag03")
    # 2. o mesmo produto em três fornecedores (um sem marca na página) é UM produto, com todas as fontes
    for url in ("https://loja-b.com.br/produto/chave-xb5ag03", "https://loja-c.com.br/produto/seletora-xb5ag03"):
        assert product_by_url(env, url).id == selector.id, url
    urls = set(db.scalars(select(RadarEvidence.url).where(RadarEvidence.product_id == selector.id)))
    assert {"https://loja-a.com.br/produto/xb5ag03", "https://loja-b.com.br/produto/chave-xb5ag03",
            "https://loja-c.com.br/produto/seletora-xb5ag03"} <= urls
    assert selector.source_count == 3
    # 4. equivalentes de outros fabricantes e produtos diferentes continuam separados
    siemens = product_by_url(env, "https://loja-a.com.br/produto/3su1150")
    metaltex = product_by_url(env, "https://loja-d.com.br/produto/cs3")
    minis = {product_by_url(env, u).id for u in ("https://loja-e.com.br/produto/minipc", "https://loja-f.com.br/produto/boxpc")}
    assert len({selector.id, siemens.id, metaltex.id}) == 3 and len(minis) == 2
    assert db.scalar(select(func.count()).select_from(RadarProduct)) == 5
    # 1/3/6. situação de cada produto em cada pesquisa
    states = lambda search: {p: s["state"] for p, s in radar_service.discovery_states(
        db, env.org.id, [selector.id, siemens.id, metaltex.id, *minis], search.id).items()}
    assert states(first) == {selector.id: "new", metaltex.id: "new", **{m: "new" for m in minis}}
    assert states(second) == {selector.id: "new_source", siemens.id: "new", metaltex.id: "known"}
    assert states(third) == {selector.id: "known", metaltex.id: "known"}
    assert (second.metrics["new_products"], second.metrics["new_sources"], second.metrics["known_products"]) == (1, 1, 1)
    assert (third.metrics["new_products"], third.metrics["new_sources"], third.metrics["known_products"]) == (0, 0, 2)
    assert third.metrics["novelties"] == 0                       # nada reaparece como novidade
    env.db.close(); env.engine.dispose()


def test_products_api_marks_new_known_and_new_source(monkeypatch):
    env, (first, second), _ = run_rounds(2)
    items = {p["source_url"]: p for p in radar_service_products(env, second.id)}
    labels = {p["title"][:22]: (p["discovery_state"], p["discovery_label"]) for p in items.values()}
    assert ("new", "Novo nesta pesquisa") in labels.values()
    assert ("known", "Já conhecido") in labels.values()
    assert ("new_source", "Nova fonte encontrada") in labels.values()
    env.db.close(); env.engine.dispose()


def radar_service_products(env, search_id):
    from types import SimpleNamespace
    from app.routers.product_radar import products
    auth = SimpleNamespace(user=env.manager)
    return products(env.db, auth, search_id=search_id, page=1, page_size=50, q="", comparison_status="",
                    opportunity_status="", priority="", novelty_kind="", segment="", order="recent", equivalence="")["items"]


def test_automatic_search_prioritizes_pages_not_seen_before():
    hits = [SearchHit(url="https://loja-a.com.br/produto/xb5ag03", title="", query="q", rank=0),
            SearchHit(url="https://loja-a.com.br/produto/3su1150", title="", query="q", rank=1),
            SearchHit(url="https://loja-d.com.br/produto/cs3", title="", query="q", rank=2),
            SearchHit(url="https://loja-g.com.br/produto/novo", title="", query="q", rank=3)]
    seen = {"https://loja-a.com.br/produto/xb5ag03", "https://loja-d.com.br/produto/cs3"}
    batches, _ = group_candidates(hits, max_per_domain=1, max_domains=2, seen_urls=seen)
    chosen = [u for b in batches for u in b.urls]
    assert chosen == ["https://loja-a.com.br/produto/3su1150", "https://loja-g.com.br/produto/novo"]
    # sem histórico, a ordem do buscador é mantida (fornecedor conhecido continua elegível)
    batches, _ = group_candidates(hits, max_per_domain=1, max_domains=3)
    assert [u for b in batches for u in b.urls][0] == "https://loja-a.com.br/produto/xb5ag03"


def test_second_search_reads_new_pages_before_known_ones():
    env, (first, second), calls = run_rounds(2)
    assert second.metrics.get("known_urls_deferred", 0) >= 1
    env.db.close(); env.engine.dispose()


def test_identity_keys_are_compatible_with_products_already_stored():
    branded = {"brand": "Schneider", "part_number": "XB5AG03", "source_url": "https://a.example/p"}
    unbranded = {"brand": "", "part_number": "xb5ag-03", "source_url": "https://b.example/q"}
    assert canonical_key(branded) == canonical_key(unbranded)            # código forte do fabricante agrupa
    spec = {"brand": "", "part_number": "I5-1235U", "source_url": "https://c.example/r"}
    other = {"brand": "", "part_number": "I5-1235U", "source_url": "https://d.example/s"}
    assert canonical_key(spec) != canonical_key(other)                   # processador não é código de produto
    assert legacy_canonical_key(branded) != canonical_key(branded)       # chave antiga continua localizável


def test_same_code_from_two_explicit_brands_stays_separate_and_old_keys_are_reused():
    from app.models.product_radar import RadarSource
    env = environment()
    db = env.db
    search, _ = radar_service.create_auto_search(db, env.manager, {"region": "Brasil", "segments": []}, 10)
    source = RadarSource(organization_id=env.org.id, name="loja.com.br", base_url="https://loja.com.br/",
                         source_type="discovered", region="Brasil", active=True, rate_limit_seconds=2, config={})
    db.add(source); db.flush()
    observed = lambda brand, url: {"title": f"Controlador ABC12345X {brand}", "brand": brand, "part_number": "ABC12345X",
                                   "source_url": url, "specifications": {}}
    touched = {}
    first = radar_service._persist_observed(db, search, source, observed("Alfa", "https://loja.com.br/p/1"), touched)
    other = radar_service._persist_observed(db, search, source, observed("Beta", "https://loja.com.br/p/2"), touched)
    same = radar_service._persist_observed(db, search, source, observed("", "https://loja.com.br/p/3"), touched)
    assert first.id != other.id and same.id == first.id      # marcas explícitas diferentes nunca se fundem
    # produto gravado com a chave antiga (antes de 04/11) é encontrado por outra loja e passa à chave nova
    legacy = observed("Gama", "https://antiga.com.br/p/9") | {"part_number": "GX-77", "title": "Sensor GX-77"}
    stored = RadarProduct(organization_id=env.org.id, canonical_key=legacy_canonical_key(legacy), title="Sensor GX-77",
                          brand="Gama", part_number="GX-77", source_url=legacy["source_url"],
                          first_seen_at=radar_service.now(), last_seen_at=radar_service.now())
    db.add(stored); db.flush()
    again = radar_service._persist_observed(db, search, source, legacy | {"source_url": "https://loja.com.br/p/gx77"}, touched)
    assert again.id == stored.id and again.canonical_key == canonical_key(legacy)
    db.close(); env.engine.dispose()
