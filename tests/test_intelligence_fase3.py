"""PRM Intelligence — Fase 3: controle completo do PRM, seleção dinâmica de capacidades,
inteligência proativa orientada a acontecimentos e motor executivo de agenda/conflitos.
"""
import json
import uuid
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles

from app.config import get_settings
from app.db import get_db_session
from app.dependencies import get_current_auth
from app.models.intelligence import IntelligenceEvent, IntelligenceScheduleHold
from app.models.meetings import Activity, ActivityAudit, Meeting, MeetingRun
from app.models.refined_catalog import RefinedCatalogItem, RefinedCatalogRun
from app.models.suppliers import Supplier, SupplierContact
from app.models.weekly_agenda import WeeklyAgenda
from app.routers import meetings as planner_routes
from app.services import notifications as notif_service
from app.services.intelligence import capabilities, microsoft, proactive, scheduling, usage
from app.services.intelligence.providers import TurnResult
from app.services.intelligence.tools import ToolContext, ToolError
from app.services.intelligence.tools_suppliers import validate_cnpj
from app.services.security import hash_secret
from test_intelligence import FakeProvider, H, actions_of, ask, call, tools_turn, world  # noqa: F401
from test_intelligence_fase1b import _connect, _reset_transport, ms_settings, settings_with  # noqa: F401


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(_type, _compiler, **_kw):
    return "JSON"


# ------------------------------------------------------------------------------------------------ seleção dinâmica

def test_dynamic_capability_selection_caps_tools_and_preserves_full_confirm(world):
    w = world
    with w.session() as db:
        ctx = ToolContext(db, SimpleNamespace(user=w.manager), w.state.settings)
        full = capabilities.all_tools(ctx)
        assert len(full) >= 40
        selected_sup = capabilities.select_tools_for_turn(ctx, full, "Altera o CNPJ da SOMEH", [], max_tools=24)
        selected_prod = capabilities.select_tools_for_turn(ctx, full, "Temos sensor indutivo M12 PNP NA da Choice?", [], max_tools=24)
        selected_sched = capabilities.select_tools_for_turn(ctx, full, "Verifica disponibilidade e marca reunião no Teams", [], max_tools=24)
        assert len(selected_sup) <= 24 and "editar_fornecedor" in selected_sup
        assert len(selected_prod) <= 24 and "buscar_produtos_tecnicos" in selected_prod
        assert len(selected_sched) <= 24 and "agendar_reuniao" in selected_sched and "verificar_disponibilidade" in selected_sched
        assert len(capabilities.capability_matrix()) >= 12


# ------------------------------------------------------------------------------------------------ fornecedores completo

def test_full_supplier_control_cnpj_duplicates_edit_diff_and_lifecycle(world):
    w = world
    assert validate_cnpj("11222333000181") == "11.222.333/0001-81"
    with pytest.raises(ToolError):
        validate_cnpj("11.222.333/0001-00")

    # Mesmo com confirm_writes=False, editar_fornecedor/cadastrar_fornecedor continuam exigindo confirmação
    settings_with(w, intelligence_confirm_writes=False)

    # 1) Cadastrar fornecedor válido com confirmação
    _, ev = ask(w, "Cadastra a TechSens",
                tools_turn(call("cadastrar_fornecedor", nome="TechSens Automação", razao_social="TechSens Ltda",
                                cnpj="11222333000181", uf="SP", cidade="São Paulo", site="https://techsens.com.br",
                                email="comercial@techsens.com.br", contato_principal="Carlos")),
                TurnResult("Confirme o cadastro.", [], "end_turn"))
    card = actions_of(ev)[0]
    assert card["status"] == "aguardando_confirmacao" and "11.222.333/0001-81" in card["summary"]
    res = w.client.post(f"/api/v1/intelligence/actions/{card['id']}/confirm", headers=H).json()
    assert res["status"] == "confirmada"
    new_sup_id = res["result"]["id"]

    # 2) Detecção de duplicidade por CNPJ/site/nome
    ask(w, "Verifica duplicidade", tools_turn(call("detectar_duplicatas_fornecedor", nome="TechSens", cnpj="11222333000181")),
        TurnResult("Encontrado.", [], "end_turn"))
    dup = w.state.provider.log["results"][0][0][1]
    assert dup["duplicados_encontrados"] >= 1 and "Mesmo CNPJ" in dup["candidatos"][0]["motivos"]

    # 3) Edição com antes -> depois (CNPJ + razão social + nome fantasia)
    _, ev_edit = ask(w, "Edita o cadastro da TechSens",
                     tools_turn(call("editar_fornecedor", fornecedor_id=new_sup_id, nome_fantasia="TechSens BR",
                                     cnpj="45997418000153", telefone="11 4002-8922")),
                     TurnResult("Confirme a edição.", [], "end_turn"))
    ecard = actions_of(ev_edit)[0]
    assert "11.222.333/0001-81 → 45.997.418/0001-53" in ecard["summary"]
    assert w.client.post(f"/api/v1/intelligence/actions/{ecard['id']}/confirm", headers=H).json()["status"] == "confirmada"

    # 4) Contato, ficha comercial e aprovação por gestor (com confirmação padrão ligada)
    settings_with(w, intelligence_confirm_writes=True)
    _, ev_more = ask(w, "Atualiza contato e ficha comercial",
                     tools_turn(
                         call("gerenciar_contato_fornecedor", fornecedor_id=new_sup_id, nome="Carlos", telefone="11 99999-0000", email="carlos@techsens.com.br"),
                         call("atualizar_ficha_comercial_fornecedor", fornecedor_id=new_sup_id, pais_iso="BR", bus_alvo=["choice"], grau_importancia=2),
                     ), TurnResult("Confirme.", [], "end_turn"))
    for c in actions_of(ev_more):
        assert w.client.post(f"/api/v1/intelligence/actions/{c['id']}/confirm", headers=H).json()["status"] == "confirmada"

    # 5) Vendedor não aprova nem edita fornecedor de outro responsável
    w.state.user = w.seller
    ask(w, "Aprova", tools_turn(call("avaliar_ou_aprovar_fornecedor", fornecedor_id=str(w.someh.id), acao="aprovar_para_base_ativa")),
        TurnResult("Sem acesso.", [], "end_turn"))
    assert w.state.provider.log["results"][0][0][2] is True


# ------------------------------------------------------------------------------------------------ produtos e demais módulos

def test_technical_product_search_and_module_tools(world):
    w = world
    with w.session() as db:
        RefinedCatalogRun.__table__.create(w.engine, checkfirst=True)
        RefinedCatalogItem.__table__.create(w.engine, checkfirst=True)
        WeeklyAgenda.__table__.create(w.engine, checkfirst=True)
        manifest = {
            "run_id": "run-1",
            "created_at": "2026-12-10",
            "source_registry": {
                "choice": {"kind": "own", "name": "Choice"},
                "eco": {"kind": "competitor", "name": "ECO"},
            },
            "counts": {"choice": {"accepted": 1, "received": 1}, "eco": {"accepted": 0, "received": 0}},
            "families": {},
        }
        db.add(RefinedCatalogRun(id="run-1", organization_id=w.org.id, status="published", manifest=manifest))
        item_id = uuid.uuid4()
        payload = {
            "item_id": str(item_id), "source_id": "choice", "record_key": "CH-M12",
            "sku": "CH-IND-M12-PNP", "title_display": "Sensor Indutivo Choice M12 PNP NA",
            "title_search": "sensor indutivo choice m12 pnp na", "brand_claimed": "Choice",
            "classification": {"family_id": "sensores", "family_label": "Sensores Indutivos"},
            "attribute_observations": [
                {"label": "Diâmetro", "raw": "M12", "unit": ""},
                {"label": "Saída", "raw": "PNP NA", "unit": ""},
                {"label": "Tensão", "raw": "10-30", "unit": "VCC"},
            ],
            "commercial": {"prices": [
                {"kind": "venda", "amount": 180.0, "visibility": "public"},
                {"kind": "custo", "amount": 90.0, "visibility": "internal_only"},
            ]},
        }
        db.add(RefinedCatalogItem(run_id="run-1", item_id=item_id, source_id="choice", record_key="CH-M12",
                                  title_search=payload["title_search"], family_id="sensores",
                                  public_catalog=True, payload=payload))
        db.commit()

    # Vendedor busca por especificações técnicas (M12, PNP, NA) e não vê preço interno
    w.state.user = w.seller
    ask(w, "Temos algum sensor indutivo M12 PNP normalmente aberto da Choice?",
        tools_turn(
            call("buscar_produtos_tecnicos", texto="sensor indutivo", especificacoes=["M12", "PNP", "NA"], fonte="choice"),
            call("consultar_detalhe_produto", codigo="CH-IND-M12-PNP"),
        ), TurnResult("Temos sim.", [], "end_turn"))
    res_search, res_detail = [r[1] for r in w.state.provider.log["results"][0]]
    assert res_search["exibidos"] == 1 and res_search["produtos"][0]["codigo"] == "CH-IND-M12-PNP"
    assert "custo" not in (res_search["produtos"][0]["precos"] or "")
    assert "venda" in (res_detail["precos"] or "")

    # Vendedor não acessa Pauta Semanal (gestor apenas)
    ask(w, "Pauta semanal", tools_turn(call("consultar_pauta_semanal")), TurnResult("Negado.", [], "end_turn"))
    assert w.state.provider.log["results"][0][0][2] is True

    # Gestor consulta módulos (radar, scraping, pauta semanal)
    w.state.user = w.manager
    ask(w, "Resumo pauta e radar",
        tools_turn(call("consultar_pauta_semanal"), call("consultar_concorrentes_scraping")),
        TurnResult("Consultado.", [], "end_turn"))
    assert w.state.provider.log["results"][0][0][2] is False


# ------------------------------------------------------------------------------------------------ proatividade

def test_proactive_events_outlook_reply_dedup_snooze_dismiss_and_bell(world, monkeypatch):
    w = world
    ms_settings(w)
    _connect(w, monkeypatch)

    with w.session() as db:
        db.add(SupplierContact(organization_id=w.org.id, supplier_id=w.someh.id, actor_id=w.manager.id,
                               data={"name": "Vendas", "email": "vendas@someh.com.br"}))
        # Reunião próxima daqui 15 min
        m = Meeting(organization_id=w.org.id, creator_id=w.manager.id, title="Alinhamento SOMEH", meeting_date=date.today(),
                    metadata_confirmed={"schedule": {"time": "10:15", "duration_minutes": 30, "participants": ["Gestora"]}}, participants=["Gestora"])
        db.add(m); db.flush()
        run = MeetingRun(organization_id=w.org.id, meeting_id=m.id, stage="schedule", key=f"s-{m.id.hex}", state="succeeded")
        db.add(run); db.flush()
        now_utc = datetime.now(timezone.utc)
        db.add(Activity(organization_id=w.org.id, meeting_id=m.id, analysis_run_id=run.id, proposal_local_id="meeting-event",
                        creator_id=w.manager.id, assignee_user_id=w.manager.id, kind="event", title="Alinhamento SOMEH",
                        description="", approval="published", status="todo",
                        due_at=now_utc + timedelta(minutes=15), end_at=now_utc + timedelta(minutes=45)))
        db.commit()

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(lambda r: httpx2.Response(200, json={"value": [{
        "id": "MSG_" + "x" * 20, "conversationId": "CONV_" + "x" * 20, "subject": "Nova cotação SOMEH",
        "receivedDateTime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "from": {"emailAddress": {"name": "SOMEH", "address": "vendas@someh.com.br"}},
        "bodyPreview": "Seguem condições atualizadas",
    }]}))

    # 1) Ciclo proativo gera resposta de fornecedor, reunião próxima e resumo matinal; rodar 2x não duplica
    first = w.client.get("/api/v1/intelligence/proactive?atualizar=true").json()["items"]
    assert any(i["tipo"] == "resposta_fornecedor_email" and "SOMEH" in i["titulo"] for i in first)
    assert any(i["tipo"] == "reuniao_em_breve" for i in first)
    with w.session() as db:
        assert proactive.run_for_user(db, w.state.settings, w.manager, check_outlook=True)["created"] == 0

    # 2) Central de notificações existente exibe os avisos proativos (prefixo p:) e marca leitura
    with w.session() as db:
        inbox = notif_service.inbox(db, w.manager, limit=30)
        pro_item = next(i for i in inbox["items"] if i["key"].startswith("p:"))
        assert notif_service.mark_read(db, w.manager, pro_item["key"]) == 1
        db.commit()

    # 3) Adiar e dispensar via API exigem CSRF e atualizam status
    ev_id = first[0]["id"]
    assert w.client.post(f"/api/v1/intelligence/proactive/{ev_id}/dismiss").status_code == 403
    assert w.client.post(f"/api/v1/intelligence/proactive/{ev_id}/snooze", headers=H, json={"minutos": 60}).json()["status"] == "adiado"
    assert w.client.post(f"/api/v1/intelligence/proactive/{ev_id}/dismiss", headers=H).json()["status"] == "dispensado"


# ------------------------------------------------------------------------------------------------ agenda executiva e conflitos (14 cenários)

def test_executive_scheduling_all_conflict_and_privacy_scenarios(world, monkeypatch):
    w = world
    ms_settings(w)
    _connect(w, monkeypatch, tid="corp-tenant-1")

    monday = date.today() + timedelta(days=(7 - date.today().weekday()) or 7)
    tuesday = monday + timedelta(days=1)

    # Preferências individuais: Djerke não aceita antes das 09:00, almoço 12:00-13:00, férias na terça, fuso diferente em Garratini
    with w.session() as db:
        scheduling.update_preferences(db, w.seller, min_meeting_start="09:00", buffer_minutes=15, avoid_friday_afternoon=True)
        scheduling.add_unavailable_block(db, w.seller, start_date=tuesday, end_date=tuesday, kind="ferias", label="Férias particulares Djerke")
        scheduling.update_preferences(db, w.seller2, timezone="Europe/Berlin", work_start="08:00", work_end="18:00")
        db.commit()

    # Transport simulado do Graph: 10:00-11:00 ocupado no Outlook para Garratini; external@fora.com indisponível para leitura
    def slot_busy_view():
        # Janela consultada pode variar; marca ocupado se request cobrir 10:00 BRT (= 13:00 UTC)
        return "2222"

    state = {"graph_down": False, "external_created": False}

    def graph_mock(request):
        if state["graph_down"]:
            return httpx2.Response(500, json={"error": {"code": "InternalServerError"}})
        path = request.url.path
        if request.method == "POST" and path.endswith("/me/calendar/getSchedule"):
            body = json.loads(request.content.decode())
            s_utc = body["startTime"]["dateTime"]  # YYYY-MM-DDTHH:MM:SS
            e_utc = body["endTime"]["dateTime"]
            # Quantos slots de 15 min
            n = max(1, int((datetime.fromisoformat(e_utc) - datetime.fromisoformat(s_utc)).total_seconds() // 900))
            out = []
            for email in body["schedules"]:
                if email == "external@fora.com":
                    out.append({"scheduleId": email, "error": {"message": "Restricted"}})
                    continue
                chars = ["0"] * n
                # 10:00-11:00 BRT = 13:00-14:00 UTC ocupado para Garratini
                # Se external_created=True, 14:00-15:00 BRT (17:00-18:00 UTC) também fica ocupado
                base = datetime.fromisoformat(s_utc)
                for idx in range(n):
                    slot_dt = base + timedelta(minutes=15 * idx)
                    if email == w.seller2.email and slot_dt.hour == 13:
                        chars[idx] = "2"
                    if state["external_created"] and slot_dt.hour == 17:
                        chars[idx] = "2"
                out.append({"scheduleId": email, "availabilityView": "".join(chars)})
            return httpx2.Response(200, json={"value": out})
        if request.method == "POST" and path.endswith("/me/events"):
            body = json.loads(request.content.decode())
            return httpx2.Response(201, json={
                "id": "EVT_" + uuid.uuid4().hex[:16], "subject": body["subject"], "start": body["start"], "end": body["end"],
                "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/ok"},
                "webLink": "https://outlook.office.com/owa/?itemid=ok",
            })
        if request.method == "POST" and path.endswith("/cancel"):
            return httpx2.Response(202)
        if request.method == "PATCH" and "/me/events/" in path:
            return httpx2.Response(200, json={"id": "EVT_1234567890", "subject": "Remarcada"})
        return httpx2.Response(404)

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(graph_mock)

    with w.session() as db:
        # (1) Participante ocupado no Outlook (10:00 BRT para Garratini)
        r_busy = scheduling.check_availability(
            db, w.state.settings, w.manager,
            participant_user_ids=[w.seller.id, w.seller2.id],
            start_dt=datetime.combine(monday, time(10, 0)),
            end_dt=datetime.combine(monday, time(11, 0)),
        )
        assert r_busy["disponivel_para_todos"] is False and any(c["tipo"] == "ocupado_outlook" for c in r_busy["conflitos"])

        # (3) Agenda externa indisponível NÃO é tratada como livre
        r_unv = scheduling.check_availability(
            db, w.state.settings, w.manager,
            external_emails=["external@fora.com"],
            start_dt=datetime.combine(monday, time(15, 0)),
            end_dt=datetime.combine(monday, time(16, 0)),
        )
        assert r_unv["todas_agendas_verificadas"] is False and r_unv["agendas_nao_verificadas"][0]["email"] == "external@fora.com"

        # (4) Almoço bloqueado (12:00-13:00)
        r_lunch = scheduling.check_availability(
            db, w.state.settings, w.manager,
            participant_user_ids=[w.seller.id],
            start_dt=datetime.combine(monday, time(12, 15)),
            end_dt=datetime.combine(monday, time(12, 45)),
        )
        assert any(c["tipo"] == "horario_almoco" for c in r_lunch["conflitos"])

        # (5) Férias bloqueadas + privacidade (colleague não vê motivo privado, só "Férias/ausência registrada")
        r_vac = scheduling.check_availability(
            db, w.state.settings, w.manager,
            participant_user_ids=[w.seller.id],
            start_dt=datetime.combine(tuesday, time(14, 0)),
            end_dt=datetime.combine(tuesday, time(15, 0)),
        )
        vac_c = next(c for c in r_vac["conflitos"] if c["tipo"] == "ausencia_ou_ferias")
        assert "Férias particulares" not in vac_c["detalhe"]

        # (7) Fuso horário diferente: 15:00 BRT = 19:00 CET em Berlim (fora do expediente 08:00-18:00 do Garratini!)
        r_tz = scheduling.check_availability(
            db, w.state.settings, w.manager,
            participant_user_ids=[w.seller2.id],
            start_dt=datetime.combine(monday, time(15, 0)),
            end_dt=datetime.combine(monday, time(16, 0)),
        )
        assert any(c["tipo"] == "fora_expediente" and "Europe/Berlin" in c["detalhe"] for c in r_tz["conflitos"])

    # (2 + 8 + 13) Todos disponíveis às 14:00 BRT (18:00? Ops: 14:00 BRT = 18:00 Berlim? Vamos ajustar Berlim para 19:00 fim ou usar 09:00 BRT = 13:00 Berlim!)
    with w.session() as db:
        scheduling.update_preferences(db, w.seller2, work_end="19:00")
        db.commit()

    # Solicitação 1 cria hold às 14:00 BRT; solicitação simultânea no mesmo horário ou mesma sala falha!
    _, ev_ok = ask(w, "Marca reunião com Djerke e Garratini segunda às 14h na Sala A",
                   tools_turn(call("agendar_reuniao", titulo="Reunião Executiva", dia=monday.isoformat(), inicio="14:00",
                                   duracao_minutos=60, participantes_internos=[str(w.seller.id), str(w.seller2.id)], local="Sala A")),
                   TurnResult("Confirme.", [], "end_turn"))
    card_ok = actions_of(ev_ok)[0]
    assert card_ok["status"] == "aguardando_confirmacao"

    # Solicitação simultânea na mesma sala ou com mesmos participantes é barrada pelo hold!
    ask(w, "Marca outra na mesma hora",
        tools_turn(call("agendar_reuniao", titulo="Outra Reunião", dia=monday.isoformat(), inicio="14:00",
                        duracao_minutos=60, local="Sala A")),
        TurnResult("Conflito.", [], "end_turn"))
    assert w.state.provider.log["results"][0][0][2] is True

    # (13) Conflito criado externamente no Outlook durante a janela de confirmação barra ao clicar em Confirmar!
    state["external_created"] = True
    failed_ext = w.client.post(f"/api/v1/intelligence/actions/{card_ok['id']}/confirm", headers=H).json()
    assert failed_ext["status"] == "falhou" and "Conflito" in failed_ext["error"]

    # Libera externo e agenda com sucesso às 09:00 BRT (= 13:00 Berlim)
    state["external_created"] = False
    _, ev_real = ask(w, "Marca segunda às 09:00",
                     tools_turn(call("agendar_reuniao", titulo="Reunião Confirmada", dia=monday.isoformat(), inicio="09:00",
                                     duracao_minutos=45, participantes_internos=[str(w.seller.id), str(w.seller2.id)], local="Sala B")),
                     TurnResult("Confirme.", [], "end_turn"))
    c_real = actions_of(ev_real)[0]
    done = w.client.post(f"/api/v1/intelligence/actions/{c_real['id']}/confirm", headers=H).json()
    assert done["status"] == "confirmada" and done["result"]["outlook_sincronizado"] is True
    assert done["result"]["teams_link"].startswith("https://teams.microsoft.com/")
    mid = done["result"]["meeting_id"]

    # (6) Recorrência detecta conflito se segunda da semana seguinte coincidir com reunião ou se mesma semana bater em 09:00
    ask(w, "Agenda recorrente batendo em 09:00",
        tools_turn(call("agendar_reuniao", titulo="Recorrente", dia=monday.isoformat(), inicio="09:00", duracao_minutos=30,
                        recorrencia="semanal", ocorrencias=2)),
        TurnResult("Conflito.", [], "end_turn"))
    assert w.state.provider.log["results"][0][0][2] is True

    # (9 + 10) Remarcar e cancelar
    _, ev_resched = ask(w, "Remarca para 11:00",
                        tools_turn(call("remarcar_ou_cancelar_reuniao", reuniao_id=mid, acao="remarcar", dia=monday.isoformat(), inicio="11:00", duracao_minutos=45)),
                        TurnResult("Confirme.", [], "end_turn"))
    assert w.client.post(f"/api/v1/intelligence/actions/{actions_of(ev_resched)[0]['id']}/confirm", headers=H).json()["status"] == "confirmada"

    _, ev_canc = ask(w, "Cancela reunião",
                     tools_turn(call("remarcar_ou_cancelar_reuniao", reuniao_id=mid, acao="cancelar", motivo="Adiada")),
                     TurnResult("Confirme.", [], "end_turn"))
    assert w.client.post(f"/api/v1/intelligence/actions/{actions_of(ev_canc)[0]['id']}/confirm", headers=H).json()["status"] == "confirmada"

    # (11) Falha do Microsoft Graph (500): cria no Planner mas NUNCA diz outlook_sincronizado=True
    state["graph_down"] = True
    _, ev_down = ask(w, "Marca com Graph fora do ar",
                     tools_turn(call("agendar_reuniao", titulo="Sem Graph", dia=monday.isoformat(), inicio="14:00", duracao_minutos=30)),
                     TurnResult("Confirme.", [], "end_turn"))
    c_down = actions_of(ev_down)[0]
    down_res = w.client.post(f"/api/v1/intelligence/actions/{c_down['id']}/confirm", headers=H).json()
    assert down_res["status"] == "executada_parcialmente" and down_res["result"]["outlook_sincronizado"] is False

    # (14) Rota normal do Planner barra conflito (409) no horário 14:00 ocupado (a menos que allow_conflict=True)
    app = FastAPI(); app.include_router(planner_routes.router)
    app.dependency_overrides[get_current_auth] = lambda: SimpleNamespace(user=w.manager, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))
    app.dependency_overrides[get_db_session] = lambda: (yield from _sess(w))
    app.dependency_overrides[get_settings] = lambda: w.state.settings
    with TestClient(app) as pclient:
        conflict_resp = pclient.post("/api/v1/planner/items", headers=H, json={
            "type": "meeting", "title": "Conflitante no Planner", "date": monday.isoformat(), "time": "14:00", "duration_minutes": 30
        })
        assert conflict_resp.status_code == 409 and conflict_resp.json()["detail"]["code"] == "schedule_conflict"


def _sess(w):
    with w.session() as db:
        yield db


# ------------------------------------------------------------------------------------------------ consumo por categoria

def test_usage_report_includes_category_breakdown(world):
    w = world
    ask(w, "Consulta notificações", tools_turn(call("consultar_notificacoes")), TurnResult("Tudo certo.", [], "end_turn"))
    rep = w.client.get("/api/v1/intelligence/usage").json()
    assert "por_categoria" in rep and "proativo" in rep["por_categoria"]
