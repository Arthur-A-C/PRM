"""Testes offline do monitoramento proativo contínuo do Outlook, respostas contextualizadas,
privacidade, e-mails sem resposta, resumo diário e continuidade de conversa."""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import httpx2
import pytest
from sqlalchemy import select

from app.models.intelligence import (
    IntelligenceConversation,
    IntelligenceEvent,
    IntelligenceMessage,
    IntelligenceOutlookSyncState,
    IntelligenceTrackedThread,
)
from app.models.meetings import Activity, Meeting, MeetingRun
from app.services import notifications as notif_service
from app.services.intelligence import engine, microsoft, outlook_monitor, proactive, providers, scheduling, usage
from test_intelligence import FakeProvider, H, TurnResult, actions_of, call, sse, tools_turn, world  # noqa: F401
from test_intelligence_fase1b import _jwt, ms_settings, settings_with


def _connect_user(w, email="kaue.borges@choicetech.com.br", name="Kauê Borges"):
    def entra(_req):
        return httpx2.Response(200, json={
            "access_token": "AT-" + uuid.uuid4().hex,
            "refresh_token": "RT-" + uuid.uuid4().hex,
            "expires_in": 3600,
            "scope": w.state.settings.intelligence_ms_scopes,
            "id_token": _jwt({"preferred_username": email, "name": name, "tid": "51751dcb-745e-4454-b778-703c2134994e"}),
        })

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(entra)
    from urllib.parse import parse_qs, urlsplit
    start = w.client.get("/api/v1/intelligence/microsoft/connect", follow_redirects=False)
    q = parse_qs(urlsplit(start.headers["location"]).query)
    w.client.get("/api/v1/intelligence/microsoft/callback", params={"code": "c0de", "state": q["state"][0]}, follow_redirects=False)


def test_incremental_delta_sync_and_zero_ai_calls_on_empty_poll(world, monkeypatch):
    w = world
    ms_settings(w, intelligence_proactive_ai_enabled=True)
    _connect_user(w)

    monkeypatch.setattr(providers, "make_provider", lambda *_a, **_kw: pytest.fail("Não pode chamar IA quando não há respostas novas!"))

    urls_seen = []
    phase = {"step": 1}

    def graph(req: httpx2.Request):
        full = str(req.url)
        urls_seen.append(full)
        if phase["step"] == 1:
            if "/sentitems/messages/delta" in full:
                return httpx2.Response(200, json={
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/sentitems/messages/delta?$deltatoken=S1",
                    "value": [{
                        "id": "SENT-001", "conversationId": "CONV-001", "internetMessageId": "<sent1@choicetech>",
                        "subject": "Cotação sensores", "from": {"emailAddress": {"address": "kaue.borges@choicetech.com.br"}},
                        "toRecipients": [{"emailAddress": {"address": "vendas@someh.com.br"}}],
                        "sentDateTime": "2026-12-15T12:00:00Z",
                    }],
                })
            if "/inbox/messages/delta" in full:
                return httpx2.Response(200, json={
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=I1",
                    "value": [],
                })
        elif phase["step"] == 2:
            if "$deltatoken=S1" in full or "$deltatoken=I1" in full:
                return httpx2.Response(200, json={
                    "@odata.deltaLink": full.replace("1", "2"),
                    "value": [],
                })
        return httpx2.Response(200, json={"value": []})

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(graph)
    with w.session() as db:
        now = datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc)
        proactive.run_for_user(db, w.state.settings, w.manager, now=now, check_outlook=True)
        db.commit()
        st = db.scalar(select(IntelligenceOutlookSyncState).where(IntelligenceOutlookSyncState.user_id == w.manager.id))
        assert st.sent_delta_link.endswith("S1") and st.inbox_delta_link.endswith("I1")
        assert db.scalar(select(IntelligenceTrackedThread).where(IntelligenceTrackedThread.sent_message_id == "SENT-001")) is not None

        phase["step"] = 2
        proactive.run_for_user(db, w.state.settings, w.manager, now=now + timedelta(minutes=2), check_outlook=True)
        db.commit()
        assert any("$deltatoken=I1" in u for u in urls_seen)
        assert any("$deltatoken=S1" in u for u in urls_seen)


def test_luiz_salary_reply_with_prm_closed_confidential_masking_and_isolation(world):
    w = world
    ms_settings(w, intelligence_automation_enabled=False, intelligence_proactive_ai_enabled=False)
    _connect_user(w)

    def graph(req: httpx2.Request):
        p = str(req.url)
        if "/sentitems/messages/delta" in p:
            return httpx2.Response(200, json={
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/sentitems/messages/delta?$deltatoken=L1",
                "value": [{
                    "id": "SENT-LUIZ-01",
                    "conversationId": "CONV-LUIZ-SAL",
                    "internetMessageId": "<luiz-req-1@choicetech.com.br>",
                    "subject": "Pedido de aumento salarial",
                    "from": {"emailAddress": {"address": "kaue.borges@choicetech.com.br"}},
                    "toRecipients": [{"emailAddress": {"address": "luiz@choicetech.com.br", "name": "Luiz"}}],
                    "sentDateTime": "2026-12-15T11:00:00Z",
                }],
            })
        if "/inbox/messages/delta" in p:
            return httpx2.Response(200, json={
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=L2",
                "value": [{
                    "id": "MSG-LUIZ-RESP-01",
                    "conversationId": "CONV-LUIZ-SAL",
                    "subject": "Re: Pedido de aumento salarial",
                    "from": {"emailAddress": {"address": "luiz@choicetech.com.br", "name": "Luiz"}},
                    "toRecipients": [{"emailAddress": {"address": "kaue.borges@choicetech.com.br"}}],
                    "receivedDateTime": "2026-12-15T13:30:00Z",
                    "bodyPreview": "Estou de férias e retorno em 2027.",
                    "body": {"contentType": "Text", "content": "Olá, estou de férias e retorno em 2027."},
                }],
            })
        return httpx2.Response(200, json={"value": []})

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(graph)
    with w.session() as db:
        # Mesmo com automation_enabled=False e PRM fechado, run_cycle do worker monitora conta autorizada
        res = proactive.run_cycle(db, w.state.settings, now=datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc), check_outlook=True)
        assert res["created"] >= 1

        ev = db.scalar(select(IntelligenceEvent).where(
            IntelligenceEvent.user_id == w.manager.id,
            IntelligenceEvent.source_id == "MSG-LUIZ-RESP-01",
        ))
        assert ev is not None
        assert ev.event_type == "resposta_automatica_email"
        assert ev.is_confidential is True
        assert ev.conversation_id is not None
        assert "Luiz" in ev.message and "aumento salarial" in ev.message.lower()

        # Conversa espontânea foi iniciada pela IA com contexto persistente
        conv = db.get(IntelligenceConversation, ev.conversation_id)
        first_msg = db.scalar(select(IntelligenceMessage).where(IntelligenceMessage.conversation_id == conv.id))
        assert first_msg.role == "assistant"
        assert first_msg.data["proactive_context"]["email_id"] == "MSG-LUIZ-RESP-01"

        # Sino de notificações mascara assunto confidencial e desabilita toast
        bell = notif_service.inbox(db, w.manager, limit=20)
        p_item = next(i for i in bell["items"] if i["id"] == str(ev.id))
        assert p_item["label"] == "Privado" and p_item["toast"] is False
        assert "aumento salarial" not in p_item["title"].lower() and "aumento salarial" not in p_item["text"].lower()
        assert p_item["url"] == f"/intelligence?conversa={ev.conversation_id}"

        # Outro funcionário / gestor não vê nem evento nem conversa privada
        assert notif_service.inbox(db, w.seller, limit=20)["items"] == []
        w.state.user = w.seller
        assert w.client.get(f"/api/v1/intelligence/conversations/{ev.conversation_id}").status_code == 404
        w.state.user = w.manager


def test_correlation_headers_subject_receipt_attachment_and_meeting_conflict(world):
    w = world
    ms_settings(w, intelligence_proactive_ai_enabled=False)
    _connect_user(w)

    now = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
    with w.session() as db:
        # 1) Thread rastreada sem conversationId igual, para validar In-Reply-To e Assunto+Remetente
        db.add(IntelligenceTrackedThread(
            organization_id=w.org.id, user_id=w.manager.id, account_email="kaue.borges@choicetech.com.br",
            conversation_id_ext="CONV-ORIG-H", internet_message_id="<orig-hdr-99@choicetech.com.br>",
            sent_message_id="SENT-HDR-99", subject="Proposta Comercial Industrial",
            recipients_json=["diretor@parceiro.com.br"], sent_at=now - timedelta(hours=3),
        ))
        db.add(IntelligenceTrackedThread(
            organization_id=w.org.id, user_id=w.manager.id, account_email="kaue.borges@choicetech.com.br",
            conversation_id_ext="CONV-ORIG-SUBJ", internet_message_id="<orig-subj-88@choicetech.com.br>",
            sent_message_id="SENT-SUBJ-88", subject="Especificação Técnica Sensor M12",
            recipients_json=["engenharia@cliente.com.br"], sent_at=now - timedelta(hours=2),
        ))
        # Reunião existente às 15:00 BRT (= 18:00 UTC) para gerar conflito com convite
        m = Meeting(organization_id=w.org.id, creator_id=w.manager.id, title="Reunião Interna Fixa", meeting_date=date(2026, 12, 16))
        db.add(m); db.flush()
        run = MeetingRun(organization_id=w.org.id, meeting_id=m.id, stage="schedule", key="k-fixa", state="succeeded")
        db.add(run); db.flush()
        db.add(Activity(
            organization_id=w.org.id, meeting_id=m.id, analysis_run_id=run.id, proposal_local_id="meeting-event",
            creator_id=w.manager.id, assignee_user_id=w.manager.id, kind="event", title="Reunião Interna Fixa",
            description="", approval="published", status="todo", timezone="UTC",
            due_at=datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc),
            end_at=datetime(2026, 12, 16, 19, 0, tzinfo=timezone.utc),
        ))
        db.commit()

    def graph(req: httpx2.Request):
        p = str(req.url)
        if "/inbox/messages/delta" in p:
            return httpx2.Response(200, json={"value": [
                {
                    "id": "MSG-HDR-REPLY", "conversationId": "CONV-DIFERENTE",
                    "internetMessageHeaders": [{"name": "In-Reply-To", "value": "<orig-hdr-99@choicetech.com.br>"}],
                    "subject": "Outro assunto sem prefixo", "from": {"emailAddress": {"name": "Diretor", "address": "diretor@parceiro.com.br"}},
                    "receivedDateTime": "2026-12-15T13:50:00Z", "hasAttachments": True,
                    "bodyPreview": "Segue nova tabela de preços em anexo.",
                },
                {
                    "id": "MSG-SUBJ-REPLY", "conversationId": "CONV-OUTRA-AINDA",
                    "subject": "Re: Especificação Técnica Sensor M12",
                    "from": {"emailAddress": {"name": "Engenharia", "address": "engenharia@cliente.com.br"}},
                    "receivedDateTime": "2026-12-15T13:51:00Z", "hasAttachments": False,
                    "bodyPreview": "Recebido, podemos agendar?",
                },
                {
                    "id": "MSG-READ-RCPT", "conversationId": "CONV-ORIG-SUBJ",
                    "subject": "Read: Especificação Técnica Sensor M12",
                    "from": {"emailAddress": {"name": "Engenharia", "address": "engenharia@cliente.com.br"}},
                    "receivedDateTime": "2026-12-15T13:52:00Z",
                    "bodyPreview": "Confirmação de leitura.",
                },
                {
                    "id": "MSG-INVITE-CONF", "conversationId": "CONV-INV-1",
                    "@odata.type": "#microsoft.graph.eventMessageRequest", "meetingMessageType": "meetingRequest",
                    "subject": "Convite: Call Parceiro", "from": {"emailAddress": {"name": "Parceiro", "address": "convite@parceiro.com"}},
                    "receivedDateTime": "2026-12-15T13:55:00Z",
                    "event": {"start": {"dateTime": "2026-12-16T15:15:00"}, "end": {"dateTime": "2026-12-16T16:00:00"}},
                },
            ]})
        return httpx2.Response(200, json={"value": []})

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(graph)
    with w.session() as db:
        proactive.run_for_user(db, w.state.settings, w.manager, now=now, check_outlook=True)
        db.commit()
        types = {e.source_id: e.event_type for e in db.scalars(select(IntelligenceEvent).where(IntelligenceEvent.user_id == w.manager.id))}
        assert types["MSG-HDR-REPLY"] == "anexo_comercial_email"
        assert types["MSG-SUBJ-REPLY"] == "resposta_email_outlook"
        assert types["MSG-READ-RCPT"] == "confirmacao_recebimento_email"
        assert types["MSG-INVITE-CONF"] == "convite_reuniao_conflito"


def test_unanswered_email_followup_no_repeat_and_preferences(world):
    w = world
    ms_settings(w, intelligence_proactive_ai_enabled=False)
    _connect_user(w)

    now = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
    with w.session() as db:
        scheduling.update_preferences(db, w.manager, unanswered_followup_days=3, daily_briefing_hour="08:00")
        db.add(IntelligenceTrackedThread(
            organization_id=w.org.id, user_id=w.manager.id, account_email="kaue.borges@choicetech.com.br",
            conversation_id_ext="CONV-SEM-RESP", sent_message_id="SENT-SEM-RESP-1",
            subject="Solicitação de cotação sensores", recipients_json=["vendas@someh.com.br"],
            sent_at=now - timedelta(days=4), supplier_id=w.someh.id, supplier_name=w.someh.name,
            has_reply=False,
        ))
        db.commit()

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(lambda _r: httpx2.Response(200, json={"value": []}))
    with w.session() as db:
        proactive.run_for_user(db, w.state.settings, w.manager, now=now, check_outlook=True)
        db.commit()
        evs = list(db.scalars(select(IntelligenceEvent).where(
            IntelligenceEvent.user_id == w.manager.id,
            IntelligenceEvent.event_type == "email_sem_resposta",
        )))
        assert len(evs) == 1 and "SOMEH" in evs[0].message

        # Segunda execução não repete a notificação de e-mail sem retorno
        proactive.run_for_user(db, w.state.settings, w.manager, now=now + timedelta(hours=1), check_outlook=True)
        db.commit()
        assert len(list(db.scalars(select(IntelligenceEvent).where(
            IntelligenceEvent.user_id == w.manager.id,
            IntelligenceEvent.event_type == "email_sem_resposta",
        )))) == 1


def test_proactive_conversation_continuity_and_cost_separation(world):
    w = world
    ms_settings(w, intelligence_proactive_ai_enabled=False)
    _connect_user(w)

    with w.session() as db:
        ev = proactive.record_event(
            db, w.manager,
            event_type="resposta_email_outlook",
            dedup_key="cont-test-1",
            priority="alta",
            title="Resposta de Luiz: Aumento salarial",
            message="Kauê, o Luiz respondeu dizendo que está de férias até 2027.",
            source_kind="email",
            source_id="MSG-CONT-999",
            now=datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc),
        )
        conv_id = proactive.ensure_proactive_conversation(
            db, w.manager, ev,
            proactive_context={
                "email_id": "MSG-CONT-999",
                "conversa_outlook_id": "CONV-CONT-999",
                "remetente_nome": "Luiz",
                "remetente_email": "luiz@choicetech.com.br",
                "assunto_original": "Pedido de aumento salarial",
                "tipo_mensagem": "automatica_ferias",
            },
            usage={"input_tokens": 100, "output_tokens": 50},
            cost_usd=0.000035,
            model="claude-haiku-5-5",
            conv_title="Proativo · Luiz",
        )
        db.commit()

    # Usuário responde diretamente na conversa espontânea sem repetir assunto nem remetente
    w.state.provider = FakeProvider([
        tools_turn(call("outlook_responder_email", email_id="MSG-CONT-999", corpo="Obrigado, falamos no seu retorno.")),
        TurnResult("Preparei a resposta para o Luiz aguardando sua confirmação.", [], "end_turn"),
    ])
    resp = w.client.post(f"/api/v1/intelligence/conversations/{conv_id}/messages", headers=H, json={"text": "Responde agradecendo"})
    assert resp.status_code == 200
    evs = sse(resp)
    card = actions_of(evs)[0]
    assert card["status"] == "aguardando_confirmacao" and card["tool"] == "outlook_responder_email"

    # history_for_model manteve a mensagem proativa inicial sem descartar!
    opened = w.state.provider.log["opened"][0]
    assert opened["history"][0]["role"] == "user"
    assert opened["history"][1]["role"] == "assistant" and "férias até 2027" in opened["history"][1]["content"]
    # Contexto atual traz os identificadores reais da notificação proativa
    current_ctx_txt = opened["history"][-1]["content"][0]["text"]
    assert "MSG-CONT-999" in current_ctx_txt and "luiz@choicetech.com.br" in current_ctx_txt

    # Custo proativo fica separado da categoria "conversa" no relatório
    with w.session() as db:
        rep = usage.report(db, w.org.id, date.today(), date.today(), user_id=w.manager.id)
        assert "proativo" in rep["por_categoria"]
        assert rep["por_categoria"]["proativo"]["custo_usd"] == pytest.approx(0.000035)
