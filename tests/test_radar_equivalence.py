"""Comparação técnica ponderada por categoria (Radar 2.0): identidade, equivalência funcional e similaridade técnica."""
import copy
from decimal import Decimal
from pathlib import Path

import pytest

from app.services import radar_equivalence as eq
from app.services.radar_compare import classify
from app.services.radar_equivalence import (ATTRIBUTE_LABELS, EXTRACTORS, PROFILES, REQUIRED, TIER_WEIGHTS, Comparator,
                                            compare, item_features, product_family, product_features)


def obs(code, name, value):
    return {"attribute_code": code, "raw_name": name, "raw_value": value, "knowledge_state": "known"}


def catalog_item(item_id, title, family, observations=(), **extra):
    return {"item_id": item_id, "source_id": "choice", "record_key": f"11{item_id:0>10}", "title_original": title,
            "classification": {"family_id": family}, "attribute_observations": list(observations), **extra}


HMI_7 = catalog_item("1", "IHM 7\" Touch Resistivo 800x480", "hmi", [
    obs("display.size", "Tamanho da tela", "7″ (178mm)"), obs("display.touch", "Tipo de Touch", "Resistivo"),
    obs("display.resolution", "Resolução da Tela", "800x480"), obs("electrical.voltage.unspecified", "Tensão", "24 Vcc"),
    obs("ports.usb", "USB", "1x USB 2.0"), obs("display.outputs", "Saídas de Vídeo", "1x HDMI"),
    obs("communication.protocol", "Protocolo", "Ethernet, Modbus-RTU, Modbus-TCP, RS232, RS485")])
BOX_PC = catalog_item("2", "Box PC Industrial Fanless Intel Core i5-1235U 8GB SSD 500GB", "box_pc", [
    obs("compute.cpu.model", "Processador", "Intel Core i5-1235U"), obs("compute.ram", "Memória", "8GB"),
    obs("compute.storage", "Armazenamento", "500GB"), obs("ports.usb", "USB", "4x USB 3.0, 1x USB 2.0"),
    obs("display.outputs", "Saídas de Vídeo", "3x HDMI"), obs("electrical.supply.type", "Tipo de Alimentação", "DC 9 ~ 36V")])
SELECTOR = catalog_item("3", "Seletora Com Chave 3 Posições Fixas 2NA Plástico 22mm IP65", "signaling", [
    obs("unmapped.tipo", "Tipo", "Seletora"), obs("unmapped.operacao", "Operação", "3 Posições Fixas"),
    obs("unmapped.com_chave", "Com chave", "Sim"), obs("physical.diameter", "Diâmetro", "22mm"),
    obs("electrical.contacts", "Contatos", "2NA"), obs("physical.material", "Material", "Plástico")])
CT_100 = catalog_item("4", "Transformador de Corrente Bipartido RISH 100A/5A Classe 1", "current_transformer", [
    obs("unmapped.primario", "Primário", "100 A"), obs("unmapped.secundario", "Secundário", "5 A"),
    obs("unmapped.nucleo", "Núcleo", "Bipartido")])


def row(result, code):
    return next(r for r in result["attributes"] if r["code"] == code)


# 1. Mesma função, conectores secundários diferentes ------------------------------------------------------------------
def test_hmi_with_different_usb_and_hdmi_counts_is_still_a_functional_equivalent():
    product = {"title": "IHM Weintek 7 polegadas touch resistiva 800x480 2 portas USB 2 HDMI", "brand": "Weintek",
               "description": "Alimentação 24Vcc. Protocolos Modbus RTU e Modbus TCP."}
    result = compare(product, HMI_7)
    assert result["level"] == "functional_equivalence" and not result["blockers"]
    assert row(result, "ports.usb")["result"] == "diferente" and row(result, "ports.usb")["tier"] == "secondary"
    assert row(result, "ports.hdmi")["tier"] == "secondary"
    assert result["similarity"] >= 0.9                     # USB/HDMI quase não pesam numa IHM
    verdict = classify(product, [HMI_7])
    assert verdict["status"] == "equivalent" and "secundários" in verdict["justification"]
    assert verdict["related"][0]["attributes"][0]["label"] == "Tipo/família do equipamento"


def test_box_pc_with_same_processor_and_other_connectors_is_equivalent_but_arm_is_not():
    same = {"title": "Computador industrial fanless Intel Core i5-1235U 8GB RAM 6 portas USB 2 HDMI", "brand": "Acme"}
    assert compare(same, BOX_PC)["level"] == "functional_equivalence"
    arm = {"title": "Box PC industrial ARM Rockchip RK3568 8GB RAM 4 portas USB 3 HDMI", "brand": "Acme"}
    result = compare(arm, BOX_PC)
    assert result["level"] == "incompatible" and any("Arquitetura" in b for b in result["blockers"])


# 2. Conectores parecidos, função principal diferente -----------------------------------------------------------------
def test_gateway_with_the_same_connectors_as_an_hmi_is_a_different_function():
    gateway = {"title": "Gateway Modbus RTU para Modbus TCP 2x RS485 1x RJ45 1 USB 1 HDMI 24Vcc", "brand": "Acme",
               "description": "Alimentação 24Vcc. Protocolos Modbus RTU e Modbus TCP."}
    result = compare(gateway, HMI_7)
    assert product_family(gateway) == "gateway"
    assert result["level"] == "different_function" and result["similarity"] == 0
    assert [r["code"] for r in result["attributes"]] == ["family"]       # conectores nem entram na conta
    assert classify(gateway, [HMI_7])["status"] != "equivalent"


def test_incompatible_critical_attribute_blocks_equivalence_even_with_high_score():
    keypad = {"title": "IHM 7 polegadas sem touch 800x480 24Vcc 1 porta USB 1 HDMI", "brand": "Acme",
              "description": "Protocolos Modbus RTU e Modbus TCP."}
    result = compare(keypad, HMI_7)
    assert result["similarity"] >= EQUIVALENCE_THRESHOLD
    assert result["level"] == "incompatible" and row(result, "display.touch")["result"] == "impede equivalência"
    assert classify(keypad, [HMI_7])["status"] != "equivalent"


EQUIVALENCE_THRESHOLD = 0.75


def test_wireless_selector_is_not_equivalent_to_a_wired_one():
    wired = {"title": "Chave seletora 22mm 3 posições fixas com chave 2NA", "brand": "Schneider"}
    wireless = catalog_item("9", "Seletora Wireless com Chave 3 Posições Fixas Enocean 22mm", "signaling",
                            [obs("unmapped.tipo", "Tipo", "Seletora")])
    assert compare(wired, SELECTOR)["level"] == "functional_equivalence"
    assert compare(wired, wireless)["level"] == "incompatible"


def test_ac_and_dc_supply_never_match():
    relay_dc = {"title": "Relé Monitor de Tensão - 24Vcc | Mín. 18V~24V Máx. 24V~30V", "brand": "CCA"}
    ours = catalog_item("5", "Relé de monitor de tensão BA9054 24 Vca 50-500Vca", "unknown",
                        category_original="Monitorar e proteger > Relés de monitoramento")
    result = compare(relay_dc, ours)
    assert product_family(relay_dc) == "monitoring_relay"
    # Nosso título cita duas tensões CA (24 V de alimentação e 50–500 V monitorados): o valor fica sem comparação,
    # mas CA × CC é inequívoco e impede a equivalência.
    assert result["level"] == "incompatible" and row(result, "electrical.supply_kind")["match"] == 0
    assert eq.match_value("electrical.supply", (Decimal(24), Decimal(24), "AC"), (Decimal(24), Decimal(24), "DC")) == 0


# 3. Atributos ausentes ----------------------------------------------------------------------------------------------
def test_missing_attributes_are_neither_equal_nor_different():
    sparse = {"title": "IHM 7 polegadas", "brand": "Acme"}
    result = compare(sparse, HMI_7)
    compared = {r["code"] for r in result["attributes"]}
    assert compared == {"family", "function.subtype", "display.size"}
    assert result["similarity"] == 1.0 and result["coverage"] < 0.4
    # Sem touch informado não se CONFIRMA equivalência, mas o candidato não é descartado: fica para validação.
    assert result["level"] == "possible_equivalence"
    verdict = classify(sparse, [HMI_7])
    assert verdict["status"] != "equivalent" and verdict["equivalence"] == "possible"
    assert "validar touchscreen" in verdict["justification"]
    assert {m["code"] for m in result["missing"]} >= {"display.touch", "display.touch_tech", "display.resolution"}
    assert all(m["reason"].startswith("não informado") for m in result["missing"])
    assert "Touchscreen" in result["required_missing"]


def test_nothing_is_invented_from_absent_words():
    family = product_family({"title": "IHM 7 polegadas 24Vcc"})
    attrs = product_features({"title": "IHM 7 polegadas 24Vcc", "description": "Equipamento robusto."}, family)
    assert "display.touch" not in attrs and "ports.usb" not in attrs and "protection.ip" not in attrs
    assert attrs["display.size"] == {"value": Decimal("7"), "source": "título"}


def test_conflicting_values_in_the_same_source_are_not_compared():
    product = {"title": "IHM touch resistiva", "description": "Disponível em 7 polegadas e 10 polegadas."}
    attrs = product_features(product, "hmi")
    assert attrs["display.size"].get("conflict") is True and attrs["display.size"]["value"] is None
    result = compare(product, HMI_7)
    assert "display.size" not in {r["code"] for r in result["attributes"]}
    assert any(m["code"] == "display.size" and "conflitantes" in m["reason"] for m in result["missing"])


# 4. Identidade exata ------------------------------------------------------------------------------------------------
def test_exact_manufacturer_and_part_number_still_wins_over_attribute_differences():
    ours = catalog_item("6", "IHM Acme HX-7000A 7\" Touch Resistivo", "hmi",
                        [obs("display.size", "Tamanho da tela", "7\"")], brand_claimed="Acme")
    product = {"title": "IHM Acme HX-7000A 10 polegadas", "brand": "Acme", "part_number": "HX-7000A"}
    verdict = classify(product, [ours])
    assert verdict["status"] == "registered" and verdict["score"] == 1
    assert verdict["related"][0]["level"] == "identity" and "part number" in verdict["related"][0]["identity"]


def test_identity_rank_is_independent_from_better_technical_matches():
    twin = catalog_item("7", "IHM 7\" Touch Resistivo 800x480 24Vcc", "hmi", HMI_7["attribute_observations"])
    ours = catalog_item("8", "IHM Acme HX-7000A", "hmi", brand_claimed="Acme")
    product = {"title": "IHM Acme HX-7000A 7 polegadas touch resistiva 800x480 24Vcc", "brand": "Acme", "part_number": "HX-7000A"}
    verdict = classify(product, [twin, ours])
    assert verdict["status"] == "registered" and verdict["related"][0]["item_id"] == "8"


# 5. Pesos por categoria ---------------------------------------------------------------------------------------------
def tier_of(family, code):
    profile = PROFILES[family]
    return next((tier for tier in ("critical", "relevant", "secondary") if code in profile.get(tier, [])), None)


def test_weights_depend_on_the_category():
    assert tier_of("gateway", "communication.interfaces") == "critical"
    assert tier_of("hmi", "communication.interfaces") == "secondary"
    for family in ("hmi", "panel_pc", "box_pc"):
        assert tier_of(family, "ports.usb") == tier_of(family, "ports.hdmi") == "secondary"
    for code in ("display.touch", "display.touch_tech", "display.size", "function.subtype"):
        assert tier_of("hmi", code) == "critical"
    for code in ("compute.architecture", "compute.cpu", "function.subtype"):
        assert tier_of("box_pc", code) == "critical"
    assert tier_of("switch", "network.port_total") == "critical"        # portas definem um switch
    layouts = {tuple(tuple(PROFILES[f].get(t, [])) for t in ("critical", "relevant", "secondary")) for f in PROFILES}
    assert len(layouts) == len(PROFILES)                                   # nenhuma ponderação genérica repetida
    assert TIER_WEIGHTS["critical"] > TIER_WEIGHTS["relevant"] > TIER_WEIGHTS["secondary"]


def test_every_profile_is_consistent_and_documented():
    doc_path = Path(__file__).resolve().parents[1] / "docs" / "RADAR_COMPARACAO.md"
    if not doc_path.exists():  # a imagem Docker não leva docs/ (.dockerignore); o teste vale no repositório/CI
        pytest.skip("docs/ fora da imagem")
    doc = doc_path.read_text(encoding="utf-8")
    for family, profile in PROFILES.items():
        codes = profile.get("critical", []) + profile.get("relevant", []) + profile.get("secondary", [])
        assert profile.get("critical"), family
        assert len(codes) == len(set(codes)), family
        assert set(profile.get("blockers", [])) <= set(codes), family
        assert set(REQUIRED.get(family, [])) <= set(codes), family
        for code in codes:
            assert code in ATTRIBUTE_LABELS, code
            assert code in EXTRACTORS or code in {"function.subtype", "electrical.supply_kind"}, code
        assert f"`{family}`" in doc, family
    assert set(REQUIRED) <= set(PROFILES)


# 6. Normalização de unidades, nomes e valores --------------------------------------------------------------------------
@pytest.mark.parametrize(("family", "code", "structured", "text", "expected"), [
    ("monitor", "display.size", ("Tamanho da tela", "15.6\""), "Monitor industrial 15,6 polegadas", Decimal("15.6")),
    ("box_pc", "compute.storage", ("Armazenamento", "1TB"), "Box PC SSD de 1000GB", Decimal("1000")),
    ("signaling", "mechanical.diameter", ("Diâmetro", "22 mm"), "Botão Ø22mm", Decimal("22")),
    ("current_transformer", "ct.primary", ("Primário", "100 A"), "TC bipartido 100/5A", 100),
])
def test_units_and_attribute_names_are_normalised(family, code, structured, text, expected):
    from_spec = eq.features(family=family, structured=[(structured[0], structured[1], None)])
    from_title = eq.features(family=family, title=text)
    assert from_spec[code]["value"] == from_title[code]["value"] == expected


def test_supply_notations_are_equivalent():
    a = eq.features(family="hmi", structured=[("Tipo de Alimentação", "DC 24V", "electrical.supply.type")])
    b = eq.features(family="hmi", title="IHM 7 polegadas 24 Vcc")
    assert a["electrical.supply"]["value"][:2] == b["electrical.supply"]["value"][:2]
    assert a["electrical.supply_kind"]["value"] == b["electrical.supply_kind"]["value"] == "DC"
    assert eq.match_value("electrical.supply", a["electrical.supply"]["value"], b["electrical.supply"]["value"]) == 1.0


def test_current_transformer_ratio_and_secondary_block_equivalence():
    same = {"title": "Transformador de corrente bipartido 100/5A", "brand": "JNG"}
    partial = compare(same, CT_100)      # sem classe e janela: possível, nunca equivalência completa
    assert partial["level"] == "possible_equivalence"
    assert {"Classe de exatidão", "Janela/abertura"} <= set(partial["required_missing"])
    full_ours = catalog_item("41", "Transformador de Corrente Bipartido 100A/5A Classe 1", "current_transformer", [
        obs("unmapped.primario", "Primário", "100 A"), obs("unmapped.secundario", "Secundário", "5 A"),
        obs("unmapped.nucleo", "Núcleo", "Bipartido"), obs("unmapped.classe", "Classe de Precisão", "1"),
        obs("unmapped.janela", "Tamanho da Abertura", "24 x 36 mm")])
    full = {"title": "Transformador de corrente bipartido 100/5A classe 1 janela 36 mm", "brand": "JNG"}
    assert compare(full, full_ours)["level"] == "functional_equivalence"
    one_amp = {"title": "Transformador de corrente bipartido 100/1A", "brand": "JNG"}
    assert compare(one_amp, CT_100)["level"] == "incompatible"
    other_rating = {"title": "Transformador de corrente bipartido 600/5A", "brand": "JNG"}
    assert compare(other_rating, CT_100)["level"] == "technical_similarity"


PANEL_PC_10 = catalog_item("5", "Painel PC Industrial PULSE-2210R 10.1\" Touch Resistivo IP65 Intel Core I5-1135G7 8GB",
                           "panel_pc", [obs("display.size", "Tela", "10.1\""), obs("display.touch", "Touch", "Resistivo"),
                                        obs("compute.cpu.model", "Processador", "Intel Core i5-1135G7")])
PUSH_BUTTON = catalog_item("6", "Botão de Pulso Branco Iluminado 1NA+1NF Plástico 22mm IP65 230 V ca", "signaling", [
    obs("physical.diameter", "Diâmetro", "22mm"), obs("electrical.contacts", "Contatos", "1NA+1NF")])


def test_touch_screen_kit_is_not_a_possible_panel_pc_without_any_computer_attribute():
    # Busca real 04/11: "Kit Painel Sensível ao Toque Resistivo 10.1\"" (película touch) virou possível painel PC.
    kit = {"title": "Kit Painel Sensível ao Toque Resistivo 10.1\" Formato 16:9", "brand": "Playtix"}
    assert compare(kit, PANEL_PC_10)["level"] not in ("possible_equivalence", "functional_equivalence")
    real = {"title": "Industrial Painel PC SP-6500 touch resistivo IP65", "brand": "Acme"}   # família identificada: segue possível
    assert compare(real, PANEL_PC_10)["level"] == "possible_equivalence"
    unnamed = {"title": "Tela touch resistiva 10.1\" Intel Core i5-1135G7", "brand": "Acme"}  # com processador: possível
    assert compare(unnamed, PANEL_PC_10)["level"] in ("possible_equivalence", "functional_equivalence")


def test_processor_or_capacity_in_the_title_is_not_a_manufacturer_code():
    # Busca real 04/11: "Mini PC Industrial Coslitech Intel Core i5-1235U" (PN extraído "I5-1235U") virou "já cadastrado".
    from app.services.radar_compare import identifier_strength
    for spec in ("I5-1235U", "i7-1255U", "N5100", "128GB", "8GB", "IP68"):
        assert identifier_strength(spec) == "", spec
    assert identifier_strength("WEBS-BD12I5") == "strong" and identifier_strength("6ES7214-1AG40-0XB0") == "strong"
    mini_pc = {"title": "Mini PC Industrial Coslitech Intel Core i5-1235U - 3 portas", "part_number": "I5-1235U",
               "description": "Mini PC industrial com processador Intel Core i5-1235U, 3 portas LAN, 3 HDMI, 4 USB 3.0."}
    verdict = classify(mini_pc, [BOX_PC])
    assert verdict["status"] != "registered" and verdict["related"][0]["level"] in ("possible_equivalence", "functional_equivalence")
    tablet = {"title": "PiPO X4, Windows 10, Display 10.1\", IP67 Rugged Tablet, Intel Pentium 6GB 128GB", "brand": "PiPO",
              "part_number": "128GB"}
    assert classify(tablet, [BOX_PC])["status"] != "possible_duplicate"


def test_illuminated_button_pairs_with_our_item_of_the_same_led_voltage():
    # Busca real 04/11: "Botão Easy Pulso Iluminado 24V 22mm" foi pareado com o nosso botão 230 V ca.
    ours_230 = catalog_item("7", "Botão Easy Pulso Iluminado 22mm Azul 230 V ca", "signaling", [
        obs("physical.diameter", "Diâmetro", "22mm"), obs("electrical.supply", "Alimentação", "230 V ca")])
    ours_24 = catalog_item("8", "Botão de Pulso Verde Iluminado Metálico 22mm 1NA 24 V cc", "signaling", [
        obs("physical.diameter", "Diâmetro", "22mm"), obs("electrical.supply", "Alimentação", "24 V cc")])
    found = {"title": "Botão Easy Pulso Iluminado 24V 22mm - UP Electronic", "brand": "UP Electronic"}
    verdict = classify(found, [ours_230, ours_24])
    assert verdict["related"][0]["item_id"] == "8" and verdict["status"] == "equivalent"


def test_pulsador_means_momentary_push_button():
    metaltex = {"title": "Botão Pulsador Iluminado 22mm Plástico - Azul 220v - 1na+1nf", "brand": "Metaltex"}
    result = compare(metaltex, PUSH_BUTTON)
    assert row(result, "signaling.return")["theirs"] == "Com retorno"
    assert result["level"] == "functional_equivalence"


# 7. Catálogo intocado -----------------------------------------------------------------------------------------------
def test_catalog_items_are_never_modified():
    items = [copy.deepcopy(HMI_7), copy.deepcopy(BOX_PC), copy.deepcopy(SELECTOR)]
    snapshot = copy.deepcopy(items)
    for product in ({"title": "IHM 7 polegadas touch resistiva 24Vcc"}, {"title": "Box PC Intel Core i5-1235U"}):
        classify(product, items)
        Comparator(product).compare(items[0])
    assert items == snapshot


def test_cached_item_features_follow_the_published_hash():
    item = {**copy.deepcopy(HMI_7), "normalized_hash": "h1"}
    first = item_features(item, "hmi")
    changed = {**item, "normalized_hash": "h2", "attribute_observations": [obs("display.size", "Tamanho da tela", "10\"")]}
    assert item_features(changed, "hmi")["display.size"]["value"] == Decimal("10")
    assert first["display.size"]["value"] == Decimal("7")


def test_values_are_shown_with_readable_labels_and_units():
    result = compare({"title": "Chave seletora 22mm 3 posições fixas com chave 2NA plástica", "brand": "X"}, SELECTOR)
    shown = {r["code"]: (r["ours"], r["theirs"]) for r in result["attributes"]}
    assert shown["function.subtype"] == ("Seletora", "Seletora")
    assert shown["physical.material"] == ("Plástico", "Plástico")
    assert shown["mechanical.diameter"] == ("22 mm", "22 mm") and shown["signaling.return"] == ("Fixa", "Fixa")
    assert eq.display("electrical.supply", (Decimal("230"), Decimal("230"), "AC")) == "230 V CA"
    assert eq.display("display.size", Decimal("15.6")) == '15,6"'
    assert eq.display("function.subtype", "seletora_sem_fio") == "Seletora sem fio"


def test_equivalence_query_terms_are_clean_and_never_use_secondary_attributes():
    from app.services.radar_profile import type_phrase
    assert eq.anchor_phrase("botao de pulso verde iluminado") == "botao de pulso iluminado"          # cor não é função
    assert eq.anchor_phrase("kit braco articulado") == ""                                              # acessório
    assert eq.anchor_phrase("tablet industrial rugged", banned={"rugged"}) == "tablet industrial"      # linha/marca
    assert type_phrase("Tablet Industrial OneRugged 10 polegadas") == "tablet industrial"
    assert type_phrase("Switch PoE Gerenciável 8 portas") == "switch poe gerenciavel"
    assert eq.query_term("function.subtype", "janela") == "janela"
    assert eq.query_term("function.subtype", "seletora_sem_fio") == "seletora sem fio"
    attrs = item_features(HMI_7, "hmi")
    terms = dict(eq.anchor_terms("hmi", attrs))
    assert terms == {"display.touch_tech": "touch resistivo", "display.size": "7 polegadas"}
    assert eq.compose_query("ihm industrial touch resistivo", eq.anchor_terms("hmi", attrs)) == "ihm industrial touch resistivo 7 polegadas"
    assert not {"ports.usb", "ports.hdmi", "display.outputs"} & set(terms)


# Ambiente de uso: destacar, sem descartar ----------------------------------------------------------------------------
BUTTON_IP65 = catalog_item("9", "Botão de Pulso Azul Iluminado 1NA Plástico 22mm IP65 24 V cc", "signaling", [
    obs("physical.diameter", "Diâmetro", "22mm"), obs("protection.ip", "Proteção IP", "IP65"),
    obs("electrical.supply", "Alimentação", "24 V cc")])


def test_lower_ip_keeps_the_candidate_but_requires_validation():
    lower = {"title": "Botão pulsador iluminado 22mm 24V IP40", "brand": "Metaltex"}
    result = compare(lower, BUTTON_IP65)
    assert result["level"] == "possible_equivalence"               # não descartado, mas não afirmado intercambiável
    assert result["attention"] == ["Grau de proteção inferior ao nosso (IP65 × IP40): confirmar o ambiente de instalação"]
    assert "atenção: grau de proteção inferior" in eq.summary(result, "Botão")
    higher = {"title": "Botão pulsador iluminado 22mm 24V IP67", "brand": "UP Electronic"}
    assert compare(higher, BUTTON_IP65)["level"] == "functional_equivalence" and not compare(higher, BUTTON_IP65)["attention"]
    verdict = classify(lower, [BUTTON_IP65])
    assert verdict["related"][0]["attention"] and verdict["status"] != "equivalent"


def test_temperature_range_and_hazardous_area_are_flagged():
    ours = catalog_item("10", "Monitor Industrial 15\" Touch Capacitivo IP65 ATEX Zona 2", "monitor", [
        obs("display.size", "Tela", "15\""), obs("display.touch", "Touch", "Capacitivo"),
        obs("unmapped.temp", "Temperatura de Operação", "-20 ~ 70 °C")])
    found = {"title": "Monitor industrial 15 polegadas touch capacitivo", "brand": "Acme",
             "description": "Temperatura de operação: 0°C a 50°C."}
    notes = compare(found, ours)["attention"]
    assert any("temperatura menor" in n and "-20~70" in n and "0~50" in n for n in notes)
    assert any("área classificada" in n for n in notes)
    assert "environment.temperature" not in eq.features(family="monitor", title="Monitor 10 a 30 Vcc 4 a 20 mA")


def test_environment_never_moves_the_pair_to_a_worse_technical_match():
    # Homologação 04/11: com o rebaixamento por IP, o sensor Metaltex foi pareado com um sensor de poeira PM2.5.
    ours_sensor = catalog_item("11", "Sensor Fotoeletrico Difuso CY-121B-P-Z Distancia 100mm 12 - 24 Vcc M18 IP67", "sensor", [
        obs("unmapped.tipo", "Tipo", "Fotoeletrico"), obs("unmapped.saida", "Sinal de Saída", "PNP"),
        obs("unmapped.alim", "Alimentação", "12 - 24 Vcc"), obs("protection.ip", "Proteção IP", "IP67")])
    dust = catalog_item("12", "Sensor Óptico de Partícula de Poeira Indoor para Monitoramento PM2.5 saída PNP", "sensor", [])
    found = {"title": "Sensor Fotoelétrico Difuso PNP 10cm 12-24V IP66", "brand": "Metaltex"}
    verdict = classify(found, [dust, ours_sensor])
    best = verdict["related"][0]
    assert best["item_id"] == "11" and best["level"] == "possible_equivalence" and best["attention"]
    assert compare(found, dust)["level"] not in ("functional_equivalence", "possible_equivalence")


def test_multiple_ip_ratings_use_the_highest():
    ours = catalog_item("13", "Botão de Pulso Vermelho Iluminado 1NF Inox 22mm IP65/IP69K 24 V cc/ca", "signaling", [
        obs("physical.diameter", "Diâmetro", "22mm"), obs("protection.ip", "Proteção IP", "IP65/IP69K")])
    found = {"title": "Botão pulsador iluminado 22mm IP40", "brand": "Metaltex"}
    assert compare(found, ours)["attention"] == [
        "Grau de proteção inferior ao nosso (IP69K × IP40): confirmar o ambiente de instalação"]
