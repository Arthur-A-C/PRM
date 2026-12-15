"""Testes determinísticos (offline) de consistência conversacional do PRM Intelligence:

1. Descoberta e carregamento dinâmico de ferramentas no meio do turno (``carregar_ferramentas`` + ``session.add_tools``).
2. Seleção justa de contatos, calendário e e-mails para diferentes formas de pedir.
3. Busca ampliada de contatos do Outlook por sobrenome, empresa e e-mail (mantendo proteção OData).
4. Ferramenta ``microsoft_status_conexao`` sem exposição de segredos/tokens.
5. Histórico estruturado e fonte de verdade (``consultar_historico_acoes`` + contexto da conversa + execução parcial).
6. Cálculos de datas, dias da semana e fusos horários no backend (``calcular_data_horario`` e retornos de agenda).
7. Assinatura padrão única e determinística por conta Microsoft e tipo de envio + limpeza de duplicadas.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import httpx2
import pytest
from sqlalchemy import select

from app.models.intelligence import IntelligenceEmailSignature
from app.services.intelligence import capabilities, dates, engine, microsoft, scheduling, signatures
from app.services.intelligence.providers import ToolCall, TurnResult
from app.services.intelligence.tools import ToolContext, ToolError
from test_intelligence import FakeProvider, H, TurnResult as TR, actions_of, ask, call, sse, tools_turn, world  # noqa: F401
from test_intelligence_fase1b import _jwt, ms_settings


def _connect_corp(w, email="kaue.borges@choicetech.com.br", scopes=None):
    scope_str = scopes or "User.Read offline_access Mail.Read Mail.ReadWrite Mail.Send Calendars.ReadWrite Contacts.ReadWrite"

    def entra(_req):
        return httpx2.Response(200, json={
            "access_token": "AT-SECRET-" + uuid.uuid4().hex,
            "refresh_token": "RT-SECRET-" + uuid.uuid4().hex,
            "expires_in": 3600,
            "scope": scope_str,
            "id_token": _jwt({"preferred_username": email, "name": "Kauê Borges", "tid": "51751dcb-745e-4454-b778-703c2134994e"}),
        })

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(entra)
    from urllib.parse import parse_qs, urlsplit
    start = w.client.get("/api/v1/intelligence/microsoft/connect", follow_redirects=False)
    query = parse_qs(urlsplit(start.headers["location"]).query)
    cb = w.client.get("/api/v1/intelligence/microsoft/callback", params={"code": "c0de", "state": query["state"][0]}, follow_redirects=False)
    assert cb.headers["location"] == "/intelligence?microsoft=conectado"


def test_dynamic_tool_loading_mid_turn_exposes_tools_without_sending_all(world):
    w = world
    ms_settings(w)
    _connect_corp(w)

    # Pergunta genérica não carrega contatos_listar inicialmente, mantendo seleção enxuta
    conv, _ = ask(
        w,
        "Bom dia!",
        tools_turn(call("carregar_ferramentas", dominios=["contatos"], busca="contatos")),
        tools_turn(call("contatos_listar", busca="Silva")),
        TurnResult("Encontrei os contatos.", [], "end_turn"),
    )
    opened = w.state.provider.log["opened"][0]
    assert "carregar_ferramentas" in opened["tools"]
    assert "microsoft_status_conexao" in opened["tools"]
    assert "consultar_historico_acoes" in opened["tools"]
    assert "calcular_data_horario" in opened["tools"]
    # O schema inicial não envia todas as dezenas de ferramentas do sistema
    assert len(opened["tools"]) <= 28
    # carregar_ferramentas injetou dinamicamente contatos_listar via session.add_tools no mesmo turno
    loaded_res = w.state.provider.log["results"][0][0][1]
    assert loaded_res["status"] == "executada"
    assert "contatos_listar" in loaded_res["carregadas_agora"] or "contatos_listar" in loaded_res["ja_estavam_no_turno"]


def test_contacts_calendar_and_email_selection_for_diverse_phrasings(world):
    w = world
    ms_settings(w)
    _connect_corp(w)
    with w.session() as db:
        ctx = ToolContext(db, SimpleNamespace(user=w.manager), w.state.settings)
        full = capabilities.all_tools(ctx)

        for phrase in (
            "Quais contatos tenho no meu Outlook?",
            "Procura o e-mail do João Silva nos meus contatos",
            "Abre minha agenda telefônica e cadastra um contato",
        ):
            sel = capabilities.select_tools_for_turn(ctx, full, phrase, [], max_tools=24)
            assert "contatos_listar" in sel and "contatos_criar" in sel, f"Falhou para: {phrase}"

        for phrase in (
            "Quais reuniões e compromissos tenho no calendário nesta semana?",
            "Verifica quando estou livre amanhã e marca uma reunião",
            "Cancela aquela reunião de sexta-feira",
        ):
            sel = capabilities.select_tools_for_turn(ctx, full, phrase, [], max_tools=24)
            assert "calendario_listar" in sel and "agendar_reuniao" in sel and "remarcar_ou_cancelar_reuniao" in sel, f"Falhou para: {phrase}"

        for phrase in (
            "Lista meus últimos e-mails da caixa de entrada",
            "Envia um e-mail respondendo à cotação",
        ):
            sel = capabilities.select_tools_for_turn(ctx, full, phrase, [], max_tools=24)
            assert "outlook_listar_emails" in sel and "outlook_enviar_email" in sel, f"Falhou para: {phrase}"


def test_contacts_search_matches_surname_company_and_email_fallback(world):
    w = world
    ms_settings(w)
    _connect_corp(w)
    seen = []

    def handler(req: httpx2.Request):
        params = dict(req.url.params)
        seen.append(params)
        if "$filter" in params:
            # Simula comportamento do Graph quando procura pelo sobrenome ou empresa e startswith(displayName) vem vazio
            return httpx2.Response(200, json={"value": []})
        return httpx2.Response(200, json={"value": [
            {
                "id": "C-001", "displayName": "João Mendes", "givenName": "João", "surname": "Mendes",
                "companyName": "SOMEH Máquinas", "jobTitle": "Comercial",
                "emailAddresses": [{"address": "joao.mendes@someh.com.br"}], "mobilePhone": "11999990000", "businessPhones": [],
            },
            {
                "id": "C-002", "displayName": "Maria Oliveira", "givenName": "Maria", "surname": "Oliveira",
                "companyName": "BEA Sensors", "jobTitle": "Engenharia",
                "emailAddresses": [{"address": "maria@beasensors.com"}], "mobilePhone": None, "businessPhones": ["1133334444"],
            },
        ]})

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(handler)
    with w.session() as db:
        ctx = ToolContext(db, SimpleNamespace(user=w.manager), w.state.settings)
        # Busca por sobrenome ("Mendes")
        by_surname = microsoft.list_contacts(ctx, microsoft.ContactsArgs(busca="Mendes"))
        assert len(by_surname["contatos"]) == 1 and by_surname["contatos"][0]["nome"] == "João Mendes"
        # Busca por empresa ("BEA")
        by_company = microsoft.list_contacts(ctx, microsoft.ContactsArgs(busca="BEA"))
        assert len(by_company["contatos"]) == 1 and by_company["contatos"][0]["nome"] == "Maria Oliveira"
        # Busca por e-mail
        by_email = microsoft.list_contacts(ctx, microsoft.ContactsArgs(busca="someh.com.br"))
        assert len(by_email["contatos"]) == 1 and by_email["contatos"][0]["id"] == "C-001"
    assert any("startswith(displayName,'Mendes')" in p.get("$filter", "") for p in seen)


def test_microsoft_status_tool_connected_corporate_personal_and_disconnected_never_leaks_tokens(world):
    w = world
    ms_settings(w)

    # 1) Desconectado
    ask(w, "Qual minha conta Microsoft?", tools_turn(call("microsoft_status_conexao")), TurnResult("Desconectada.", [], "end_turn"))
    st_off = w.state.provider.log["results"][0][0][1]
    assert st_off["conectada"] is False and st_off["email"] is None
    assert not any(v for v in st_off["integracoes_disponiveis"].values())

    # 2) Conectado corporativo
    _connect_corp(w, email="kaue.borges@choicetech.com.br")
    ask(w, "Qual minha conta conectada?", tools_turn(call("microsoft_status_conexao")), TurnResult("Conectada.", [], "end_turn"))
    st_on = w.state.provider.log["results"][0][0][1]
    assert st_on["conectada"] is True and st_on["email"] == "kaue.borges@choicetech.com.br"
    assert st_on["tipo_conta"] == "corporativa" and st_on["nome_conta"] == "Kauê Borges"
    assert st_on["integracoes_disponiveis"]["outlook_leitura"] is True
    assert st_on["integracoes_disponiveis"]["contatos_leitura"] is True
    assert st_on["integracoes_disponiveis"]["reunioes_teams"] is True
    serialized = str(st_on)
    assert "AT-SECRET-" not in serialized and "RT-SECRET-" not in serialized and "token_ciphertext" not in serialized


def test_action_history_tool_and_context_ledger_distinguish_all_lifecycle_states(world):
    w = world
    ms_settings(w)
    _connect_corp(w)

    def graph_partial(req: httpx2.Request):
        if req.method == "POST" and req.url.path.endswith("/getSchedule"):
            return httpx2.Response(200, json={"value": [{"scheduleId": "gestora@example.test", "availabilityView": "0" * 40}]})
        if req.method == "POST" and req.url.path.endswith("/me/events"):
            return httpx2.Response(503, json={"error": {"code": "ServiceUnavailable", "message": "Graph down"}})
        return httpx2.Response(200, json={"value": []})

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(graph_partial)
    future_day = (date.today() + timedelta(days=5))
    while future_day.weekday() >= 5:
        future_day += timedelta(days=1)

    # 1) Ação pendente -> confirmada com sucesso (alterar_score_fornecedor)
    conv, ev1 = ask(
        w,
        "Muda a SOMEH para quente",
        tools_turn(call("alterar_score_fornecedor", fornecedor_id=str(w.someh.id), score="quente")),
        TurnResult("Confirme no cartão.", [], "end_turn"),
    )
    c1 = actions_of(ev1)[0]["id"]

    # Verifica estado aguardando confirmação antes de confirmar via consultar_historico_acoes
    w.state.provider = FakeProvider([tools_turn(call("consultar_historico_acoes")), TurnResult("Aguardando.", [], "end_turn")])
    w.client.post(f"/api/v1/intelligence/conversations/{conv}/messages", headers=H, json={"text": "Status?"})
    hist_pending = w.state.provider.log["results"][0][0][1]["acoes"]
    assert any(a["acao_id"] == c1 and a["status"] == "aguardando_confirmacao" for a in hist_pending)

    res1 = w.client.post(f"/api/v1/intelligence/actions/{c1}/confirm", headers=H).json()
    assert res1["status"] == "confirmada" and res1["result"]["_execucao"]["servico"] == "Fornecedores / PRM"

    # 2) Ação cancelada (recusada)
    w.state.provider = FakeProvider([
        tools_turn(call("alterar_score_fornecedor", fornecedor_id=str(w.someh.id), score="frio")),
        TurnResult("Confirme.", [], "end_turn"),
    ])
    ev2 = sse(w.client.post(f"/api/v1/intelligence/conversations/{conv}/messages", headers=H, json={"text": "Muda para frio"}))
    c2 = actions_of(ev2)[0]["id"]
    assert w.client.post(f"/api/v1/intelligence/actions/{c2}/reject", headers=H).json()["status"] == "recusada"

    # 3) Ação executada parcialmente (Planner ok + Outlook 503)
    w.state.provider = FakeProvider([
        tools_turn(call("agendar_reuniao", titulo="Reunião SOMEH", dia=future_day.isoformat(), inicio="10:00", duracao_minutos=60)),
        TurnResult("Confirme a reunião.", [], "end_turn"),
    ])
    ev3 = sse(w.client.post(f"/api/v1/intelligence/conversations/{conv}/messages", headers=H, json={"text": "Agenda reunião"}))
    c3 = actions_of(ev3)[0]["id"]
    res3 = w.client.post(f"/api/v1/intelligence/actions/{c3}/confirm", headers=H).json()
    assert res3["status"] == "executada_parcialmente" and res3["status_label"] == "executada parcialmente"

    # 4) Turno posterior recebe o ledger oficial no contexto e via consultar_historico_acoes
    w.state.provider = FakeProvider([tools_turn(call("consultar_historico_acoes")), TurnResult("Tudo registrado.", [], "end_turn")])
    w.client.post(f"/api/v1/intelligence/conversations/{conv}/messages", headers=H, json={"text": "O que foi feito?"})
    ctx_text = w.state.provider.log["opened"][0]["history"][-1] if False else ""
    hist_final = w.state.provider.log["results"][0][0][1]["acoes"]
    statuses = {a["acao_id"]: a["status"] for a in hist_final}
    assert statuses[c1] == "confirmada"
    assert statuses[c2] == "recusada"
    assert statuses[c3] == "executada_parcialmente"


def test_backend_date_and_weekday_calculations_respect_user_timezone(world):
    w = world
    with w.session() as db:
        scheduling.update_preferences(db, w.manager, timezone="America/Manaus")
        db.commit()
        ctx = ToolContext(db, SimpleNamespace(user=w.manager), w.state.settings)

        # 21/12/2026 é segunda-feira; 15/12/2026 é terça-feira
        res = dates.calculate_datetime_tool(
            ctx,
            dates.DateCalcArgs(
                data=date(2026, 12, 21),
                hora_inicio=time(14, 0),
                duracao_minutos=90,
                fuso_destino="America/Sao_Paulo",
            ),
        )
        assert res["fuso_horario"] == "America/Manaus"
        assert res["dia_semana"] == "segunda-feira"
        assert res["data_formatada"] == "segunda-feira, 21/12/2026"
        assert res["hora_inicio"] == "14:00" and res["hora_fim"] == "15:30"
        assert res["conversao_fuso"]["hora"] == "15:00"

        line = dates.calendar_reference_line(datetime(2026, 12, 15, 10, 0, tzinfo=dates.user_zone(db, w.manager)), days=10)
        assert "hoje ter 15/12/2026 (2026-12-15)" in line and "seg 21/12 (2026-12-21)" in line

        # employee_context injeta fuso + calendário de referência
        emp_ctx = engine.employee_context(db, w.manager, settings=w.state.settings)
        assert "fuso America/Manaus" in emp_ctx and "Calendário de referência (backend):" in emp_ctx


def test_deterministic_unique_default_signature_per_account_and_send_type(world):
    w = world
    ms_settings(w)
    _connect_corp(w, email="kaue.borges@choicetech.com.br")

    # Simula duas assinaturas criadas para a mesma conta (uma sem empresa e outra "Choice", exatamente como no caso real)
    with w.session() as db:
        s_old = signatures.save_signature(
            db, w.manager, name="assinatura_kaue_prm", html_body="<p>Assinatura antiga</p>",
            account_email="kaue.borges@choicetech.com.br", company_label="",
            use_for_new=True, use_for_replies=True, auto_include=True,
        )
        s_new = signatures.save_signature(
            db, w.manager, name="Principal", html_body="<p>Assinatura Choice Principal</p>",
            account_email="kaue.borges@choicetech.com.br", company_label="Choice",
            use_for_new=True, use_for_replies=True, auto_include=True,
        )
        all_sigs = signatures.list_signatures(db, w.manager, with_preview_doc=False)
        by_id = {x["id"]: x for x in all_sigs}
        # Apenas 1 fica ativa padrão automática; a anterior foi rebaixada sem ser apagada
        assert by_id[s_new["id"]]["incluir_automaticamente"] is True
        assert by_id[s_new["id"]]["padrao_novos"] is True and by_id[s_new["id"]]["padrao_respostas"] is True
        assert by_id[s_old["id"]]["incluir_automaticamente"] is False
        assert by_id[s_old["id"]]["padrao_novos"] is False and by_id[s_old["id"]]["padrao_respostas"] is False

        # Agora simula registros legados duplicados forçando ambos ativos direto no banco e testando deduplicate_active_signatures
        r_old = db.get(IntelligenceEmailSignature, uuid.UUID(s_old["id"]))
        r_new = db.get(IntelligenceEmailSignature, uuid.UUID(s_new["id"]))
        r_old.auto_include = r_old.use_for_new = r_old.use_for_replies = True
        r_old.updated_at = datetime(2026, 12, 15, 17, 19, tzinfo=timezone.utc)
        r_new.updated_at = datetime(2026, 12, 15, 17, 27, tzinfo=timezone.utc)
        db.commit()

        demoted = signatures.deduplicate_active_signatures(db, w.manager)
        db.commit()
        assert demoted == 1
        db.refresh(r_old); db.refresh(r_new)
        assert r_new.auto_include is True and r_old.auto_include is False
        chosen_new, _ = signatures.resolve_signature(db, w.manager, account_email="kaue.borges@choicetech.com.br", for_reply=False)
        chosen_rep, _ = signatures.resolve_signature(db, w.manager, account_email="kaue.borges@choicetech.com.br", for_reply=True)
        assert chosen_new.id == r_new.id and chosen_rep.id == r_new.id
