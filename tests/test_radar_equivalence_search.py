"""Busca orientada por equivalência técnica: as consultas geradas pelos pesos encontram MAIS equivalentes do que a
descoberta genérica, com o mesmo orçamento de consultas e sem aumentar falsos positivos.

Nenhuma chamada real: o "buscador" é um índice local (sobreposição de termos, como um buscador web simplificado) sobre
um corpus de páginas de produto com gabarito; os sites são servidos por httpx.MockTransport e passam pelo coletor,
extrator, comparação e ranking reais do Radar.
"""
import hashlib
import json
import re
import uuid
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.models.identity import LoginSession, Organization, User
from app.models.product_radar import RADAR_MODELS, RadarEvidence, RadarProduct
from app.models.refined_catalog import RefinedCatalogItem, RefinedCatalogRun
from app.services import radar_service
from app.services.radar_compare import catalog_candidates, classify
from app.services.radar_discovery import ConfiguredSiteProvider
from app.services.radar_profile import banned_words, build_profile, generate_queries, refresh_profile
from app.services.radar_search import CACHE, SearchHit, SearchProvider
from app.services.refined_catalog import plain


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(_type, _compiler, **_kw):
    return "JSON"


def obs(code, name, value):
    return {"attribute_code": code, "raw_name": name, "raw_value": value, "knowledge_state": "known"}


# Catálogo próprio: títulos com linhas próprias (WEBS, RISH, VISION) que NUNCA podem ir para as consultas.
SELECTOR = [obs("unmapped.tipo", "Tipo", "Seletora"), obs("unmapped.operacao", "Operação", "3 Posições Fixas"),
            obs("unmapped.com_chave", "Com chave", "Sim"), obs("physical.diameter", "Diâmetro", "22mm")]
PUSH = [obs("unmapped.tipo", "Tipo", "Botão de Pulso"), obs("unmapped.operacao", "Operação", "Momentânea"),
        obs("physical.diameter", "Diâmetro", "22mm"), obs("electrical.contacts", "Contatos", "1NA")]
HMI = [obs("display.size", "Tamanho da tela", "7\""), obs("display.touch", "Tipo de Touch", "Resistivo"),
       obs("electrical.voltage.unspecified", "Tensão", "24 Vcc")]
BOX = [obs("compute.cpu.model", "Processador", "Intel Core i5-1235U"), obs("compute.ram", "Memória", "8GB")]
CATALOG = (
    [("signaling", f"Seletora Com Chave 3 Posições Fixas 2NA Plástico 22mm WEBS-SL{i}", SELECTOR) for i in range(4)]
    + [("signaling", f"Botão de Pulso Faceado 1NA Plástico 22mm WEBS-BP{i}", PUSH) for i in range(4)]
    + [("current_transformer", f"Transformador de Corrente Bipartido RISH {p}/5A Classe 1",
        [obs("unmapped.primario", "Primário", f"{p} A"), obs("unmapped.secundario", "Secundário", "5 A"),
         obs("unmapped.nucleo", "Núcleo", "Bipartido")]) for p in (100, 200, 600, 400)]
    + [("hmi", f"IHM Industrial Touch Resistivo 7 Polegadas 800x480 24Vcc VISION-HM{i}", HMI) for i in range(3)]
    + [("box_pc", f"Box PC Industrial Fanless VISION-BX{i} Intel Core i5-1235U 8GB", BOX) for i in range(3)]
)


def product_page(name, brand, mpn, description=""):
    node = {"@context": "https://schema.org", "@type": "Product", "name": name, "mpn": mpn, "description": description,
            "brand": {"@type": "Brand", "name": brand}, "offers": {"price": "499.90", "priceCurrency": "BRL"},
            "image": "/foto.jpg"}
    return f'<html lang="pt-BR"><head><script type="application/ld+json">{json.dumps(node)}</script></head><body><h1>{name}</h1></body></html>'


# Corpus com gabarito: "eq" = equivalente real de algo que vendemos; demais = armadilhas ou novidades.
CORPUS = {
    "https://eletrica-a.com.br/produto/xb5ag03": ("eq", "Chave Seletora 22mm 3 Posições Fixas Com Chave 2NA XB5AG03", "Schneider", "XB5AG03"),
    "https://eletrica-b.com.br/produto/3su1150": ("eq", "Comutador Seletor 22mm Com Chave 3 Posições Fixas 3SU1150-4BF11", "Siemens", "3SU1150-4BF11"),
    "https://medicao-c.com.br/produto/tcb60": ("eq", "Transformador de Corrente Bipartido 600/5A Classe 1 TCB-60", "Kron", "TCB-60-600"),
    "https://medicao-d.com.br/produto/dp23": ("eq", "Transformador de Corrente Bipartido 200/5A DP23 200/5", "JNG", "DP23-200"),
    "https://ihm-e.com.br/produto/mt8071": ("eq", "IHM 7 polegadas touch resistiva 800x480 24Vcc MT8071iE", "Weintek", "MT8071IE"),
    "https://ihm-f.com.br/produto/dop107": ("eq", "Interface Homem Máquina 7 polegadas touch resistivo DOP-107BV 24Vcc", "Delta", "DOP-107BV"),
    "https://ipc-g.com.br/produto/ark1250": ("eq", "Box PC Fanless Intel Core i5-1235U 8GB ARK-1250L", "Advantech", "ARK-1250L-S6A1"),
    "https://eletrica-a.com.br/produto/xb5aa31": ("eq", "Botão de Pulso 22mm Faceado 1NA XB5AA31", "Schneider", "XB5AA31"),
    # equivalentes reais com especificação incompleta na página: devem aparecer como "possível equivalência" (validar)
    "https://ihm-e.com.br/produto/cmt3072": ("eq", "IHM Industrial 7 polegadas cMT3072XH Ethernet", "Weintek", "CMT3072XH"),
    "https://eletrica-a.com.br/produto/xb4bg33": ("eq", "Chave Seletora Metálica 22mm Com Chave XB4BG33", "Schneider", "XB4BG33"),
    # armadilhas: conectores/termos parecidos, função ou atributo crítico diferente
    "https://redes-h.com.br/produto/gw485": ("trap", "Gateway Modbus RTU TCP 2x RS485 1x RJ45 24Vcc 1 USB", "Acme", "GW-485-T"),
    "https://eletrica-b.com.br/produto/xb5ad21": ("trap", "Chave Seletora 22mm 2 Posições Retorno Sem Chave XB5AD21", "Schneider", "XB5AD21"),
    "https://medicao-c.com.br/produto/tcb61": ("trap", "Transformador de Corrente Bipartido 600/1A TCB-61", "Kron", "TCB-61-600"),
    "https://ihm-f.com.br/produto/dop100": ("trap", "IHM 7 polegadas sem touch com teclado 24Vcc DOP-100K", "Delta", "DOP-100K"),
    "https://automacao-i.com.br/produto/enocean": ("trap", "Seletora Sem Fio 22mm 3 Posições Fixas Com Chave EnOcean ECW-3", "Acme", "ECW-3K"),
    "https://ipc-g.com.br/produto/rk3568": ("trap", "Box PC Fanless ARM Rockchip RK3568 8GB EPC-R3568", "Advantech", "EPC-R3568"),
    "https://monitor-j.com.br/produto/m07": ("trap", "Monitor Industrial 7 polegadas touch resistivo 24Vcc MON-07R", "Acme", "MON-07R"),
    "https://eletrica-k.com.br/produto/sel30": ("trap", "Chave Seletora 30mm 3 Posições Fixas Com Chave SEL-30K", "Acme", "SEL-30K"),
    # novidades e ruído
    "https://termica-l.com.br/produto/tx200": ("new", "Câmera Termográfica Industrial TX-200 Ethernet", "Hikmicro", "TX-200-HM"),
    "https://drive-m.com.br/produto/cfw300": ("new", "Inversor de Frequência 2CV 220V CFW300", "WEG", "CFW300A07P3"),
    "https://eletrica-k.com.br/produto/kit": ("new", "Kit Botoeira com Chave Seletora e Botão de Emergência KIT-77", "Acme", "KIT-77-BE"),
    "https://eletrica-k.com.br/produto/plaq": ("new", "Plaqueta de Identificação para Chave Seletora 22mm PLQ-22", "Acme", "PLQ-22-ID"),
    "https://medicao-d.com.br/produto/alicate": ("new", "Alicate Amperímetro Para Transformador de Corrente AL-500", "Minipa", "AL-500-MP"),
    "https://ihm-e.com.br/produto/cabo": ("new", "Cabo de Programação para IHM 7 polegadas CB-IHM", "Weintek", "CB-IHM-01"),
}
# Variações legítimas do mesmo tipo com atributo crítico DIFERENTE (outros modelos, não equivalentes): no buscador real
# elas dominam as consultas genéricas ("transformador de corrente bipartido", "ihm touch").
for ratio in (50, 75, 150, 250, 300, 800, 1000, 1500, 2000, 3000):
    CORPUS[f"https://medicao-n.com.br/produto/tc{ratio}"] = (
        "new", f"Transformador de Corrente Bipartido {ratio}/5A TCX-{ratio}", "Medlux", f"TCX-{ratio}-B")
for size in ("4.3", "10", "12", "15"):
    CORPUS[f"https://ihm-o.com.br/produto/ihm{size}"] = (
        "new", f"IHM Industrial {size} polegadas touch resistivo 24Vcc HX-{size}", "Kinco", f"HX{size.replace('.', '')}R")
CORPUS["https://ihm-o.com.br/produto/ihm7c"] = ("new", "IHM Industrial 7 polegadas touch capacitivo 24Vcc HX-7C", "Kinco", "HX7C-24")
for cpu in ("Celeron J6412", "Core i7-1265U", "Atom x6425E", "Core i3-1215U"):
    slug = re.sub(r"\W", "", cpu.lower())
    CORPUS[f"https://ipc-p.com.br/produto/{slug}"] = ("new", f"Box PC Industrial Fanless Intel {cpu} 8GB BX-{slug[-5:]}",
                                                    "Axiom", f"BX-{slug[-5:].upper()}")
for variant, kind in (("2 Posições Fixas Com Chave 22mm", "new"), ("16mm 3 Posições Fixas Com Chave", "trap"),
                      ("3 Posições Com Retorno 22mm", "new"), ("Com Chave 22mm Iluminada 24V", "new")):
    slug = re.sub(r"\W", "", variant.lower())[:14]
    CORPUS[f"https://eletrica-q.com.br/produto/{slug}"] = (kind, f"Chave Seletora {variant} CS-{slug[:5]}", "Metaltex", f"CS-{slug.upper()}")
PAGES = {url: product_page(title, brand, mpn) for url, (_, title, brand, mpn) in CORPUS.items()}
TRUTH = {url: kind for url, (kind, *_) in CORPUS.items()}
STOP = {"de", "da", "do", "com", "para", "e", "preco", "industrial"}


class CorpusSearch(SearchProvider):
    """Buscador local: ordena páginas pela fração de termos da consulta presentes no título (top 5)."""
    code, name = "brave", "Índice de teste"

    def __init__(self):
        self.requests_made, self.queries = 0, []

    @property
    def available(self):
        return True

    def search(self, query, *, count=5):
        self.requests_made += 1; self.queries.append(query)
        stem = lambda w: w[:6] if len(w) > 6 else w.rstrip("s")       # radical simples: seletor/seletora, fixa/fixas
        terms = [stem(t) for t in plain(query).split() if t not in STOP]
        scored = []
        for url, (_, title, brand, mpn) in CORPUS.items():
            text = {stem(w) for w in plain(f"{title} {brand}").split()}
            score = sum(t in text for t in terms) / max(1, len(terms))
            if score >= 0.5: scored.append((-score, hashlib.sha1(url.encode()).hexdigest(), url))
        # Empates em ordem neutra (hash da URL): nem o gabarito nem a ordem do corpus favorecem uma estratégia.
        return [SearchHit(url=url, title="", query=query, rank=i) for i, (*_, url) in enumerate(sorted(scored)[:count])]


def transport(calls):
    def handler(request):
        calls.append(str(request.url))
        if request.url.path == "/robots.txt": return httpx.Response(200, text="User-agent: *\nAllow: /")
        body = PAGES.get(f"https://{request.url.host}{request.url.path}")
        return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)
    return httpx.MockTransport(handler)


def environment():
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for table in (Organization.__table__, User.__table__, LoginSession.__table__, RefinedCatalogRun.__table__,
                  RefinedCatalogItem.__table__, *(m.__table__ for m in RADAR_MODELS)):
        table.create(engine)
    db = Session(engine)
    org = Organization(name="PRM"); db.add(org); db.flush()
    manager = User(organization_id=org.id, name="Gestor", email="g@prm.test", password_hash="x", role="gestor", active=True)
    db.add(manager)
    db.add(RefinedCatalogRun(id="run1", organization_id=org.id, status="published", manifest={
        "run_id": "run1", "source_registry": {"choice": {"kind": "own", "name": "Choice", "code": "choice"}},
        "families": {"signaling": {"label": "Comando e sinalização"}, "current_transformer": {"label": "Transformador de corrente"},
                     "hmi": {"label": "IHM"}, "box_pc": {"label": "Box PC"}}}))
    db.flush()
    for index, (family, title, observations) in enumerate(CATALOG):
        item_id = str(uuid.uuid4())
        payload = {"item_id": item_id, "source_id": "choice", "record_key": f"11{index:010d}", "sku": f"11{index:010d}",
                   "brand_claimed": "", "title_original": title, "title_search": plain(title), "category_original": "",
                   "classification": {"family_id": family}, "attribute_observations": observations,
                   "normalized_hash": f"h{index}"}
        db.add(RefinedCatalogItem(run_id="run1", item_id=uuid.UUID(item_id), source_id="choice", record_key=payload["record_key"],
                                  title_search=payload["title_search"], family_id=family, public_catalog=True, payload=payload))
    db.commit()
    return SimpleNamespace(db=db, org=org, manager=manager, engine=engine)


SETTINGS = Settings(_env_file=None, radar_brave_api_key="test-key-not-real", radar_brave_results_per_query=5,
                    radar_brave_max_queries_per_search=8, radar_brave_daily_query_limit=500, radar_fetch_timeout_seconds=5)


def run(strategy, executions=1):
    """Executa pesquisas automáticas reais (coleta, extração, comparação e ranking) com o orçamento de 8 consultas."""
    CACHE.clear()
    env = environment()
    provider, calls = CorpusSearch(), []
    crawler = lambda: ConfiguredSiteProvider(SETTINGS, transport=transport(calls), guard=lambda u: u, sleeper=lambda _: None)
    for _ in range(executions):
        search, _ = radar_service.create_auto_search(env.db, env.manager, {"region": "Brasil", "segments": [],
                                                                          "strategy": strategy}, 50)
        done = radar_service.execute_search(env.db, search.id, SETTINGS, provider_factory=crawler, search_provider=provider)
        assert done.status == "completed", done.error
    found = {}
    for product in env.db.scalars(select(RadarProduct)):
        url = env.db.scalar(select(RadarEvidence.url).where(RadarEvidence.product_id == product.id).limit(1))
        found[url] = product
    env.db.close(); env.engine.dispose()
    return provider, found


def scoreboard(found):
    confirmed = {u for u, p in found.items() if p.equivalence_level == "confirmed"}
    possible = {u for u, p in found.items() if p.equivalence_level == "possible"}
    real = {u for u, kind in TRUTH.items() if kind == "eq"}
    return {"equivalents_found": len((confirmed | possible) & real), "confirmed_true": len(confirmed & real),
            "possible_true": len(possible & real),
            "false_confirmed": len(confirmed - real), "false_possible": len(possible - real),
            "traps_blocked": len({u for u, p in found.items() if TRUTH.get(u) == "trap"} - confirmed - possible)}


@pytest.fixture(scope="module")
def results():
    out = {strategy: run(strategy) for strategy in ("discovery", "mixed", "equivalents")}
    out.update({f"{strategy} x2": run(strategy, executions=2) for strategy in ("discovery", "mixed")})
    return out


def test_equivalence_queries_come_from_critical_attributes_without_brands_or_connectors():
    env = environment()
    profile = build_profile(env.db, env.org.id)
    anchors = {s["key"]: s["anchors"] for s in profile["segments"]}
    queries = [a["query"] for values in anchors.values() for a in values]
    assert any("3 posições" in q and "com chave" in q and "22mm" in q for q in queries)
    assert any("600/5a" in q or "100/5a" in q for q in queries)
    assert any("7 polegadas" in q and "touch resistivo" in q for q in queries)
    assert any("i5-1235u" in q for q in queries)
    for query in queries:
        assert not re.search(r"webs|rish|vision|usb|hdmi|\d{6,}", query), query      # sem linha própria, conector ou SKU
    env.db.close(); env.engine.dispose()


def test_type_words_in_caps_titles_are_not_banned_as_brands():
    # Títulos "MONITOR INDUSTRIAL ..." fizeram "monitor" virar linha e sumir de "monitor industrial touch ..." (busca real).
    segments = [{"phrases": ["monitor industrial", "monitor industrial atex zona"]},
                {"phrases": ["rele de monitor de tensao", "rele de monitor de fase"]},
                {"phrases": ["fonte de alimentacao industrial", "fonte de alimentacao industrial seasonic"]}]
    banned = banned_words(["MONITOR", "SEASONIC", "Durabook", "WEBS"], segments)
    assert "monitor" not in banned
    assert {"seasonic", "durabook", "webs"} <= banned


def test_mixed_plan_keeps_discovery_queries_and_rotates_both_kinds():
    env = environment()
    profile = refresh_profile(env.db, env.org.id)
    first = generate_queries(profile, 8, strategy="mixed")
    second = generate_queries(profile, 8, strategy="mixed")
    kinds = [q["kind"] for q in first]
    assert kinds.count("equivalence") == 5 and kinds.count("discovery") == 3      # novidades continuam sendo buscadas
    assert first != second
    assert all(q["kind"] == "discovery" for q in generate_queries(profile, 8, strategy="discovery"))
    assert all(q["kind"] == "equivalence" for q in generate_queries(profile, 4, strategy="equivalents"))
    env.db.close(); env.engine.dispose()


def test_equivalence_strategy_finds_more_equivalents_without_more_false_positives(results):
    board = {name: scoreboard(found) for name, (_, found) in results.items()}
    print("\nPlacar (8 consultas por pesquisa):", json.dumps(board, ensure_ascii=False))
    old, mixed, eq_only = board["discovery"], board["mixed"], board["equivalents"]
    assert mixed["equivalents_found"] > old["equivalents_found"]
    assert eq_only["equivalents_found"] > mixed["equivalents_found"]
    assert board["mixed x2"]["equivalents_found"] > board["discovery x2"]["equivalents_found"]   # rodízio entre execuções
    for value in board.values():
        assert value["false_confirmed"] == 0          # nenhuma armadilha vira "equivalência confirmada"
        assert value["false_possible"] <= 1           # "possível" só com dados faltando, nunca com crítico divergente


def test_mixed_strategy_still_discovers_new_products(results):
    _, found = results["mixed"]
    assert any(TRUTH.get(url) == "new" for url in found)


def test_every_trap_is_kept_out_of_confirmed_equivalence():
    """Independe da consulta: cada página-armadilha comparada com o catálogo inteiro."""
    env = environment()
    from app.services.radar_extract import extract_product
    for url, (kind, *_rest) in CORPUS.items():
        if kind != "trap": continue
        product = extract_product(url, PAGES[url], "Loja")
        verdict = classify(product, catalog_candidates(env.db, env.org.id, product))
        assert verdict["equivalence"] != "confirmed" and verdict["status"] != "equivalent", (url, verdict["justification"])
    env.db.close(); env.engine.dispose()


@pytest.mark.parametrize("url", ["https://ihm-e.com.br/produto/cmt3072", "https://eletrica-a.com.br/produto/xb4bg33"])
def test_equivalent_with_incomplete_page_is_kept_as_possible_equivalence(url):
    """Falta touch (IHM) ou posições (seletora) na página: não descarta, sinaliza para validação."""
    env = environment()
    from app.services.radar_extract import extract_product
    product = extract_product(url, PAGES[url], "Loja")
    verdict = classify(product, catalog_candidates(env.db, env.org.id, product))
    assert verdict["equivalence"] == "possible" and verdict["status"] != "equivalent"
    assert "validar" in verdict["justification"]
    env.db.close(); env.engine.dispose()
