"""Mapa competitivo do Dashboard: três parcelas por empresa externa (temos / lacuna / pendente), catálogos de fabricantes
incluídos, composição por família com lacunas de aplicação e atalho filtrado para o Comparador."""
import csv
import json
from types import SimpleNamespace

from app.services import market_map
from app.services.catalog_comparison import pipeline
from app.services.catalog_comparison.adapters import MANUFACTURER_FORMAT, MANUFACTURER_HEADERS
from app.services.catalog_comparison.taxonomy import Classifier
from test_catalog_comparison import client, cmp_db, persist, sources  # noqa: F401  (fixtures)


def run_with(matrix, fontes=None):
    return SimpleNamespace(id="r1", finished_at=None, counts={"matriz": matrix, "fontes": fontes or {}})


def test_states_are_grouped_in_three_parts_and_never_invent_coverage():
    matrix = [
        {"direction": "externo", "source": "eco", "family": "sensor", "estados": {
            "coberto_mesmo_item": 1, "candidato_a_validar": 2, "possivel_lacuna_configuracao": 3, "inconclusivo": 4,
            "excluido": 5, "estado_novo_desconhecido": 6}},
        {"direction": "externo", "source": "eco", "family": "disjuntor", "estados": {"possivel_lacuna_familia": 10}},
        {"direction": "externo", "source": "sincevision", "family": "", "estados": {"classificacao_pendente": 2, "fora_de_foco": 8}},
        {"direction": "proprio", "source": "portwell", "family": "sensor", "estados": {"sem_correspondencia_nos_arquivos": 7, "excluido": 1}},
        {"direction": "proprio", "source": "choice", "family": "sensor", "estados": {"inconclusivo": 3}},
    ]
    data = market_map.build(run_with(matrix, {"portwell": {}, "choice": {}, "eco": {"rejeitados": 0},
                                               "sincevision": {"rejeitados": 1, "lidos": 11}}))
    eco, sv = data["sources"]
    assert [s["code"] for s in data["sources"]] == ["eco", "sincevision"]
    assert (eco["temos"], eco["lacuna"], eco["pendente"], eco["excluidos"]) == (3, 13, 10, 5)     # desconhecido → pendente
    assert eco["partes"]["temos"] == {"confirmado": 1, "a_validar": 2}
    assert eco["total"] == eco["temos"] + eco["lacuna"] + eco["pendente"] == 26
    assert sv["origin"] == "fabricante" and sv["rejected"] == 1 and sv["partes"]["lacuna"]["fora_do_foco"] == 8
    assert data["all"]["total"] == 36 and data["own_total"] == 10                                  # excluído próprio fora
    families = {f["id"]: f for f in data["families"]}
    assert families["disjuntor"]["own"] == 0 and families["disjuntor"]["ext"]["eco"]["lacuna"] == 10   # lacuna de aplicação
    assert families["sensor"]["own"] == 10 and families["(classificação pendente)"]["pending"]
    assert data["missing"] == ["beasensors-asia"]
    assert market_map.build(None) is None


def test_family_labels_are_readable():
    assert market_map.family_label("sensor_porta_automatica") == "Sensor porta automática"
    assert market_map.family_label("rele_seguranca") == "Relé segurança"
    assert market_map.family_label("") == "Classificação pendente"


def test_manufacturer_catalogs_are_classified_by_their_published_category():
    c = Classifier(None)
    assert c.classify("SGI-N030W", "Industrial Sensors / Laser Displacement Sensor / SGI Series", "sincevision")[1] == "sensor_deslocamento"
    assert c.classify("SCB-HCAM-HB1-10m", "Product Accessories / SR Series Cables / SR Series Type I Cable", "sincevision")[1] == "cabo_sensor"
    assert c.classify("SH6-201", "Scientific Imaging / High-Speed Camera / High-Speed HD Series", "sincevision")[:2] == ("visao", "camera_cientifica")
    assert c.classify("IXIO-DT1", "Pedestrian Entrance Sensors / Sliding doors", "beasensors-asia")[1] == "sensor_porta_automatica"
    assert c.classify("PBJ-H", "Pedestrian Entrance Sensors / Knowing act devices | Sliding doors / PUSH PLATES", "beasensors-asia")[1] == "acionador_porta"
    assert c.classify("FOCUS 1", "歩行者検出ソリューション / スライドドア / 詳細 / FOCUS", "beasensors-asia")[1] == "sensor_porta_automatica"
    assert c.classify("LZR®-U920", "Vehicle Sensing Solutions / Vehicle classification", "beasensors-asia")[2] == "veicular"
    assert c.classify("Produto sem regra", "", "beasensors-asia")[1] == ""                             # nunca forçada
    # fontes que não são catálogos de fabricante continuam com as regras anteriores
    assert c.classify("SGI-N030W", "Industrial Sensors / Laser Displacement Sensor", "eco")[1] != "sensor_deslocamento"
    assert c.manufacturer_version == "categorias-fabricantes-1.0.0" and "fabricantes" not in c.version


def manufacturer_csv(path, rows):
    with open(path, "w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter=";")
        writer.writerow(MANUFACTURER_HEADERS)
        for code, model, name, category in rows:
            writer.writerow([MANUFACTURER_FORMAT, "beasensors-asia", "BEA Sensors Asia", code, model, name, "BEA", category, "modelo",
                             "", "https://example.test/" + (code or model), "2026-11-09T00:00:00+00:00", json.dumps({"Aplicação": "x"})])


def test_dashboard_map_includes_manufacturer_catalog_and_links_to_filtered_coverage(sources, cmp_db):
    manufacturer_csv(sources / "Catalogo_Fabricante_beasensors-asia.csv", [
        ("", "IXIO-DT1", "IXIO-DT1", "Pedestrian Entrance Sensors / Sliding doors"),         # sem part number: entra pelo modelo
        ("10IXIODT1", "IXIO-DT1 I", "IXIO-DT1 I", "Industrial Doors & Gates Sensors / High performance doors"),
        ("", "", "", "Accessories"),                                                         # sem identificação: recusado
    ])
    analysis = pipeline.analyze(sources, log=lambda *_: None)
    assert analysis.results["beasensors-asia"].read == 3 and len(analysis.results["beasensors-asia"].variants) == 2
    run, _ = persist(cmp_db.db, cmp_db.org.id, analysis)
    data = market_map.for_organization(cmp_db.db, cmp_db.org.id)
    assert data["run_id"] == str(run.id)
    bea = next(s for s in data["sources"] if s["code"] == "beasensors-asia")
    assert bea["origin"] == "fabricante" and bea["total"] == 2 and bea["lacuna"] == 2 and bea["rejected"] == 1
    gap = next(f for f in data["families"] if f["id"] == "sensor_porta_automatica")
    assert gap["own"] == 0 and gap["ext"]["beasensors-asia"]["total"] == 2
    web = client(cmp_db, cmp_db.seller)
    base = "/api/v1/comparador-catalogos"
    for item in data["sources"]:                                                   # as três parcelas batem com a cobertura
        for bucket in market_map.BUCKETS:
            r = web.get(base + "/coverage", params={"direction": "externo", "source": item["code"], "grupo": bucket})
            assert r.status_code == 200 and r.json()["total"] == item[bucket], (item["code"], bucket)
    assert web.get(base + "/coverage", params={"grupo": "outro"}).status_code == 422
    export = web.get(base + "/export.csv", params={"tipo": "cobertura", "source": "beasensors-asia", "grupo": "lacuna"}).text
    assert export.count("beasensors-asia:") == 2 and '"grupo": "lacuna"' in export.replace('""', '"')
    assert web.get(base + "/config").json()["grupos"]["lacuna"] == "Não temos · lacuna"
