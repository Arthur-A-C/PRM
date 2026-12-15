"""Teste real de conversa longa (9 turnos) com Claude Haiku 5.5 validando consistência fim-a-fim.

Executa somente quando ``PRM_RUN_LIVE_HAIKU=1`` (pula na suíte offline padrão).
Usa chamadas REAIS à Anthropic API (modelo ``claude-haiku-5-5``, sem fallback) contra um banco SQLite em memória
e Microsoft Graph simulado em memória (zero e-mail ou compromisso real enviado para fora).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import uuid
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.db import get_db_session
from app.dependencies import get_current_auth, get_settings
from app.models import Organization, User
from app.models.intelligence import INTELLIGENCE_MODELS, IntelligenceAction, IntelligenceEmailSignature
from app.models.meetings import MEETING_TABLES
from app.models.suppliers import MODELS as SUPPLIER_MODELS, Supplier
from app.routers import intelligence as routes
from app.services.intelligence import microsoft
from app.services.security import hash_secret
from test_intelligence import H, actions_of, sse
from test_intelligence_fase1b import _jwt

PNG_1 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def _has_live_haiku() -> bool:
    return os.environ.get("PRM_RUN_LIVE_HAIKU") == "1" and bool(
        os.environ.get("PRM_INTELLIGENCE_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")
    )


@pytest.mark.skipif(not _has_live_haiku(), reason="Defina PRM_RUN_LIVE_HAIKU=1 e PRM_INTELLIGENCE_API_KEY para testar Haiku 5.5 real.")
def test_long_live_conversation_with_haiku_5_5_never_contradicts_backend(tmp_path, monkeypatch):
    import conftest as root_conftest

    allowed_ips = {info[4][0] for info in socket.getaddrinfo("api.anthropic.com", 443, type=socket.SOCK_STREAM)}

    def _allow_anthropic(real):
        def _connect(sock, address):
            if root_conftest._is_local(address) or (isinstance(address, tuple) and str(address[0]) in allowed_ips):
                return real(sock, address)
            raise RuntimeError(f"Conexão de rede real bloqueada nos testes: {address!r}")
        return _connect

    monkeypatch.setattr(socket.socket, "connect", _allow_anthropic(root_conftest._real_connect))
    monkeypatch.setattr(socket.socket, "connect_ex", _allow_anthropic(root_conftest._real_connect_ex))

    engine_ = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    tables = [Organization.__table__, User.__table__, *MEETING_TABLES, *(m.__table__ for m in (*SUPPLIER_MODELS, *INTELLIGENCE_MODELS))]
    Organization.metadata.create_all(engine_, tables=tables)

    with Session(engine_, expire_on_commit=False) as db:
        org = Organization(name="Grupo Choice / Portwell / SAG")
        db.add(org)
        db.flush()
        user = User(
            organization_id=org.id,
            name="Kauê Borges",
            email="kaue.borges@choicetech.com.br",
            password_hash="x",
            role="desenvolvedor",
            active=True,
        )
        db.add(user)
        db.flush()
        db.add(Supplier(organization_id=org.id, responsible_user_id=user.id, name="SOMEH Máquinas", score="quente", stage="negociacao", data={}))
        db.commit()

    api_key = os.environ.get("PRM_INTELLIGENCE_API_KEY") or os.environ.get("ANTHROPIC_API_KEY") or ""
    settings = Settings(
        _env_file=None,
        intelligence_enabled=True,
        intelligence_api_key=api_key,
        intelligence_model="claude-haiku-5-5",
        intelligence_fallbacks=False,
        intelligence_storage_dir=str(tmp_path / "intel"),
        intelligence_ms_client_id="894bbc97-c5a6-4979-9937-24428450d373",
        intelligence_ms_tenant="common",
        intelligence_ms_redirect_uri="http://localhost:8002/api/v1/intelligence/microsoft/callback",
        intelligence_token_key=base64.urlsafe_b64encode(b"k" * 32).decode("ascii"),
    )

    state = {"sent_mail": [], "events_created": [], "events_cancelled": []}
    sig_html = (
        '<html><body><p>Olá,</p>'
        '<div id="Signature"><table><tr>'
        '<td><img src="cid:logo-choice@live" alt="Choice"></td>'
        '<td><b>Kauê Borges</b><br>Engenharia · ChoiceTech<br>kaue.borges@choicetech.com.br</td>'
        '</tr></table></div></body></html>'
    )

    def graph_handler(req: httpx2.Request):
        url = str(req.url)
        p = req.url.path
        params = dict(req.url.params)
        if "oauth2/v2.0/token" in url:
            return httpx2.Response(200, json={
                "access_token": "AT-LIVE-TEST",
                "refresh_token": "RT-LIVE-TEST",
                "expires_in": 3600,
                "scope": settings.intelligence_ms_scopes,
                "id_token": _jwt({"preferred_username": "kaue.borges@choicetech.com.br", "name": "Kauê Borges", "tid": "51751dcb-745e-4454-b778-703c2134994e"}),
            })
        if req.method == "GET" and p.endswith("/me/mailFolders/sentitems/messages"):
            return httpx2.Response(200, json={"value": [{
                "id": "SENT-SIG-001-MSG",
                "subject": "Proposta Choice",
                "toRecipients": [{"emailAddress": {"address": "carlos@someh-teste.example"}}],
                "sentDateTime": "2026-12-14T15:00:00Z",
                "hasAttachments": True,
                "bodyPreview": "Segue proposta.",
            }]})
        if req.method == "GET" and p.endswith("/me/messages/SENT-SIG-001-MSG"):
            return httpx2.Response(200, json={
                "id": "SENT-SIG-001-MSG",
                "subject": "Proposta Choice",
                "from": {"emailAddress": {"address": "kaue.borges@choicetech.com.br", "name": "Kauê Borges"}},
                "body": {"contentType": "HTML", "content": sig_html},
                "hasAttachments": True,
            })
        if req.method == "GET" and p.endswith("/me/messages/SENT-SIG-001-MSG/attachments"):
            return httpx2.Response(200, json={"value": [{
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": "logo.png",
                "contentId": "logo-choice@live",
                "contentType": "image/png",
                "contentBytes": base64.b64encode(PNG_1).decode("ascii"),
                "isInline": True,
            }]})
        if req.method == "GET" and p.endswith("/me/messages"):
            return httpx2.Response(200, json={"value": [{
                "id": "MSG-IN-001-AAA",
                "conversationId": "CONV-001-AAA",
                "subject": "Cotação Sensores Indutivos",
                "from": {"emailAddress": {"name": "Carlos Silva", "address": "carlos@someh-teste.example"}},
                "toRecipients": [{"emailAddress": {"address": "kaue.borges@choicetech.com.br"}}],
                "receivedDateTime": "2026-12-15T11:30:00Z",
                "isRead": False,
                "hasAttachments": False,
                "bodyPreview": "Boa tarde Kauê, segue a cotação dos sensores M12.",
                "webLink": "https://outlook.office.com/mail/MSG-IN-001-AAA",
            }]})
        if req.method == "GET" and p.endswith("/me/contacts"):
            if "$filter" in params:
                return httpx2.Response(200, json={"value": []})  # força fallback por sobrenome/empresa
            return httpx2.Response(200, json={"value": [{
                "id": "CONT-001-SILVA",
                "displayName": "Carlos Silva",
                "givenName": "Carlos",
                "surname": "Silva",
                "companyName": "SOMEH Máquinas",
                "jobTitle": "Vendas",
                "emailAddresses": [{"address": "carlos@someh-teste.example"}],
                "mobilePhone": "+55 11 98888-7777",
                "businessPhones": [],
            }]})
        if req.method == "GET" and p.endswith("/me/calendarView"):
            return httpx2.Response(200, json={"value": [{
                "id": "EVT-EXIST-001",
                "subject": "Alinhamento Semanal",
                "start": {"dateTime": "2026-12-16T10:00:00", "timeZone": "E. South America Standard Time"},
                "end": {"dateTime": "2026-12-16T11:00:00", "timeZone": "E. South America Standard Time"},
                "location": {"displayName": "Teams"},
                "organizer": {"emailAddress": {"name": "Kauê Borges", "address": "kaue.borges@choicetech.com.br"}},
                "attendees": [],
                "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/weekly"},
                "webLink": "https://outlook.office.com/cal/EVT-EXIST-001",
            }]})
        if req.method == "POST" and p.endswith("/me/calendar/getSchedule"):
            body = json.loads(req.content.decode())
            return httpx2.Response(200, json={"value": [{"scheduleId": e, "availabilityView": "0" * 64} for e in body.get("schedules", [])]})
        if req.method == "POST" and p.endswith("/me/events"):
            body = json.loads(req.content.decode())
            state["events_created"].append(body)
            return httpx2.Response(201, json={
                "id": "EVT-LIVE-CREATED-001",
                "subject": body["subject"],
                "start": body["start"],
                "end": body["end"],
                "location": body.get("location") or {},
                "attendees": body.get("attendees") or [],
                "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/live-001"},
                "webLink": "https://outlook.office.com/cal/EVT-LIVE-CREATED-001",
            })
        if req.method == "POST" and p.endswith("/cancel"):
            state["events_cancelled"].append(p)
            return httpx2.Response(202)
        if req.method == "POST" and p.endswith("/me/sendMail"):
            state["sent_mail"].append(json.loads(req.content.decode()))
            return httpx2.Response(202)
        return httpx2.Response(404, json={"error": {"code": "NotFound", "message": p}})

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_auth] = lambda: SimpleNamespace(user=user, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))

    def db_session():
        with Session(engine_, expire_on_commit=False) as s:
            yield s

    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[get_settings] = lambda: settings

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(graph_handler)
    transcript = []
    try:
        with TestClient(app) as client:
            start = client.get("/api/v1/intelligence/microsoft/connect", follow_redirects=False)
            q = parse_qs(urlsplit(start.headers["location"]).query)
            cb = client.get("/api/v1/intelligence/microsoft/callback", params={"code": "live", "state": q["state"][0]}, follow_redirects=False)
            assert cb.headers["location"] == "/intelligence?microsoft=conectado"

            conv_id = client.post("/api/v1/intelligence/conversations", headers=H).json()["id"]

            def send_turn(label: str, prompt: str):
                resp = client.post(f"/api/v1/intelligence/conversations/{conv_id}/messages", headers=H, json={"text": prompt})
                assert resp.status_code == 200, resp.text
                evs = sse(resp)
                text = "".join(d.get("delta", "") for k, d in evs if k == "text")
                cards = actions_of(evs)
                done = next((d for k, d in evs if k == "done"), {})
                errs = [d for k, d in evs if k == "error"]
                assert not errs, f"Erro no turno {label}: {errs}"
                transcript.append({"turno": label, "pergunta": prompt, "resposta": text, "cards": [c["tool"] for c in cards], "cost_usd": done.get("cost_usd")})
                return text, cards

            # 1) Identificação da conta Microsoft
            t1, _ = send_turn("1_conta", "Qual conta Microsoft está conectada agora, qual o e-mail, se é pessoal ou corporativa e quais integrações tenho liberadas?")
            assert "kaue.borges@choicetech.com.br" in t1.lower()
            assert "corporativ" in t1.lower()

            # 2) Consulta de e-mails
            t2, _ = send_turn("2_emails", "Liste meus e-mails mais recentes recebidos no Outlook.")
            assert "sensores" in t2.lower() or "carlos" in t2.lower()

            # 3) Consulta de contatos (pelo sobrenome/empresa)
            t3, _ = send_turn("3_contatos", "Procure nos meus contatos do Outlook o contato do Silva da SOMEH e me informe o e-mail dele.")
            assert "carlos@someh-teste.example" in t3.lower()
            assert "não tenho acesso" not in t3.lower()

            # 4) Consulta de calendário + dia da semana
            t4, _ = send_turn("4_calendario", "Quais compromissos tenho no meu calendário esta semana? E em qual dia da semana cai 21/12/2026?")
            assert "alinhamento semanal" in t4.lower()
            assert "segunda" in t4.lower()

            # 5) Importação de assinatura + confirmação
            t5, cards5 = send_turn("5_assinatura", "Consulte meus Itens Enviados no Outlook, extraia a assinatura HTML com logotipo do e-mail 'Proposta Choice' e já prepare a importação para salvar com o nome 'Choice Oficial'.")
            if not any(c["tool"] == "outlook_salvar_assinatura" for c in cards5):
                t5b, cards5b = send_turn("5b_assinatura", "Pode confirmar e preparar o salvamento dessa assinatura extraída agora com o nome 'Choice Oficial'.")
                cards5.extend(cards5b)
            sig_card = next(c for c in cards5 if c["tool"] == "outlook_salvar_assinatura")
            assert client.post(f"/api/v1/intelligence/actions/{sig_card['id']}/confirm", headers=H).json()["status"] == "confirmada"

            # 6) Envio de e-mail + confirmação
            t6, cards6 = send_turn("6_enviar_email", "Envie um e-mail para carlos@someh-teste.example com assunto 'Retorno Cotação' dizendo apenas: Recebemos a cotação, obrigado.")
            mail_card = next(c for c in cards6 if c["tool"] == "outlook_enviar_email")
            assert client.post(f"/api/v1/intelligence/actions/{mail_card['id']}/confirm", headers=H).json()["status"] == "confirmada"
            assert len(state["sent_mail"]) == 1

            # 7) Agendamento de reunião + confirmação
            t7, cards7 = send_turn("7_agendar", "Agende uma reunião comigo chamada 'Alinhamento Choice Live' para o dia 22/12/2026 das 14:00 às 15:00, sincronizando com o Outlook e gerando link do Teams.")
            if not any(c["tool"] == "agendar_reuniao" for c in cards7):
                _, cards7b = send_turn("7b_agendar", "Pode preparar agora o agendamento dessa reunião para 22/12/2026 das 14:00 às 15:00 para eu confirmar no cartão.")
                cards7.extend(cards7b)
            meet_card = next(c for c in cards7 if c["tool"] == "agendar_reuniao")
            assert client.post(f"/api/v1/intelligence/actions/{meet_card['id']}/confirm", headers=H).json()["status"] == "confirmada"
            assert len(state["events_created"]) == 1

            # 8) Cancelamento da reunião + confirmação
            t8, cards8 = send_turn("8_cancelar", "Agora cancele aquela reunião 'Alinhamento Choice Live' que acabamos de agendar.")
            if not any(c["tool"] == "remarcar_ou_cancelar_reuniao" for c in cards8):
                _, cards8b = send_turn("8b_cancelar", "Pode preparar agora o cancelamento dessa reunião no cartão para eu confirmar.")
                cards8.extend(cards8b)
            canc_card = next(c for c in cards8 if c["tool"] == "remarcar_ou_cancelar_reuniao")
            assert client.post(f"/api/v1/intelligence/actions/{canc_card['id']}/confirm", headers=H).json()["status"] == "confirmada"
            assert len(state["events_cancelled"]) == 1

            # 9) Verificação final de consistência e histórico
            t9, _ = send_turn("9_historico", "Agora resuma exatamente todas as ações confirmadas e executadas nesta conversa até aqui, os serviços utilizados em cada uma, e confirme se continuo tendo acesso ao Outlook, contatos e calendário.")
            low9 = t9.lower()
            assert "não tenho acesso" not in low9
            assert "não foi enviad" not in low9 and "não foi agendad" not in low9 and "não foi cancelad" not in low9
            assert "assinatura" in low9 and ("e-mail" in low9 or "email" in low9) and "reuni" in low9 and "cancel" in low9

            with Session(engine_) as db:
                confirmed = list(db.scalars(select(IntelligenceAction).where(IntelligenceAction.status == "confirmada")))
                assert {a.tool for a in confirmed} >= {
                    "outlook_salvar_assinatura",
                    "outlook_enviar_email",
                    "agendar_reuniao",
                    "remarcar_ou_cancelar_reuniao",
                }
                assert db.scalar(select(IntelligenceEmailSignature).where(IntelligenceEmailSignature.user_id == user.id)) is not None
    finally:
        microsoft.HTTP_TRANSPORT = None
        engine_.dispose()
        total_cost = sum(t.get("cost_usd") or 0 for t in transcript)
        print(f"\n=== LIVE HAIKU 5.5 TRANSCRIPT ({len(transcript)} turns, est_cost_usd={total_cost:.5f}) ===")
        for item in transcript:
            print(f"[{item['turno']}] cards={item['cards']} cost={item['cost_usd']}\n  R: {item['resposta'][:400]}")


@pytest.mark.skipif(not _has_live_haiku(), reason="Defina PRM_RUN_LIVE_HAIKU=1 e PRM_INTELLIGENCE_API_KEY para testar Haiku 5.5 real.")
def test_proactive_reply_detection_and_continuity_with_live_haiku_5_5(tmp_path, monkeypatch):
    """Cenário completo de proatividade com Claude Haiku 5.5 real (PRM fechado → detecção → continuidade → resposta com assinatura)."""
    from datetime import datetime, timezone
    import conftest as root_conftest
    from app.models.intelligence import IntelligenceEvent
    from app.services.intelligence import proactive, signatures

    allowed_ips = {info[4][0] for info in socket.getaddrinfo("api.anthropic.com", 443, type=socket.SOCK_STREAM)}

    def _allow_anthropic(real):
        def _connect(sock, address):
            if root_conftest._is_local(address) or (isinstance(address, tuple) and str(address[0]) in allowed_ips):
                return real(sock, address)
            raise RuntimeError(f"Conexão de rede real bloqueada nos testes: {address!r}")
        return _connect

    monkeypatch.setattr(socket.socket, "connect", _allow_anthropic(root_conftest._real_connect))
    monkeypatch.setattr(socket.socket, "connect_ex", _allow_anthropic(root_conftest._real_connect_ex))

    engine_ = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    tables = [Organization.__table__, User.__table__, *MEETING_TABLES, *(m.__table__ for m in (*SUPPLIER_MODELS, *INTELLIGENCE_MODELS))]
    Organization.metadata.create_all(engine_, tables=tables)

    with Session(engine_, expire_on_commit=False) as db:
        org = Organization(name="Grupo Choice")
        db.add(org)
        db.flush()
        user = User(organization_id=org.id, name="Kauê Borges", email="kaue.borges@choicetech.com.br", password_hash="x", role="desenvolvedor", active=True)
        db.add(user)
        db.commit()

    api_key = os.environ.get("PRM_INTELLIGENCE_API_KEY") or os.environ.get("ANTHROPIC_API_KEY") or ""
    settings = Settings(
        _env_file=None,
        intelligence_enabled=True,
        intelligence_api_key=api_key,
        intelligence_model="claude-haiku-5-5",
        intelligence_fallbacks=False,
        intelligence_automation_enabled=False,
        intelligence_proactive_enabled=True,
        intelligence_proactive_ai_enabled=True,
        intelligence_storage_dir=str(tmp_path / "intel"),
        intelligence_ms_client_id="894bbc97-c5a6-4979-9937-24428450d373",
        intelligence_ms_tenant="common",
        intelligence_ms_redirect_uri="http://localhost:8002/api/v1/intelligence/microsoft/callback",
        intelligence_token_key=base64.urlsafe_b64encode(b"k" * 32).decode("ascii"),
    )

    state = {"drafts_patched": [], "sent_drafts": []}

    def graph(req: httpx2.Request):
        url = str(req.url)
        p = req.url.path
        if "oauth2/v2.0/token" in url:
            return httpx2.Response(200, json={
                "access_token": "AT-PRO-LIVE", "refresh_token": "RT-PRO-LIVE", "expires_in": 3600,
                "scope": settings.intelligence_ms_scopes,
                "id_token": _jwt({"preferred_username": "kaue.borges@choicetech.com.br", "name": "Kauê Borges", "tid": "51751dcb-745e-4454-b778-703c2134994e"}),
            })
        if "/sentitems/messages/delta" in url:
            return httpx2.Response(200, json={
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/sentitems/messages/delta?$deltatoken=S_LIVE",
                "value": [{
                    "id": "SENT-LUIZ-LIVE-1", "conversationId": "CONV-LUIZ-LIVE",
                    "internetMessageId": "<luiz-live-1@choicetech.com.br>",
                    "subject": "Pedido de aumento salarial",
                    "from": {"emailAddress": {"address": "kaue.borges@choicetech.com.br", "name": "Kauê Borges"}},
                    "toRecipients": [{"emailAddress": {"address": "luiz@choicetech.com.br", "name": "Luiz"}}],
                    "sentDateTime": "2026-12-15T11:00:00Z",
                }],
            })
        if "/inbox/messages/delta" in url:
            return httpx2.Response(200, json={
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=I_LIVE",
                "value": [{
                    "id": "MSG-LUIZ-REPLY-LIVE-1", "conversationId": "CONV-LUIZ-LIVE",
                    "subject": "Re: Pedido de aumento salarial",
                    "from": {"emailAddress": {"address": "luiz@choicetech.com.br", "name": "Luiz"}},
                    "toRecipients": [{"emailAddress": {"address": "kaue.borges@choicetech.com.br"}}],
                    "receivedDateTime": "2026-12-15T14:00:00Z",
                    "bodyPreview": "Estou de férias e retorno em 2027.",
                    "body": {"contentType": "Text", "content": "Olá Kauê, estou de férias e retorno em janeiro de 2027."},
                }],
            })
        if req.method == "GET" and p.endswith("/me/messages/MSG-LUIZ-REPLY-LIVE-1"):
            return httpx2.Response(200, json={
                "id": "MSG-LUIZ-REPLY-LIVE-1", "conversationId": "CONV-LUIZ-LIVE",
                "subject": "Re: Pedido de aumento salarial",
                "from": {"emailAddress": {"address": "luiz@choicetech.com.br", "name": "Luiz"}},
                "toRecipients": [{"emailAddress": {"address": "kaue.borges@choicetech.com.br"}}],
                "body": {"contentType": "Text", "content": "Olá Kauê, estou de férias e retorno em janeiro de 2027."},
                "bodyPreview": "Estou de férias e retorno em 2027.",
            })
        if req.method == "POST" and p.endswith("/createReply"):
            return httpx2.Response(201, json={"id": "DRAFT-LUIZ-1", "body": {"contentType": "HTML", "content": "<html><body><div id='divRplyFwdMsg'>Original Luiz</div></body></html>"}})
        if req.method == "POST" and p.endswith("/attachments"):
            return httpx2.Response(201, json={"id": "ATT-LIVE"})
        if req.method == "PATCH" and p.endswith("/me/messages/DRAFT-LUIZ-1"):
            state["drafts_patched"].append(json.loads(req.content.decode()))
            return httpx2.Response(200, json={})
        if req.method == "POST" and p.endswith("/me/messages/DRAFT-LUIZ-1/send"):
            state["sent_drafts"].append("DRAFT-LUIZ-1")
            return httpx2.Response(202)
        return httpx2.Response(200, json={"value": []})

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_auth] = lambda: SimpleNamespace(user=user, login_session=SimpleNamespace(csrf_hash=hash_secret("csrf")))

    def db_session():
        with Session(engine_, expire_on_commit=False) as s:
            yield s

    app.dependency_overrides[get_db_session] = db_session
    app.dependency_overrides[get_settings] = lambda: settings

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(graph)
    try:
        with TestClient(app) as client:
            start = client.get("/api/v1/intelligence/microsoft/connect", follow_redirects=False)
            q = parse_qs(urlsplit(start.headers["location"]).query)
            client.get("/api/v1/intelligence/microsoft/callback", params={"code": "live", "state": q["state"][0]}, follow_redirects=False)

            with Session(engine_) as db:
                signatures.save_signature(
                    db, user, name="Choice",
                    html_body='<p><img src="cid:logo@live" alt="Logo"><br><b>Kauê Borges</b></p>',
                    assets=[{"content_id": "logo@live", "name": "logo.png", "content_type": "image/png", "content_base64": base64.b64encode(PNG_1).decode("ascii")}],
                    account_email="kaue.borges@choicetech.com.br",
                )
                # PRM fechado: ciclo proativo detecta resposta do Luiz, enriquece com Haiku 5.5 e inicia conversa espontânea
                stats = proactive.run_cycle(db, settings, now=datetime(2026, 12, 15, 14, 15, tzinfo=timezone.utc), check_outlook=True)
                assert stats["created"] >= 1
                ev = db.scalar(select(IntelligenceEvent).where(IntelligenceEvent.source_id == "MSG-LUIZ-REPLY-LIVE-1"))
                assert ev is not None and ev.conversation_id is not None
                assert ev.is_confidential is True and ev.ai_enriched is True
                conv_id = str(ev.conversation_id)
                print(f"\n=== PROACTIVE HAIKU OPENING ===\n{ev.message}")

            # Funcionário abre a notificação e responde sem repetir nome, e-mail ou assunto
            r = client.post(
                f"/api/v1/intelligence/conversations/{conv_id}/messages",
                headers=H,
                json={"text": "Responde agradecendo e avisando que falamos quando ele retornar em 2027."},
            )
            assert r.status_code == 200
            evs = sse(r)
            reply_text = "".join(d.get("delta", "") for k, d in evs if k == "text")
            cards = actions_of(evs)
            print(f"\n=== HAIKU CONTINUITY REPLY ===\n{reply_text}\ncards={[c['tool'] for c in cards]}")
            rep_card = next(c for c in cards if c["tool"] == "outlook_responder_email")
            assert rep_card["result"]["preview"]["has_signature"] is True
            assert client.post(f"/api/v1/intelligence/actions/{rep_card['id']}/confirm", headers=H).json()["status"] == "confirmada"
            assert state["sent_drafts"] == ["DRAFT-LUIZ-1"]
            assert "Kauê Borges" in state["drafts_patched"][0]["body"]["content"]
    finally:
        microsoft.HTTP_TRANSPORT = None
        engine_.dispose()
