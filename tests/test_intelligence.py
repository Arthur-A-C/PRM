"""PRM Intelligence: ferramentas reais do PRM, permissões do funcionário, confirmação vinculada e auditoria.

O provedor de IA é substituído por um roteiro (FakeProvider): nenhum teste chama a API externa. O roteiro decide
quais ferramentas o "modelo" chama; o que se testa é o que o PRM faz com essas chamadas.
"""
import json
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings, get_settings
from app.db import get_db_session
from app.dependencies import get_current_auth
from app.models import Organization, User
from app.models.intelligence import INTELLIGENCE_MODELS, IntelligenceAction, IntelligenceMessage
from app.models.meetings import MEETING_TABLES, Activity
from app.models.suppliers import MODELS as SUPPLIER_MODELS, Supplier, SupplierInteraction
from app.routers import intelligence as routes
from app.services.intelligence import engine, providers
from app.services.intelligence.providers import ToolCall, TurnResult
from app.services.security import hash_secret

H = {"X-CSRF-Token": "csrf"}


class FakeSession:
    def __init__(self, script, log):
        self.script, self.log = script, log

    def turn(self, on_text):
        step = self.script.pop(0) if self.script else TurnResult("Pronto.", [], "end_turn")
        if callable(step):
            step = step(self.log)
        if step.text:
            on_text(step.text)
        return step

    def add_tool_results(self, results):
        self.log["results"].append(results)

    def add_tools(self, specs):
        added = [s.name for s in specs]
        self.log.setdefault("loaded_tools", []).extend(added)
        return added


class FakeProvider:
    name, model = "fake", "fake-model"

    def __init__(self, script):
        self.script, self.log = script, {"results": [], "opened": []}

    def open_session(self, system, history, tools):
        self.log["opened"].append({"system": system, "history": history, "tools": [t.name for t in tools]})
        return FakeSession(self.script, self.log)


def call(name, **args):
    return ToolCall(id="toolu_" + uuid.uuid4().hex[:8], name=name, input=args)


def tools_turn(*calls):
    return TurnResult("", list(calls), "tool_use")


@pytest.fixture
def world(monkeypatch):
    # PRM_TEST_POSTGRES_URL (banco descartável) roda os mesmos testes no PostgreSQL: threads do streaming e FOR UPDATE reais.
    postgres = os.environ.get("PRM_TEST_POSTGRES_URL")
    engine_ = create_engine(postgres) if postgres else create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    tables = [Organization.__table__, User.__table__, *MEETING_TABLES, *(m.__table__ for m in (*SUPPLIER_MODELS, *INTELLIGENCE_MODELS))]
    if postgres:
        _reset_schema(engine_)
    Organization.metadata.create_all(engine_, tables=tables)
    with Session(engine_, expire_on_commit=False) as db:
        org, other = Organization(name="Grupo"), Organization(name="Outra")
        db.add_all([org, other]); db.flush()
        mk = lambda name, role, o=org: User(organization_id=o.id, name=name, email=f"{name.lower()}@example.test", password_hash="x", role=role, active=True)
        manager, seller, seller2, outsider = mk("Gestora", "gestor"), mk("Djerke", "vendedor"), mk("Garratini", "vendedor"), mk("Fora", "gestor", other)
        db.add_all([manager, seller, seller2, outsider]); db.flush()
        someh = Supplier(organization_id=org.id, responsible_user_id=seller.id, name="SOMEH Máquinas", score="morno", stage="negociacao", data={})
        bea = Supplier(organization_id=org.id, responsible_user_id=seller2.id, name="BEA Sensors", score="frio", stage="contato_inicial",
                       data={"commercial": {"source_event": "SPS"}})
        db.add_all([someh, bea]); db.commit()
    state = SimpleNamespace(user=manager, provider=None)
    settings = Settings(_env_file=None, intelligence_enabled=True, intelligence_api_key="sk-test", intelligence_model="fake-model")
    monkeypatch.setattr(providers, "make_provider", lambda s, client=None: state.provider)
    app = FastAPI(); app.include_router(routes.router)
    app.dependency_overrides[get_current_auth] = lambda: SimpleNamespace(user=state.user, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))

    def db_session():
        with Session(engine_, expire_on_commit=False) as session:
            yield session
    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[get_settings] = lambda: state.settings
    state.settings = settings
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, state=state, engine=engine_, org=org, manager=manager, seller=seller, seller2=seller2,
                              outsider=outsider, someh=someh, bea=bea, session=lambda: Session(engine_, expire_on_commit=False))
    if postgres:
        _reset_schema(engine_)
    engine_.dispose()


def _reset_schema(engine_):
    """Só para o banco DESCARTÁVEL de PRM_TEST_POSTGRES_URL: recria o schema public (tabelas extras dos testes incluídas)."""
    from sqlalchemy import text
    assert "teste" in str(engine_.url.database), "PRM_TEST_POSTGRES_URL precisa apontar para um banco de teste"
    with engine_.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))


def sse(response):
    events = []
    for block in response.text.split("\n\n"):
        kind, data = None, ""
        for line in block.splitlines():
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                data += line[6:]
        if kind:
            events.append((kind, json.loads(data or "{}")))
    return events


def ask(w, text, *script):
    w.state.provider = FakeProvider(list(script))
    conversation = w.client.post("/api/v1/intelligence/conversations", headers=H).json()["id"]
    response = w.client.post(f"/api/v1/intelligence/conversations/{conversation}/messages", headers=H, json={"text": text})
    assert response.status_code == 200, response.text
    return conversation, sse(response)


def actions_of(events):
    return [data["action"] for kind, data in events if kind == "action"]


def test_disabled_flag_hides_the_whole_api(world):
    world.state.settings = Settings(_env_file=None, intelligence_enabled=False)
    assert world.client.get("/api/v1/intelligence/config").status_code == 404
    assert world.client.post("/api/v1/intelligence/conversations", headers=H).status_code == 404


def test_write_requests_need_csrf(world):
    assert world.client.post("/api/v1/intelligence/conversations").status_code == 403


def test_read_tool_uses_real_suppliers_streams_text_and_is_audited(world):
    w = world
    conversation, events = ask(w, "Quais fornecedores estão quentes ou frios?",
                               tools_turn(call("buscar_fornecedores", score="frio")),
                               TurnResult("A BEA Sensors está fria.", [], "end_turn"))
    kinds = [k for k, _ in events]
    assert kinds[0] == "start" and "text" in kinds and kinds[-1] == "done"
    result = w.state.provider.log["results"][0][0][1]
    assert result["status"] == "executada" and [f["nome"] for f in result["fornecedores"]] == ["BEA Sensors"]
    assert result["fornecedores"][0]["link"] == f"/fornecedores?fornecedor={w.bea.id}" and result["fornecedores"][0]["fonte"] == "SPS"
    with w.session() as db:
        action = db.scalar(select(IntelligenceAction))
        assert (action.tool, action.risk, action.status, action.user_id) == ("buscar_fornecedores", "read", "executada", w.manager.id)
        answer = db.scalar(select(IntelligenceMessage).where(IntelligenceMessage.role == "assistant"))
        assert answer.text == "A BEA Sensors está fria." and answer.data["actions"] == [str(action.id)]
    # O contexto do funcionário vem da sessão, com a data de hoje; o histórico é só texto.
    opened = w.state.provider.log["opened"][0]
    context = opened["history"][-1]["content"][0]["text"]
    assert "Gestora" in context and "Hoje:" in context and "buscar_fornecedores" in opened["tools"]


def test_score_change_waits_for_confirmation_then_runs_once_with_supplier_audit(world):
    w = world
    conversation, events = ask(w, "Muda o score da SOMEH para quente",
                               tools_turn(call("alterar_score_fornecedor", fornecedor_id=str(w.someh.id), score="quente")),
                               TurnResult("Preparei a alteração; confirme no cartão.", [], "end_turn"))
    card = actions_of(events)[0]
    assert card["status"] == "aguardando_confirmacao" and "Morno → Quente" in card["summary"]
    told = w.state.provider.log["results"][0][0][1]
    assert told["status"] == "aguardando_confirmacao" and "Não diga que já foi feita" in told["instrucao"]
    with w.session() as db:
        assert db.get(Supplier, w.someh.id).score == "morno"  # nada muda antes de confirmar
    done = w.client.post(f"/api/v1/intelligence/actions/{card['id']}/confirm", headers=H)
    assert done.status_code == 200 and done.json()["status"] == "confirmada" and done.json()["result"]["score_novo"] == "Quente"
    assert w.client.post(f"/api/v1/intelligence/actions/{card['id']}/confirm", headers=H).status_code == 409
    with w.session() as db:
        assert db.get(Supplier, w.someh.id).score == "quente"
        audit = db.scalar(select(SupplierInteraction).where(SupplierInteraction.event == "score_changed"))
        assert audit.actor_id == w.manager.id and audit.data == {"before": "morno", "after": "quente"}
    messages = w.client.get(f"/api/v1/intelligence/conversations/{conversation}").json()["messages"]
    assert messages[-1]["role"] == "event" and "executada no PRM" in messages[-1]["text"]


def test_one_message_with_three_actions_creates_three_cards_and_each_runs_on_confirm(world):
    w = world
    monday = date.today() + timedelta(days=(7 - date.today().weekday()) or 7)
    conversation, events = ask(
        w, "Registra uma interação com a SOMEH sobre os valores das máquinas, altera o score para quente e cria uma tarefa para eu ligar na segunda.",
        tools_turn(call("registrar_interacao", fornecedor_id=str(w.someh.id), tipo="Negociação", resumo="Tratamos sobre os valores das máquinas"),
                   call("alterar_score_fornecedor", fornecedor_id=str(w.someh.id), score="quente"),
                   call("criar_tarefa", titulo="Entrar em contato com a SOMEH", prazo=monday.isoformat(), fornecedor_id=str(w.someh.id))),
        TurnResult("Três ações aguardando confirmação.", [], "end_turn"))
    cards = actions_of(events)
    assert [c["tool"] for c in cards] == ["registrar_interacao", "alterar_score_fornecedor", "criar_tarefa"]
    assert all(c["status"] == "aguardando_confirmacao" for c in cards)
    for c in cards:
        assert w.client.post(f"/api/v1/intelligence/actions/{c['id']}/confirm", headers=H).json()["status"] == "confirmada"
    with w.session() as db:
        assert db.scalar(select(SupplierInteraction).where(SupplierInteraction.event == "interaction_created")).data["summary"] == "Tratamos sobre os valores das máquinas"
        assert db.get(Supplier, w.someh.id).score == "quente"
        task = db.scalar(select(Activity).where(Activity.title == "Entrar em contato com a SOMEH"))
        assert task.due_date == monday and task.assignee_user_id == w.manager.id and task.details["supplier_id"] == str(w.someh.id)
        assert task.approval == "published"


def test_seller_only_reaches_own_suppliers_and_cannot_act_on_others(world):
    w = world
    w.state.user = w.seller
    _, events = ask(w, "Liste fornecedores e mude a BEA para quente",
                    tools_turn(call("buscar_fornecedores"), call("alterar_score_fornecedor", fornecedor_id=str(w.bea.id), score="quente")),
                    TurnResult("Feito o que foi possível.", [], "end_turn"))
    listing, change = (r[1] for r in w.state.provider.log["results"][0])
    assert [f["nome"] for f in listing["fornecedores"]] == ["SOMEH Máquinas"]
    assert change["status"] == "erro" and "sem acesso" in change["erro"]
    assert actions_of(events) == []  # nada para confirmar
    with w.session() as db:
        assert db.get(Supplier, w.bea.id).score == "frio"
        assert db.scalar(select(IntelligenceAction).where(IntelligenceAction.tool == "alterar_score_fornecedor")).status == "falhou"


def test_employee_activity_respects_hierarchy_and_never_invents(world):
    w = world
    with w.session() as db:
        db.add(SupplierInteraction(organization_id=w.org.id, supplier_id=w.someh.id, actor_id=w.seller.id, event="interaction_created",
                                   data={"type": "Ligação", "summary": "Pedido de desconto de 5%"}))
        db.commit()
    _, _ = ask(w, "O que o Djerke fez hoje?", tools_turn(call("consultar_atividades_funcionario", funcionario_id=str(w.seller.id))),
               TurnResult("Resumo.", [], "end_turn"))
    report = w.state.provider.log["results"][0][0][1]
    assert report["funcionario"] == "Djerke" and report["historico_fornecedores"][0]["fornecedor"] == "SOMEH Máquinas"
    assert "Pedido de desconto de 5%" in report["historico_fornecedores"][0]["detalhe"] and report["sem_registros"] is False
    _, _ = ask(w, "E o Garratini?", tools_turn(call("consultar_atividades_funcionario", funcionario_id=str(w.seller2.id))),
               TurnResult("Sem registros.", [], "end_turn"))
    assert w.state.provider.log["results"][0][0][1]["sem_registros"] is True
    w.state.user = w.seller2  # vendedor não consulta colega
    _, _ = ask(w, "O que o Djerke fez?", tools_turn(call("consultar_atividades_funcionario", funcionario_id=str(w.seller.id))),
               TurnResult("Não posso.", [], "end_turn"))
    denied = w.state.provider.log["results"][0][0]
    assert denied[2] is True and "somente as suas próprias" in denied[1]["erro"]


def test_confirmation_is_bound_to_the_requester_and_expires(world):
    w = world
    _, events = ask(w, "score", tools_turn(call("alterar_score_fornecedor", fornecedor_id=str(w.someh.id), score="quente")),
                    TurnResult("Confirme.", [], "end_turn"))
    card = actions_of(events)[0]
    w.state.user = w.seller  # outro funcionário não confirma (nem enxerga) a ação
    assert w.client.post(f"/api/v1/intelligence/actions/{card['id']}/confirm", headers=H).status_code == 404
    w.state.user = w.outsider
    assert w.client.post(f"/api/v1/intelligence/actions/{card['id']}/confirm", headers=H).status_code == 404
    w.state.user = w.manager
    with w.session() as db:
        action = db.get(IntelligenceAction, uuid.UUID(card["id"]))
        action.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
    expired = w.client.post(f"/api/v1/intelligence/actions/{card['id']}/confirm", headers=H)
    assert expired.status_code == 409 and "expirou" in expired.json()["detail"]
    with w.session() as db:
        assert db.get(Supplier, w.someh.id).score == "morno"


def test_tampered_parameters_are_refused(world):
    w = world
    _, events = ask(w, "score", tools_turn(call("alterar_score_fornecedor", fornecedor_id=str(w.someh.id), score="quente")),
                    TurnResult("Confirme.", [], "end_turn"))
    card = actions_of(events)[0]
    with w.session() as db:
        action = db.get(IntelligenceAction, uuid.UUID(card["id"]))
        action.params = {**action.params, "score": "congelando"}
        db.commit()
    assert w.client.post(f"/api/v1/intelligence/actions/{card['id']}/confirm", headers=H).status_code == 409


def test_conversations_are_individual(world):
    w = world
    conversation, _ = ask(w, "Olá", TurnResult("Olá!", [], "end_turn"))
    assert [c["id"] for c in w.client.get("/api/v1/intelligence/conversations").json()["items"]] == [conversation]
    w.state.user = w.seller
    assert w.client.get(f"/api/v1/intelligence/conversations/{conversation}").status_code == 404
    assert w.client.get("/api/v1/intelligence/conversations").json()["items"] == []
    assert w.client.post(f"/api/v1/intelligence/conversations/{conversation}/messages", headers=H, json={"text": "oi"}).status_code == 404


def test_without_confirmation_policy_simple_writes_run_directly(world):
    w = world
    w.state.settings = Settings(_env_file=None, intelligence_enabled=True, intelligence_api_key="k", intelligence_model="m",
                                intelligence_confirm_writes=False)
    _, events = ask(w, "score", tools_turn(call("alterar_score_fornecedor", fornecedor_id=str(w.someh.id), score="quente")),
                    TurnResult("Alterado.", [], "end_turn"))
    assert actions_of(events)[0]["status"] == "executada"
    with w.session() as db:
        assert db.get(Supplier, w.someh.id).score == "quente"


def test_invalid_arguments_and_unknown_tools_never_touch_data(world):
    w = world
    _, events = ask(w, "x", tools_turn(call("alterar_score_fornecedor", fornecedor_id=str(w.someh.id), score="fervendo"),
                                       call("executar_sql", sql="DELETE FROM suppliers")),
                    TurnResult("Não consegui.", [], "end_turn"))
    bad, unknown = w.state.provider.log["results"][0]
    assert bad[2] is True and "Parâmetros inválidos" in bad[1]["erro"]
    assert unknown[2] is True and "Ferramenta inexistente" in unknown[1]["erro"]
    with w.session() as db:
        assert db.get(Supplier, w.someh.id).score == "morno" and db.scalar(select(Supplier).where(Supplier.id == w.bea.id))


def test_task_without_deadline_is_sent_back_to_ask(world):
    w = world
    _, events = ask(w, "cria tarefa", tools_turn(call("criar_tarefa", titulo="Ligar para a SOMEH")), TurnResult("Qual o prazo?", [], "end_turn"))
    result = w.state.provider.log["results"][0][0]
    assert result[2] is True and "Falta o prazo" in result[1]["erro"] and actions_of(events) == []


def test_daily_limit_and_unconfigured_provider(world):
    w = world
    w.state.settings = Settings(_env_file=None, intelligence_enabled=True, intelligence_daily_requests_per_user=1,
                                intelligence_api_key="k", intelligence_model="m")
    ask(w, "primeira", TurnResult("ok", [], "end_turn"))
    _, events = ask(w, "segunda", TurnResult("ok", [], "end_turn"))
    assert events[0][0] == "error" and "limite diário" in events[0][1]["message"]

    def unavailable(settings, client=None):
        raise providers.ProviderUnavailable("PRM Intelligence sem chave de API ou modelo configurado.")
    w.state.settings = Settings(_env_file=None, intelligence_enabled=True)
    import app.services.intelligence.providers as module
    original = module.make_provider
    module.make_provider = unavailable
    try:
        w.state.user = w.seller
        conversation = w.client.post("/api/v1/intelligence/conversations", headers=H).json()["id"]
        events = sse(w.client.post(f"/api/v1/intelligence/conversations/{conversation}/messages", headers=H, json={"text": "oi"}))
    finally:
        module.make_provider = original
    assert ("error" in [k for k, _ in events]) and any("sem chave" in d.get("message", "") for _, d in events)


def test_history_is_text_only_and_marks_system_records(world):
    w = world
    conversation, events = ask(w, "score", tools_turn(call("alterar_score_fornecedor", fornecedor_id=str(w.someh.id), score="quente")),
                               TurnResult("Confirme no cartão.", [], "end_turn"))
    w.client.post(f"/api/v1/intelligence/actions/{actions_of(events)[0]['id']}/confirm", headers=H)
    w.state.provider = FakeProvider([TurnResult("ok", [], "end_turn")])
    w.client.post(f"/api/v1/intelligence/conversations/{conversation}/messages", headers=H, json={"text": "e agora?"})
    history = w.state.provider.log["opened"][0]["history"]
    # pergunta anterior; resposta + registro da confirmação (no papel da IA, nunca grudado no pedido seguinte); pergunta atual
    assert [h["role"] for h in history] == ["user", "assistant", "user"]
    assert history[0]["content"] == "score" and history[1]["content"].startswith("Confirme no cartão.")
    assert "[Registro automático do PRM: ação alterar_score_fornecedor confirmada e executada]" in history[1]["content"]
    assert "Morno" not in history[1]["content"]  # o texto livre do resumo não volta no papel da IA
    assert history[2]["content"][-1]["text"] == "e agora?"


def test_migration_matches_models(world):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect
    fresh = create_engine("sqlite://", poolclass=StaticPool)
    Organization.__table__.create(fresh); User.__table__.create(fresh)
    for t in (*MEETING_TABLES, *(m.__table__ for m in SUPPLIER_MODELS)):
        t.create(fresh)
    modules = []
    for name in ("20261211_0028_prm_intelligence", "20261212_0029_intelligence_files_accounts_automation",
                 "20261212_0030_intelligence_memory_and_calendar_sync",
                 "20261214_0031_intelligence_proactive_and_scheduling",
                 "20261215_0032_intelligence_email_signatures",
                 "20261215_0033_signature_account_fk_set_null",
                 "20261215_0034_proactive_outlook_monitoring"):
        spec = importlib.util.spec_from_file_location(name, Path(f"migrations/versions/{name}.py"))
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        modules.append(module)
    assert modules[0].down_revision == "20261126_0027"
    for prev, cur in zip(modules, modules[1:]):
        assert cur.down_revision == prev.revision
    with fresh.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            for module in modules:
                module.upgrade()
            for model in INTELLIGENCE_MODELS:
                assert {c["name"] for c in inspect(connection).get_columns(model.__tablename__)} == set(model.__table__.columns.keys())
            fks = {fk["name"]: fk for fk in inspect(connection).get_foreign_keys("intelligence_email_signatures")}
            assert fks["fk_intel_sig_account_id"]["options"].get("ondelete") == "SET NULL"
            for module in reversed(modules):
                module.downgrade()
            assert not [t for t in inspect(connection).get_table_names() if t.startswith("intelligence_")]
            assert "users" in inspect(connection).get_table_names()


def test_claude_provider_request_shape_offline():
    """SDK oficial com transporte simulado: confere o pedido (modelo, cache, ferramentas, fallback) e a leitura do stream."""
    import anthropic
    import httpx2
    seen = {}
    events = [
        ("message_start", {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                                                                 "content": [], "stop_reason": None, "stop_sequence": None,
                                                                 "usage": {"input_tokens": 10, "output_tokens": 1}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Vou buscar."}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "buscar_fornecedores", "input": {}}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{\"score\": \"quente\"}"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 1}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 20}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    body = "".join(f"event: {k}\ndata: {json.dumps(v)}\n\n" for k, v in events)

    def handler(request):
        seen["url"], seen["json"], seen["headers"] = str(request.url), json.loads(request.content), dict(request.headers)
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())
    client = anthropic.Anthropic(api_key="sk-test", http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)))
    settings = Settings(_env_file=None, intelligence_enabled=True, intelligence_model="claude-opus-5-5", intelligence_fallbacks=True)
    assert Settings(_env_file=None).intelligence_fallbacks is False and Settings(_env_file=None).intelligence_model == "claude-haiku-5-5"
    provider = providers.AnthropicProvider(settings, client=client)
    session = provider.open_session("prompt fixo", [{"role": "user", "content": "oi"}],
                                    [providers.ToolSpec("buscar_fornecedores", "desc", {"type": "object", "properties": {}})])
    deltas = []
    turn = session.turn(deltas.append)
    assert deltas == ["Vou buscar."] and turn.tool_calls[0].name == "buscar_fornecedores" and turn.tool_calls[0].input == {"score": "quente"}
    assert turn.stop_reason == "tool_use" and turn.usage["output_tokens"] == 20
    sent = seen["json"]
    assert sent["model"] == "claude-opus-5-5" and sent["stream"] is True and sent["thinking"] == {"type": "adaptive"}
    assert sent["system"][0]["cache_control"] == {"type": "ephemeral"} and sent["tools"][0]["eager_input_streaming"] is True
    assert sent["output_config"] == {"effort": "medium"} and sent["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in seen["headers"].get("anthropic-beta", "")
    session.add_tool_results([("toolu_1", {"status": "executada"}, False)])
    assert session.messages[-1]["content"][0]["tool_use_id"] == "toolu_1"


def test_page_and_menu_entry():
    from jinja2 import Environment, FileSystemLoader, select_autoescape
    from app.services.access import api_allowed, visible_navigation
    from app.routers.pages import NAV_ITEMS
    env = Environment(loader=FileSystemLoader("app/templates"), autoescape=select_autoescape(["html"]))
    html = env.get_template("shell.html").render(title="PRM Intelligence", active_path="/intelligence", nav_items=[("PRM Intelligence", "/intelligence")],
                                                 user={"name": "Ana Souza", "role": "vendedor"}, csrf_token="t", refined_analysis=None,
                                                 current_analysis={}, url_for=lambda endpoint, path: "/static" + path)
    assert "data-intel" in html and "/static/js/intelligence.js" in html and "/static/css/intelligence.css" in html
    assert "Olá, Ana." in html and "Esta área já possui rota própria" not in html
    assert ("PRM Intelligence", "/intelligence") in visible_navigation("vendedor", NAV_ITEMS)
    assert api_allowed("vendedor", "/api/v1/intelligence/conversations") and api_allowed("vendedor", "/api/v1/intelligence/actions/x/confirm")


@pytest.mark.skipif(not os.environ.get("PRM_TEST_POSTGRES_URL"), reason="concorrência real exige PostgreSQL (PRM_TEST_POSTGRES_URL)")
def test_concurrent_questions_cannot_exceed_the_daily_limit(world):
    """Contagem e gravação da pergunta acontecem com a linha do funcionário travada: o limite vale sob concorrência."""
    import threading
    w = world
    settings = Settings(_env_file=None, intelligence_enabled=True, intelligence_daily_requests_per_user=1, intelligence_api_key="k", intelligence_model="m")
    w.state.provider = FakeProvider([])
    conversation = w.client.post("/api/v1/intelligence/conversations", headers=H).json()["id"]
    outcomes, start = [], threading.Barrier(4)

    def one():
        turn = engine.Turn(w.session, settings, w.manager.id, uuid.UUID(conversation), "pergunta", provider_factory=lambda: FakeProvider([]))
        start.wait()
        outcomes.append([e["event"] for e in turn.stream()][0])
    threads = [threading.Thread(target=one) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(outcomes) == ["error", "error", "error", "start"]
    with w.session() as db:
        assert db.scalar(select(func.count()).select_from(IntelligenceMessage).where(IntelligenceMessage.role == "user")) == 1
