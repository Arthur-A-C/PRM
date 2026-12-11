"""PRM Intelligence — Fase 2: segurança, memória persistente, inteligência gerencial, notificações,
sincronização de calendário/Planner/Teams, transcrições do Teams e n8n.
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

from app.config import Settings, get_settings
from app.db import get_db_session
from app.dependencies import get_current_auth
from app.models.intelligence import IntelligenceCalendarLink, IntelligenceExternalAccount, IntelligenceMemory
from app.models.meetings import Activity, ActivityAlert, Meeting
from app.models.suppliers import Supplier, SupplierContact, SupplierInteraction
from app.routers import meetings as planner_routes
from app.services import supplier_followups
from app.services.intelligence import calendar_sync, microsoft
from app.services.intelligence.providers import TurnResult
from app.services.security import hash_secret
from test_intelligence import FakeProvider, H, actions_of, ask, call, sse, tools_turn, world  # noqa: F401
from test_intelligence_fase1b import _connect, _reset_transport, _token, automation, ms_settings, settings_with  # noqa: F401


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(_type, _compiler, **_kw):
    return "JSON"


# ------------------------------------------------------------------------------------------------ segurança Fase 2

def test_odata_escaping_graph_401_refresh_and_oauth_no_store(world, monkeypatch):
    w = world
    ms_settings(w)
    _, _ = _connect(w, monkeypatch)

    start = w.client.get("/api/v1/intelligence/microsoft/connect", follow_redirects=False)
    assert start.headers.get("cache-control") == "no-store"

    seen_params = []
    calls = {"mail": 0, "refresh": 0}

    def transport(request):
        url = str(request.url)
        if "oauth2/v2.0/token" in url:
            calls["refresh"] += 1
            return httpx2.Response(200, json={"access_token": "AT-NEW", "refresh_token": "R-NEW", "expires_in": 3600})
        if "/me/messages" in url:
            calls["mail"] += 1
            seen_params.append(dict(request.url.params))
            if calls["mail"] == 1:
                return httpx2.Response(401, json={"error": {"code": "InvalidAuthenticationToken", "message": "expired"}})
            return httpx2.Response(200, json={"value": []})
        if "/me/contacts" in url:
            seen_params.append(dict(request.url.params))
            return httpx2.Response(200, json={"value": []})
        return httpx2.Response(404)

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(transport)
    # 1) 401 dispara exatamente 1 refresh forçado e repete a chamada com sucesso; remetente inválido é recusado.
    ask(w, "lista", tools_turn(
        call("outlook_listar_emails", remetente="ok@empresa.com"),
        call("outlook_listar_emails", remetente="evil' or 1 eq 1"),
        call("contatos_listar", busca="O'Brien\x00"),
    ), TurnResult("Ok.", [], "end_turn"))
    assert calls["refresh"] == 1 and calls["mail"] == 2
    assert any("O''Brien" in p.get("$filter", "") for p in seen_params)
    assert w.state.provider.log["results"][0][1][2] is True  # remetente com injeção recusado

    # 2) Se 401 persistir após refresh falhar, grava last_error seguro e retorna ToolError sem quebrar o chat.
    def revoked(request):
        if "oauth2/v2.0/token" in str(request.url):
            return httpx2.Response(400, json={"error": "invalid_grant"})
        return httpx2.Response(401, json={"error": {"code": "InvalidAuthenticationToken"}})

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(revoked)
    ask(w, "lista de novo", tools_turn(call("outlook_listar_emails")), TurnResult("Reconecte.", [], "end_turn"))
    assert w.state.provider.log["results"][0][0][2] is True
    with w.session() as db:
        acc = db.scalar(select(IntelligenceExternalAccount).where(IntelligenceExternalAccount.user_id == w.manager.id))
        assert acc.last_error


def test_automation_ignores_public_webmail_domains_for_supplier_match(world, automation, monkeypatch):
    w = world
    ms_settings(w, intelligence_automation_enabled=True)
    _connect(w, monkeypatch)
    with w.session() as db:
        s = db.get(Supplier, w.someh.id)
        s.data = {"website": "https://gmail.com"}
        db.add(SupplierContact(organization_id=w.org.id, supplier_id=w.someh.id, actor_id=w.manager.id,
                               data={"name": "Contato", "email": "vendas@someh.com.br"}))
        db.commit()
    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(lambda r: httpx2.Response(200, json={"value": [
        {"id": "A" * 20, "conversationId": "C" * 20, "subject": "Pessoal", "receivedDateTime": "2026-12-12T10:00:00Z",
         "from": {"emailAddress": {"address": "alguem@gmail.com"}}}]}))
    res = automation.get("/api/v1/intelligence-automation/emails", headers=_token(w, w.manager, "emails")).json()
    assert res["respostas_de_fornecedores"] == []


# ------------------------------------------------------------------------------------------------ memória individual

def test_persistent_memory_isolation_selective_retrieval_and_crud(world):
    w = world
    # Djerke (vendedor) salva memórias em uma conversa e outra é irrelevante.
    w.state.user = w.seller
    ask(w, "Lembra que acompanho principalmente a SOMEH e prefiro resumos curtos.",
        tools_turn(
            call("salvar_memoria", categoria="fornecedor", assunto="Fornecedor prioritário SOMEH",
                 conteudo="Djerke acompanha principalmente a SOMEH Máquinas."),
            call("salvar_memoria", categoria="projeto", assunto="Projeto ERP 2027",
                 conteudo="Migração fiscal prevista para março."),
        ), TurnResult("Anotado.", [], "end_turn"))

    # Atualiza memória existente em vez de duplicar
    ask(w, "Atualiza sobre a SOMEH.",
        tools_turn(call("salvar_memoria", categoria="fornecedor", assunto="Fornecedor prioritário SOMEH",
                        conteudo="Djerke acompanha a SOMEH Máquinas com foco em CNC.")),
        TurnResult("Atualizado.", [], "end_turn"))

    assert w.client.get("/api/v1/intelligence/config").json()["memories_count"] == 2
    listed = w.client.get("/api/v1/intelligence/memories").json()["items"]
    assert len(listed) == 2

    # Pergunta sobre fornecedores prioritários em OUTRA conversa recupera só a memória relevante da SOMEH, sem despejar Projeto ERP.
    ask(w, "Quais são meus fornecedores prioritários?", TurnResult("Você acompanha a SOMEH.", [], "end_turn"))
    ctx_text = json.dumps(w.state.provider.log["opened"][0]["history"][-1]["content"], ensure_ascii=False)
    assert "SOMEH Máquinas com foco em CNC" in ctx_text
    assert "dados reais consultados agora no PRM sempre têm prioridade" in ctx_text
    assert "Migração fiscal" not in ctx_text

    # Pergunta totalmente fora do tema não envia memórias irrelevantes.
    ask(w, "Qual é a cotação do dólar hoje?", TurnResult("Não tenho acesso.", [], "end_turn"))
    unrelated_ctx = json.dumps(w.state.provider.log["opened"][0]["history"][-1]["content"], ensure_ascii=False)
    assert "Migração fiscal" not in unrelated_ctx and "SOMEH Máquinas com foco em CNC" not in unrelated_ctx

    # Isolamento estrito: NEM a gestora consegue listar, consultar ou apagar memórias do Djerke!
    mem_id = listed[0]["id"]
    w.state.user = w.manager
    assert w.client.get("/api/v1/intelligence/memories").json()["items"] == []
    assert w.client.delete(f"/api/v1/intelligence/memories/{mem_id}", headers=H).status_code == 404

    # Djerke apaga pela interface (API) e por ferramenta
    w.state.user = w.seller
    assert w.client.delete(f"/api/v1/intelligence/memories/{mem_id}").status_code == 403  # CSRF
    assert w.client.delete(f"/api/v1/intelligence/memories/{mem_id}", headers=H).status_code == 200
    remaining = w.client.get("/api/v1/intelligence/memories").json()["items"]
    assert len(remaining) == 1
    ask(w, "Esquece o restante", tools_turn(call("esquecer_memoria", assunto=remaining[0]["assunto"])), TurnResult("Apagado.", [], "end_turn"))
    assert w.client.get("/api/v1/intelligence/memories").json()["items"] == []


# ------------------------------------------------------------------------------------------------ inteligência gerencial

def test_managerial_tools_summary_comparison_and_stalled_negotiations(world):
    w = world
    now = datetime.now(timezone.utc)
    with w.session() as db:
        # SOMEH em negociação há 10 dias sem interação (stalled) + interação do mês anterior
        s = db.get(Supplier, w.someh.id)
        s.data = {"last_interaction": (date.today() - timedelta(days=10)).isoformat()}
        db.add(SupplierInteraction(organization_id=w.org.id, supplier_id=w.someh.id, actor_id=w.seller.id,
                                   event="interaction_created", data={"type": "Ligação"},
                                   created_at=now - timedelta(days=2)))
        db.add(SupplierInteraction(organization_id=w.org.id, supplier_id=w.someh.id, actor_id=w.seller.id,
                                   event="interaction_created", data={"type": "E-mail"},
                                   created_at=now - timedelta(days=35)))
        db.commit()

    # Gestora consulta resumo da equipe, comparação de períodos e negociações paradas
    w.state.user = w.manager
    today = date.today()
    ask(w, "Resumo da equipe e comparação",
        tools_turn(
            call("resumo_equipe", de=(today - timedelta(days=7)).isoformat(), ate=today.isoformat()),
            call("comparar_periodos_comerciais",
                 periodo_atual_de=(today - timedelta(days=10)).isoformat(), periodo_atual_ate=today.isoformat(),
                 periodo_anterior_de=(today - timedelta(days=45)).isoformat(), periodo_anterior_ate=(today - timedelta(days=20)).isoformat()),
            call("negociacoes_paradas", dias_sem_interacao=7),
            call("consultar_atividades_funcionario", funcionario_id=str(w.seller.id),
                 de=(today - timedelta(days=7)).isoformat(), ate=today.isoformat()),
        ),
        TurnResult("Pronto.", [], "end_turn"))
    res_team, res_cmp, res_stalled, res_emp = [r[1] for r in w.state.provider.log["results"][0]]
    djerke_row = next(f for f in res_team["funcionarios"] if f["nome"] == "Djerke")
    assert djerke_row["interacoes_fornecedores"] == 1 and djerke_row["qtd_fornecedores_distintos"] == 1
    assert res_cmp["periodo_atual"]["interacoes_total"] == 1 and res_cmp["periodo_anterior"]["interacoes_total"] == 1
    assert [n["nome"] for n in res_stalled["negociacoes"]] == ["SOMEH Máquinas"]
    assert res_emp["fornecedores_contatados"][0]["fornecedor"] == "SOMEH Máquinas"

    # Vendedor não pode rodar resumo_equipe nem comparar outro funcionário
    w.state.user = w.seller
    ask(w, "Resumo equipe",
        tools_turn(call("resumo_equipe"), call("comparar_periodos_comerciais", funcionario_id=str(w.seller2.id))),
        TurnResult("Negado.", [], "end_turn"))
    assert w.state.provider.log["results"][0][0][2] is True
    assert w.state.provider.log["results"][0][1][2] is True


# ------------------------------------------------------------------------------------------------ notificações inteligentes

def test_stalled_negotiation_followup_and_consultar_notificacoes(world):
    w = world
    old = datetime.now(timezone.utc) - timedelta(days=10)
    with w.session() as db:
        s = db.get(Supplier, w.someh.id)
        s.created_at = old
        db.add(SupplierInteraction(organization_id=w.org.id, supplier_id=w.someh.id, actor_id=w.seller.id,
                                   event="interaction_created", data={}, created_at=old))
        db.commit()
        stats = supplier_followups.evaluate(db, settings=w.state.settings)
        db.commit()
        assert stats["created"] >= 1
        stalled_act = db.scalar(select(Activity).where(Activity.details["source_type"].as_string() == supplier_followups.Source.STALLED_NEGOTIATION))
        assert stalled_act is not None and stalled_act.assignee_user_id == w.seller.id
        alert = db.scalar(select(ActivityAlert).where(ActivityAlert.activity_id == stalled_act.id))
        assert alert is not None and alert.recipient_id == w.seller.id

    w.state.user = w.seller
    ask(w, "O que tem de urgente para mim?", tools_turn(call("consultar_notificacoes")), TurnResult("Veja.", [], "end_turn"))
    notif = w.state.provider.log["results"][0][0][1]
    assert notif["nao_lidas_na_central"] >= 1
    assert any("Negociação parada" in i["title"] for i in notif["central_de_notificacoes"])


# ------------------------------------------------------------------------------------------------ calendário, Planner e Teams

def test_meeting_sync_create_reschedule_cancel_pull_and_planner_hook(world, monkeypatch):
    w = world
    ms_settings(w)
    _connect(w, monkeypatch, tid="tenant-corp-123")  # conta corporativa -> gera link do Teams

    graph_calls = []
    remote_state = {"subject": "Reunião SOMEH", "start": "2026-12-21T10:00:00", "end": "2026-12-21T11:00:00", "cancelled": False}

    def graph_transport(request):
        method, path = request.method, request.url.path
        graph_calls.append((method, path))
        if method == "POST" and path.endswith("/me/events"):
            body = json.loads(request.content.decode())
            assert body.get("isOnlineMeeting") is True
            return httpx2.Response(201, json={
                "id": "EVT_" + "x" * 20, "subject": body["subject"], "start": body["start"], "end": body["end"],
                "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/abc"},
                "webLink": "https://outlook.office.com/owa/?itemid=1", "attendees": body.get("attendees", []),
            })
        if method == "POST" and path.endswith("/me/calendar/getSchedule"):
            body = json.loads(request.content.decode())
            assert w.seller.email in body["schedules"] and w.seller2.email in body["schedules"]
            return httpx2.Response(200, json={"value": [
                {"scheduleId": e, "availabilityView": "000000000000"} for e in body["schedules"]
            ]})
        if method == "PATCH" and "/me/events/" in path:
            body = json.loads(request.content.decode())
            remote_state["subject"] = body.get("subject", remote_state["subject"])
            if "start" in body:
                remote_state["start"] = body["start"]["dateTime"]
                remote_state["end"] = body["end"]["dateTime"]
            return httpx2.Response(200, json={
                "id": "EVT_" + "x" * 20, "subject": remote_state["subject"],
                "start": {"dateTime": remote_state["start"], "timeZone": "E. South America Standard Time"},
                "end": {"dateTime": remote_state["end"], "timeZone": "E. South America Standard Time"},
            })
        if method == "GET" and "/me/events/" in path:
            return httpx2.Response(200, json={
                "id": "EVT_" + "x" * 20, "subject": remote_state["subject"],
                "start": {"dateTime": remote_state["start"], "timeZone": "E. South America Standard Time"},
                "end": {"dateTime": remote_state["end"], "timeZone": "E. South America Standard Time"},
                "isCancelled": remote_state["cancelled"],
            })
        if method == "POST" and path.endswith("/cancel"):
            remote_state["cancelled"] = True
            return httpx2.Response(202)
        return httpx2.Response(404)

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(graph_transport)

    # 1) Disponibilidade por ids de funcionários + agendar reunião com confirmação obrigatória
    _, events = ask(w, "Veja disponibilidade e agende reunião com Djerke e Garratini sobre SOMEH",
                    tools_turn(
                        call("calendario_disponibilidade", funcionarios_ids=[str(w.seller.id), str(w.seller2.id)], dia="2026-12-21"),
                        call("agendar_reuniao", titulo="Reunião SOMEH", dia="2026-12-21", inicio="10:00", duracao_minutos=60,
                             participantes_internos=[str(w.seller.id), str(w.seller2.id)], fornecedor_id=str(w.someh.id),
                             pauta="Valores das máquinas"),
                    ), TurnResult("Confirme no cartão.", [], "end_turn"))
    card = actions_of(events)[0]
    assert card["tool"] == "agendar_reuniao"
    confirmed = w.client.post(f"/api/v1/intelligence/actions/{card['id']}/confirm", headers=H).json()
    assert confirmed["status"] == "confirmada"
    assert confirmed["result"]["outlook_sincronizado"] is True
    assert confirmed["result"]["teams_link"].startswith("https://teams.microsoft.com/")
    meeting_id = confirmed["result"]["meeting_id"]

    # Duplicidade barrada
    ask(w, "Agenda igual",
        tools_turn(call("agendar_reuniao", titulo="Reunião SOMEH", dia="2026-12-21", inicio="10:00", duracao_minutos=60)),
        TurnResult("Já existe.", [], "end_turn"))
    assert w.state.provider.log["results"][0][0][2] is True

    # 2) Sincronização bidirecional (Outlook mudou horário -> Planner atualiza)
    remote_state["start"] = "2026-12-21T14:30:00"
    remote_state["end"] = "2026-12-21T15:30:00"
    ask(w, "Sincroniza calendário", tools_turn(call("sincronizar_calendario")), TurnResult("Sincronizado.", [], "end_turn"))
    sync_res = w.state.provider.log["results"][0][0][1]
    assert len(sync_res["atualizadas"]) == 1 and sync_res["atualizadas"][0]["inicio"] == "14:30"

    # 3) Remarcar e cancelar pela ferramenta confirmada
    _, ev_cancel = ask(w, "Cancela a reunião",
                       tools_turn(call("remarcar_ou_cancelar_reuniao", reuniao_id=meeting_id, acao="cancelar", motivo="Adiada")),
                       TurnResult("Confirme.", [], "end_turn"))
    c_card = actions_of(ev_cancel)[0]
    assert w.client.post(f"/api/v1/intelligence/actions/{c_card['id']}/confirm", headers=H).json()["status"] == "confirmada"
    with w.session() as db:
        link = db.scalar(select(IntelligenceCalendarLink).where(IntelligenceCalendarLink.meeting_id == uuid.UUID(meeting_id)))
        assert link.sync_status == "cancelled"

    # 4) Rota existente do Planner não falha mesmo se o Microsoft Graph der erro 500
    app = FastAPI(); app.include_router(planner_routes.router)
    app.dependency_overrides[get_current_auth] = lambda: SimpleNamespace(user=w.manager, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))
    app.dependency_overrides[get_db_session] = lambda: (yield from _sess(w))
    app.dependency_overrides[get_settings] = lambda: w.state.settings
    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(lambda r: httpx2.Response(500, json={"error": {"code": "Down"}}))
    with TestClient(app) as pclient:
        res = pclient.post("/api/v1/planner/items", headers=H, json={
            "type": "meeting", "title": "Reunião direto no Planner", "date": "2026-12-22", "time": "09:00", "duration_minutes": 45
        })
        assert res.status_code == 200, res.text


def _sess(w):
    with w.session() as db:
        yield db


# ------------------------------------------------------------------------------------------------ transcrições do Teams

def test_teams_vtt_upload_and_transcript_analysis_honest_readiness(world):
    w = world
    vtt = (
        "WEBVTT\n\n"
        "00:00:02.000 --> 00:00:08.500\n"
        "<v Djerke>A SOMEH enviou nova tabela de preços com desconto de 5%.</v>\n\n"
        "00:00:09.000 --> 00:00:15.000\n"
        "<v Gestora>Vamos criar uma tarefa para validar até sexta-feira.</v>\n"
    ).encode("utf-8")
    conv = w.client.post("/api/v1/intelligence/conversations", headers=H).json()["id"]
    up = w.client.post(f"/api/v1/intelligence/conversations/{conv}/files", headers=H, files={"file": ("reuniao.vtt", vtt)})
    assert up.status_code == 201, up.text
    file_id = up.json()["id"]

    w.state.provider = FakeProvider([
        tools_turn(call("analisar_transcricao_reuniao", arquivo_id=file_id, fornecedor_id=str(w.someh.id))),
        TurnResult("Ata pronta.", [], "end_turn"),
    ])
    w.client.post(f"/api/v1/intelligence/conversations/{conv}/messages", headers=H, json={"text": "Gera a ata desse vtt"})
    res = w.state.provider.log["results"][0][0][1]
    assert res["analisada"] is True and res["total_trechos"] == 2
    assert any(p.get("usuario_prm") == "Djerke" for p in res["participantes_detectados"])
    assert res["status_integracao_teams"]["integracao_automatica_disponivel"] is False
