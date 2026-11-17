"""Comparador de catálogos: unidades, adaptadores, pipeline ponta a ponta com fontes sintéticas, persistência idempotente,
revisão humana e permissão de preço. A regressão com os arquivos reais fica em test_catalog_comparison_real.py."""
import csv
import hashlib
import io
import json
import uuid
import zipfile
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import get_db_session
from app.dependencies import get_current_auth, require_module_access
from app.models.catalog_comparison import CMP_MODELS, CmpCoverage, CmpImport, CmpPair, CmpVariant
from app.models.identity import LoginSession, Organization, User
from app.routers import catalog_comparison as router_module
from app.services.catalog_comparison import adapters, matching, pipeline, store, technical
from app.services.catalog_comparison.text import decimal_or_none, fix_mojibake, gtin_status
from app.services.dimensional_csv import HEADERS
from app.services.security import hash_secret

H = {"X-CSRF-Token": "csrf"}


# ---------------------------------------------------------------------------------------------- unidades
def test_decimal_comma_and_thousands():
    assert decimal_or_none("12,50") == Decimal("12.50")
    assert decimal_or_none("1.234,56") == Decimal("1234.56")
    assert decimal_or_none("abc") is None and decimal_or_none("") is None


def test_zero_is_not_a_price():
    offer = adapters.price_offer("pix", "0")
    assert offer.price is None and offer.price_status == "zero_na_origem"


def confirmed(price, condition="regular"):
    return {"condition": condition, "price": price, "currency": "BRL", "blocks": [], "hidden": False,
            "sale_unit": "unidade", "package_quantity": 1, "observed_at": "2026-11-06",
            "region": "SP", "payment_terms": "avista", "freight_included": False, "taxes_included": True}


def test_price_difference_110_vs_100_is_plus_10_percent():
    result = matching.price_comparison([confirmed("110.00")], [confirmed("100.00", "pix")], technically_eligible=True)
    assert result["comparavel"] and result["delta_pct"] == "10.00"


def test_unknown_currency_blocks_price():
    ext = dict(confirmed("100.00", "pix"), currency="")
    result = matching.price_comparison([confirmed("110.00")], [ext], technically_eligible=True)
    assert not result["comparavel"] and "moeda_nao_confirmada" in result["bloqueios"] and result["delta_pct"] is None


def test_price_requires_technical_eligibility():
    result = matching.price_comparison([confirmed("110.00")], [confirmed("100.00", "pix")], technically_eligible=False)
    assert not result["comparavel"] and "par_nao_elegivel_tecnicamente" in result["bloqueios"]


def test_gtin_and_mojibake():
    assert gtin_status("4019169400480") == "valido"
    assert gtin_status("4019169400481") == "digito_invalido"
    assert gtin_status("40191694004E8") == "formato_invalido"
    assert fix_mojibake("EspecificaÃ§Ãµes") == ("Especificações", True)


def test_model_after_compatible_with_is_not_identity():
    assert matching.code_candidates("Bateria compatível com CP1E-N30DR-A Omron") == set()
    assert matching.code_candidates("Botão de Emergência 030PFFAR2FC 2NF") == {"030pffar2fc"}
    assert matching.code_candidates("Inversor 0,75KW", ["1CV"]) == set()


def test_jetson_modules_are_related_platform_not_same_configuration():
    nano = technical.extract("compute.cpu", "nvidia jetson orin nano 8gb", "computer")
    nx = technical.extract("compute.cpu", "nvidia jetson orin nx 16gb", "computer")
    assert technical.match("compute.cpu", technical.reduce_values("compute.cpu", nano), technical.reduce_values("compute.cpu", nx)) == 0.0


def test_single_or_three_phase_input_accepts_single_phase_item():
    both = technical.reduce_values("electrical.phases", technical.extract("electrical.phases", "inversor monofasico/trifasico", "drive"))
    single = technical.reduce_values("electrical.phases", technical.extract("electrical.phases", "inversor monofasico", "drive"))
    assert both == frozenset({1, 3}) and technical.match("electrical.phases", single, both) == 1.0
    assert technical.match("electrical.phases", both, single) == 0.75


def test_hole_is_not_generic_diameter():
    profile = technical.base_profiles()["perfis"]["botao_emergencia"]
    ext = technical.features(profile=profile, subtype="", structured=[("Diâmetro", "30mm", "", {})], title="Botão", description="")
    own = technical.features(profile=profile, subtype="", structured=[("diametro_furacao", "30 mm", "diametro_furacao", {})], title="Botão", description="")
    assert "mechanical.hole" not in ext and own["mechanical.hole"]["value"] == Decimal("30")


# ---------------------------------------------------------------------------------- fontes sintéticas
def own_package(path, empresa, products):
    regras = {"versao": "prm-catalogos-1.0.0", "regras_titulo": [], "regras_categoria": [], "aliases": {"potencia": "potencia"}, "unidades": {}}
    contrato = {"$id": "teste", "required": list(adapters.OWN_REQUIRED)}
    files = {
        "produtos.jsonl": "\n".join(json.dumps(p, ensure_ascii=False) for p in products) + "\n",
        "observacoes.jsonl": "\n".join(json.dumps({"produto_id": p["produto_id"], "atributo": "potencia", "nome_original": "Potência",
                                                   "valor_original": "0,75 kW", "ativo_canonico": True, "status": "ok", "linha_logica": i}, ensure_ascii=False)
                                       for i, p in enumerate(products, 1)) + "\n",
        "contrato.json": json.dumps(contrato), "regras.json": json.dumps(regras),
        "perfil_comparacao.json": json.dumps({"computador_industrial": ["cpu"]}),
        "normalizar.py": "raise SystemExit('nunca executado')\n",
        "pendencias.csv": "pendencia_id,produto_id,codigo,campo,severidade,detalhe,acao_recomendada,status\n"
                          + "".join(f"{p['produto_id']}:q1,{p['produto_id']},sku_ausente_ou_placeholder,sku,alta,SKU fora do padrão,Validar no ERP,aberta\n"
                                    for p in products[:1]),
    }
    manifest = {"empresa": empresa, "versao": "prm-catalogos-1.0.0", "produtos": len(products),
                "arquivos": [{"nome": n, "sha256": hashlib.sha256(c.encode()).hexdigest()} for n, c in files.items()]}
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(f"Base_{empresa}_PRM/{name}", content)
        archive.writestr(f"Base_{empresa}_PRM/manifesto.json", json.dumps(manifest))


def own_product(empresa, number, name, family, subtype="", domain="movimento", price="100.00", hidden="yes", model=None, attrs=None):
    return {"produto_id": f"{empresa}:{number}", "empresa": empresa, "id_origem": str(number), "sku": f"10{number}", "nome": name,
            "familia": family, "subtipo": subtype, "dominio": domain, "papel_comercial": "produto", "fabricante": None,
            "fabricante_status": "nao_confirmado", "modelo_candidato": model, "atributos_canonicos": attrs or {}, "preco": price,
            "preco_status": "positivo", "comparacao_preco_conclusiva": False, "snapshot_sha256": "x", "linha_logica": number,
            "moeda": None, "ocultar_preco": hidden, "bloqueios_preco": ["moeda_nao_confirmada"], "elegivel_catalogo_comercial": True,
            "visibilidade": "visible", "categorias": [], "descricao_texto": ""}


def eco_book(path, rows, headers=adapters.ECO_HEADERS):
    book = Workbook()
    sheet = book.active
    sheet.title = "Produtos"
    sheet.append(list(headers))
    for row in rows:
        sheet.append(row)
    book.save(path)


def dimensional_csv(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(HEADERS))
        writer.writeheader()
        for row in rows:
            writer.writerow({h: row.get(h, "") for h in HEADERS})


@pytest.fixture
def sources(tmp_path):
    attrs = {"potencia": {"texto": "0,75 kW", "status": "ok", "escopo": "", "observacao_id": "o1", "base_valor": "x"},
             "alimentacao_entrada": {"texto": "200-240 V CA", "status": "ok", "escopo": "", "observacao_id": "o2", "base_valor": "x"},
             "fases": {"texto": "Monofásico", "status": "ok", "escopo": "", "observacao_id": "o3", "base_valor": "x"},
             "corrente_saida": {"texto": "4,2 A", "status": "ok", "escopo": "", "observacao_id": "o4", "base_valor": "x"}}
    own_package(tmp_path / "Base_Portwell_PRM_Completa.zip", "portwell", [
        own_product("portwell", 1, "Inversor De Frequência Monofásico 200-240V 0,75KW (1CV) 4,2A - KC100-2S-0R75G",
                    "inversor_frequencia", "a_detalhar", model="1CV", attrs=attrs)])
    own_package(tmp_path / "Base_Choice_PRM_Completa.zip", "choice", [
        own_product("choice", 2, "Botão de Emergência 030PFFAR2FC 2NF Metálico 30mm", "botao_emergencia", "emergencia",
                    domain="comando_sinalizacao", price=None, model="030PFFAR2FC")])
    eco_book(tmp_path / "eco.xlsx", [
        ["P1", "Inversor de Frequência 0,75kW 220V Monofásico CFW100", "https://eco.example/p1", "WEG", "1.000,00", "1.050,00", "Em estoque",
         "Especificações técnicas de P1 Característica Detalhes Potência 0,75kW Número de Fases 1AC Tensão Nominal 200-240VCA Corrente de saída 4,2A O inversor..."],
        ["P007280", "Botão de Emergência 030PFFAR2FC Elfin", "https://eco.example/p2", "ELFIN", "50,00", "52,00", "Em estoque", "Botão"],
        ["P3", "Bateria compatível com KC100-2S-0R75G", "https://eco.example/p3", "X", "0", "0", "Fora de estoque", ""],
        ["4574", "Produto teste", "", "", "1", "1", "Em estoque", ""],
    ])
    dimensional_csv(tmp_path / "dimensional.csv", [
        {"product_id": "10", "sku": "297449", "nome": "Cabo Profinet 2x2 6XV18402AU10 Siemens", "referencia": "6XV18402AU10", "ean": "4019169400480",
         "marca": "Siemens", "categoria": "Automação Industrial > Cabos de Automação Industrial", "preco": "13.32", "preco_de": "13.32",
         "estoque": "99999", "disponibilidade": "Em estoque", "especificacoes": "Formação: 2x2 | Seção transversal (bitola): 22AWG",
         "ncm": "https://ncm.example/x", "url": "javascript:alert(1)"},
        {"product_id": "11", "sku": "1361474", "nome": "Cabo Flexível 1KV 4X10MM2", "referencia": "1.2E+5", "ean": "4019169400480",
         "marca": "Nbr", "categoria": "Fios e Cabos > Cabo de baixa tensão", "preco": "47.99", "preco_de": "47.99", "estoque": "5",
         "disponibilidade": "Em estoque", "especificacoes": ""},
        {"product_id": "12", "sku": "162321", "nome": "Inversor Frequência Monofásico/Trifásico 200-240VCA 4,2A 0,75KW Sinamics 6SL32105BB175UV1",
         "referencia": "6SL32105BB175UV1", "marca": "Siemens", "categoria": "Automação Industrial > Inversor de frequência", "preco": "1154.44",
         "preco_de": "1154.44", "estoque": "99999", "disponibilidade": "Em estoque", "especificacoes": ""},
    ])
    return tmp_path


def test_unknown_eco_header_stops_load_with_readable_message(tmp_path):
    path = tmp_path / "eco.xlsx"
    eco_book(path, [], headers=("Codigo", "Nome", "link", "Marca", "Preco", "Preco_cartao", "Estoque", "Descricao"))
    with pytest.raises(adapters.LayoutError, match="Preco_pix"):
        adapters.EcoXlsxAdapter().read(path)


def test_tampered_package_is_rejected(sources):
    path = sources / "Base_Portwell_PRM_Completa.zip"
    data = path.read_bytes()
    with zipfile.ZipFile(path) as archive:
        members = {n: archive.read(n) for n in archive.namelist()}
    members["Base_portwell_PRM/produtos.jsonl"] += b"\n"
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    with pytest.raises(adapters.LayoutError, match="SHA-256"):
        adapters.OwnPackageAdapter().read(path)
    path.write_bytes(data)


def test_pipeline_covers_every_record_in_both_directions(sources):
    analysis = pipeline.analyze(sources, log=lambda *_: None)
    assert analysis.missing_sources == []
    keys = {i.key for i in analysis.items.values()}
    assert len(keys) == 9 and {c["key"] for c in analysis.coverage} == keys and len(analysis.coverage) == 9
    by_key = {c["key"]: c for c in analysis.coverage}
    assert by_key["eco:4574"]["state"] == "excluido"
    assert any(c["ean"] == "4019169400480" for c in analysis.ean_conflicts)
    assert analysis.items["dimensional:1361474"].codes == set()                       # notação científica não vira código
    assert analysis.items["dimensional:297449"].flags["ncm_com_url"]
    pairs = {(p["external_key"], p["own_key"]): p for p in analysis.pairs}
    button = pairs[("eco:P007280", "choice:2")]
    assert "codigo_modelo" in button["retrieval"] and button["decision"] == "candidato_a_validar"
    assert not any("codigo_modelo" in p["retrieval"] for (e, _), p in pairs.items() if e == "eco:P3")
    inverter = pairs[("dimensional:162321", "portwell:1")]
    assert inverter["decision"] not in pipeline.TECH_ELIGIBLE                       # potência sozinha não homologa
    assert all(not p["price"]["comparavel"] for p in analysis.pairs)


@pytest.fixture
def cmp_db():
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for table in (Organization.__table__, User.__table__, LoginSession.__table__, *(m.__table__ for m in CMP_MODELS)):
        table.create(engine)
    session = Session(engine)
    org = Organization(name="PRM")
    session.add(org); session.flush()
    manager = User(organization_id=org.id, name="Gestor", email="g@prm.test", password_hash="x", role="gestor", active=True)
    seller = User(organization_id=org.id, name="Vendedor", email="v@prm.test", password_hash="x", role="vendedor", active=True)
    session.add_all([manager, seller]); session.commit()
    yield SimpleNamespace(db=session, org=org, manager=manager, seller=seller)
    session.close(); engine.dispose()


def persist(db, org_id, analysis):
    imports, ids = {}, {}
    for code, result in sorted(analysis.results.items()):
        record, created, keys = store.import_result(db, org_id, result, analysis.versions["classificacao"], log=lambda *_: None)
        imports[code] = (record, created); ids.update(keys)
    run = store.save_run(db, org_id, analysis, imports, ids, duration=1.0)
    # Synthetic runs are published explicitly only in this fixture. The real
    # publication service rejects incomplete/rejected competitor snapshots.
    from app.models.catalog_comparison import CmpPublication
    from datetime import datetime, timezone
    pointer = db.get(CmpPublication, org_id)
    if pointer is None:
        pointer = CmpPublication(organization_id=org_id, run_id=run.id, published_at=datetime.now(timezone.utc))
        db.add(pointer)
    pointer.run_id = run.id
    db.commit()
    return run, imports


def client(cmp_db, user):
    app = FastAPI(); app.include_router(router_module.router, dependencies=[Depends(require_module_access)])
    auth = SimpleNamespace(user=user, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))
    app.dependency_overrides[get_current_auth] = lambda: auth
    app.dependency_overrides[get_db_session] = lambda: cmp_db.db
    return TestClient(app)


def test_reimport_is_idempotent_and_human_review_prevails(sources, cmp_db):
    db = cmp_db.db
    first = pipeline.analyze(sources, log=lambda *_: None)
    run1, imports1 = persist(db, cmp_db.org.id, first)
    variants = db.scalar(select(func.count()).select_from(CmpVariant))
    assert variants == 9 and all(created for _, created in imports1.values())
    assert db.scalar(select(func.count()).select_from(CmpCoverage).where(CmpCoverage.run_id == run1.id)) == 9

    pair = db.scalar(select(CmpPair).where(CmpPair.run_id == run1.id, CmpPair.external_key == "eco:P007280", CmpPair.own_key == "choice:2"))
    web = client(cmp_db, cmp_db.manager)
    response = web.post("/api/v1/comparador-catalogos/reviews", headers=H,
                        json={"pair_id": str(pair.id), "decision": "mesmo_item", "justification": "mesmo código e fabricante conferidos"})
    assert response.status_code == 201, response.text
    assert pair.decision_source == "regra"  # publication is immutable; review enters a new analysis
    assert client(cmp_db, cmp_db.seller).post("/api/v1/comparador-catalogos/reviews", headers=H, json={
        "pair_id": str(pair.id), "decision": "rejeitado", "justification": "sem permissão"}).status_code == 403

    second = pipeline.analyze(sources, reviews=store.load_reviews(db, cmp_db.org.id), log=lambda *_: None)
    run2, imports2 = persist(db, cmp_db.org.id, second)
    assert not any(created for _, created in imports2.values())
    assert db.scalar(select(func.count()).select_from(CmpVariant)) == variants          # nada duplicado
    assert db.scalar(select(func.count()).select_from(CmpImport).where(CmpImport.status == "active")) == 4
    reviewed = db.scalar(select(CmpPair).where(CmpPair.run_id == run2.id, CmpPair.external_key == "eco:P007280", CmpPair.own_key == "choice:2"))
    assert reviewed.decision == "mesmo_item_confirmado" and reviewed.decision_source == "revisao"


def test_hidden_prices_never_reach_users_without_permission(sources, cmp_db):
    analysis = pipeline.analyze(sources, log=lambda *_: None)
    persist(cmp_db.db, cmp_db.org.id, analysis)
    seller, manager = client(cmp_db, cmp_db.seller), client(cmp_db, cmp_db.manager)
    base = "/api/v1/comparador-catalogos"
    pair_id = seller.get(base + "/pairs", params={"q": "portwell:1"}).json()["itens"][0]["id"]
    own_offers = seller.get(f"{base}/pairs/{pair_id}").json()["proprio_detalhe"]["ofertas"]
    assert own_offers and all(o["preco"] is None and o["oculto"] for o in own_offers)
    assert "100.00" not in seller.get(f"{base}/pairs/{pair_id}").text
    managed = manager.get(f"{base}/pairs/{pair_id}").json()["proprio_detalhe"]["ofertas"]
    assert any(o["preco"] == "100.00" for o in managed)
    export = seller.get(base + "/export.csv", params={"tipo": "ofertas", "source": "portwell"}).text
    assert "oculto" in export and "100.00" not in export
    assert "100.00" in manager.get(base + "/export.csv", params={"tipo": "ofertas", "source": "portwell"}).text
    overview = seller.get(base + "/overview").json()
    assert overview["registros_cobertura"] == 9 and overview["pares_preco_comparavel"] == 0
    assert seller.get(base + "/prices").json()["mensagem"] == "0 pares com preço comparável"
    coverage = seller.get(base + "/coverage", params={"direction": "externo", "source": "dimensional"}).json()
    assert coverage["total"] == 3


def test_data_to_verify_lists_missing_and_incorrect_records(sources):
    analysis = pipeline.analyze(sources, log=lambda *_: None)
    by_code = {}
    for issue in analysis.issues:
        by_code.setdefault(issue["code"], set()).add(issue["key"])
    assert {"dimensional:297449", "dimensional:1361474"} <= by_code["ean_conflito"]
    assert "dimensional:1361474" in by_code["referencia_notacao_cientifica"] and "dimensional:297449" in by_code["ncm_com_url"]
    assert "dimensional:1361474" in by_code["sem_especificacao"] and "eco:P3" in by_code["preco_zero"]
    assert "eco:4574" in by_code["registro_teste"] and "portwell:1" in by_code["fabricante_nao_confirmado"]
    assert "pacote:sku_ausente_ou_placeholder" in by_code                      # pendência declarada no pendencias.csv do pacote
    assert analysis.quality["total"] == len(analysis.issues) and analysis.quality["tipos"]
    assert any("moeda" in note for note in analysis.quality["observacoes_gerais"])


def test_data_to_verify_is_persisted_and_exposed(sources, cmp_db):
    analysis = pipeline.analyze(sources, log=lambda *_: None)
    persist(cmp_db.db, cmp_db.org.id, analysis)
    web = client(cmp_db, cmp_db.seller)
    base = "/api/v1/comparador-catalogos"
    listing = web.get(base + "/issues", params={"code": "ean_conflito"}).json()
    assert listing["total"] == 2 and {i["chave"] for i in listing["itens"]} == {"dimensional:297449", "dimensional:1361474"}
    assert web.get(base + "/quality").json()["total"] == len(analysis.issues)
    assert web.get(base + "/overview").json()["qualidade"]["total"] == len(analysis.issues)
    export = web.get(base + "/export.csv", params={"tipo": "pendencias", "severity": "alta"}).text
    assert "ean_conflito" in export and "estoque_sentinela" not in export
    summary = store.dashboard_summary(cmp_db.db, cmp_db.org.id)
    assert summary["registros"] == 9 and summary["pendencias"] == len(analysis.issues) and summary["principais"]


def test_item_level_review_marks_external_item_without_equivalent(sources):
    first = pipeline.analyze(sources, log=lambda *_: None)
    before = {c["key"]: c for c in first.coverage}["eco:P007280"]
    assert before["state"] == "candidato_a_validar"
    review = {"decision": "rejeitado", "justification": "pesquisado: peça de sistema que não vendemos",
              "versions": first.versions, "snapshots": {"eco": first.results["eco"].sha256}}
    stale = {**review, "snapshots": {"eco": "outro-sha"}}
    second = pipeline.analyze(sources, reviews={("eco:P007280", matching.NO_EQUIVALENT): review}, log=lambda *_: None)
    after = {c["key"]: c for c in second.coverage}["eco:P007280"]
    assert after["state"] in {"possivel_lacuna_configuracao", "possivel_lacuna_familia"}
    assert after["reason"].startswith("Revisão humana: sem equivalente") and "não vendemos" in after["reason"]
    assert not any(p["own_key"] == matching.NO_EQUIVALENT for p in second.pairs)   # não cria par fictício
    third = pipeline.analyze(sources, reviews={("eco:P007280", matching.NO_EQUIVALENT): stale}, log=lambda *_: None)
    assert {c["key"]: c for c in third.coverage}["eco:P007280"]["state"] == "candidato_a_validar"   # evidência mudou: não vale


def test_confirmed_pair_prevails_over_item_level_review():
    item = SimpleNamespace(flags={}, family="botao_comando", domain="comando")
    pairs = [{"decision": "alternativa_tecnica_validada", "own_source": "choice", "reason": ""}]
    state, _, _ = matching.external_state(item, pairs, {"botao_comando"}, {"comando"}, "sem equivalente")
    assert state == "coberto_alternativa"
    state, reason, _ = matching.external_state(item, [{"decision": "inconclusivo_por_dados", "own_source": "choice", "reason": "x"}],
                                               {"botao_comando"}, {"comando"}, "sem equivalente")
    assert state == "possivel_lacuna_configuracao" and "Revisão humana" in reason
