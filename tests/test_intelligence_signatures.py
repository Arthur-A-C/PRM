"""Testes completos das assinaturas Outlook (Mail.ReadWrite, renovação, 5 fluxos HTML+CID, sem degradação silenciosa e atualização confirmada)."""
import base64
import json
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from sqlalchemy import select

from app.config import Settings
from app.models.intelligence import (
    IntelligenceEmailSignature,
    IntelligenceEmailSignatureAsset,
    IntelligenceExternalAccount,
)
from app.services.intelligence import microsoft, signatures
from test_intelligence import FakeProvider, H, TurnResult, actions_of, ask, call, sse, tools_turn, world  # noqa: F401
from test_intelligence_fase1b import _connect, _jwt, _reset_transport, ms_settings, settings_with  # noqa: F401

PNG_1 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
GIF_1 = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _connect_with_scopes(w, monkeypatch, scope_str: str, *, reauth: bool = False):
    calls = []

    def entra(request):
        calls.append(dict(parse_qs(request.content.decode())))
        return httpx2.Response(200, json={
            "access_token": "AT-" + uuid.uuid4().hex,
            "refresh_token": "rt-" + uuid.uuid4().hex,
            "expires_in": 3600,
            "scope": scope_str,
            "id_token": _jwt({"preferred_username": "kaue.teste@outlook.com", "name": "Kaue Teste", "tid": microsoft.PERSONAL_TENANT}),
        })

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(entra)
    url = "/api/v1/intelligence/microsoft/connect" + ("?reauth=1" if reauth else "")
    start = w.client.get(url, follow_redirects=False)
    assert start.status_code == 303
    query = parse_qs(urlsplit(start.headers["location"]).query)
    cb = w.client.get("/api/v1/intelligence/microsoft/callback", params={"code": "c0de", "state": query["state"][0]}, follow_redirects=False)
    assert cb.headers["location"] == "/intelligence?microsoft=conectado"
    return query, calls


def test_mail_readwrite_scope_detection_refresh_and_reauth_renewal(world, monkeypatch):
    w = world
    assert "Mail.ReadWrite" in Settings(_env_file=None).intelligence_ms_scopes
    ms_settings(w)

    # Conta já conectada antes da mudança (sem Mail.ReadWrite)
    q1, _ = _connect_with_scopes(w, monkeypatch, "User.Read Mail.Read Mail.Send Calendars.ReadWrite Contacts.ReadWrite")
    assert "Mail.ReadWrite" in q1["scope"][0]
    assert q1["prompt"] == ["select_account"]

    st = w.client.get("/api/v1/intelligence/microsoft/status").json()
    assert st["connected"] is True
    assert st["needs_reauth"] is True and st["missing_scopes"] == ["Mail.ReadWrite"]

    # Refresh de uma conta antiga usa os escopos já concedidos nela (não quebra enquanto usuário não renova)
    refresh_calls = []

    def refresh_handler(req):
        refresh_calls.append(dict(parse_qs(req.content.decode())))
        return httpx2.Response(200, json={"access_token": "AT-NEW", "refresh_token": "RT-NEW", "expires_in": 3600,
                                          "scope": "User.Read Mail.Read Mail.Send Calendars.ReadWrite Contacts.ReadWrite"})

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(refresh_handler)
    with w.session() as db:
        tok = microsoft.access_token(db, w.state.settings, w.manager, force_refresh=True)
        assert tok == "AT-NEW"
    assert "Mail.ReadWrite" not in refresh_calls[0]["scope"][0]

    # Funcionário clica em Atualizar permissões (?reauth=1): força prompt=consent e grava Mail.ReadWrite sem perder a conta
    q2, _ = _connect_with_scopes(w, monkeypatch, "User.Read Mail.Read Mail.ReadWrite Mail.Send Calendars.ReadWrite Contacts.ReadWrite", reauth=True)
    assert q2["prompt"] == ["consent"] and "Mail.ReadWrite" in q2["scope"][0]
    st2 = w.client.get("/api/v1/intelligence/microsoft/status").json()
    assert st2["connected"] is True and st2["needs_reauth"] is False and st2["missing_scopes"] == []


def test_import_plain_text_and_manual_html_with_xss_and_external_img_blocked(world, monkeypatch):
    w = world
    ms_settings(w)
    _connect_with_scopes(w, monkeypatch, "User.Read Mail.Read Mail.ReadWrite Mail.Send Calendars.ReadWrite Contacts.ReadWrite")

    plain_sent = (
        "Bom dia,\n\nSegue a proposta solicitada.\n\n"
        "-- \n"
        "Kauê Borges\nEngenharia · ChoiceTech\nTel: (11) 4002-8922\nkaue.borges@choicetech.com.br\n"
        "\n-----Mensagem Original-----\nDe: Fornecedor <vendas@fornecedor.com>\nAssinatura de terceiros\nTel: (11) 9999-0000"
    )
    ext_plain = signatures.extract_signature_from_message(
        plain_sent, "Text", [], user_email="kaue.borges@choicetech.com.br", user_name="Kauê Borges"
    )
    assert ext_plain["detectada"] is True
    assert "Kauê Borges" in ext_plain["texto"]
    assert "Segue a proposta" not in ext_plain["texto"]
    assert "Assinatura de terceiros" not in ext_plain["texto"]

    dirty_html = (
        '<div id="Signature" style="font-family:Calibri,Arial;color:#1b365d;background:url(http://evil/bg.png)">'
        '<script>alert(1)</script>'
        '<p onclick="steal()"><b>Kauê Borges</b> | <span style="color:#0f766e">Engenharia</span></p>'
        '<a href="https://choicetech.com.br" onmouseover="xss()">Site Choice</a> · '
        '<a href="javascript:alert(2)">Link malicioso</a> · '
        '<a href="mailto:kaue.borges@choicetech.com.br">E-mail</a> · '
        '<img src="https://tracker.evil/pixel.png" alt="tracker">'
        '</div>'
    )
    res = w.client.post("/api/v1/intelligence/signatures", headers=H, json={"nome": "Choice HTML", "html": dirty_html})
    assert res.status_code == 201
    saved = res.json()
    assert "alert(1)" not in saved["html"]
    assert "onclick" not in saved["html"] and "onmouseover" not in saved["html"]
    assert "javascript:" not in saved["html"]
    assert "tracker.evil" not in saved["html"]
    assert "url(" not in saved["html"]
    assert "font-family:Calibri,Arial" in saved["html"]
    assert "color:#1b365d" in saved["html"]
    assert 'href="https://choicetech.com.br"' in saved["html"]
    assert 'href="mailto:kaue.borges@choicetech.com.br"' in saved["html"]
    assert 'rel="noopener noreferrer"' in saved["html"]
    assert "default-src 'none'; img-src data:" in saved["html_doc"]


def test_import_and_confirmed_update_from_sent_items(world, monkeypatch):
    w = world
    ms_settings(w)
    _connect_with_scopes(w, monkeypatch, "User.Read Mail.Read Mail.ReadWrite Mail.Send Calendars.ReadWrite Contacts.ReadWrite")

    sent_v1 = """
    <html><body>
      <div><p>Olá João, segue atualização das máquinas.</p></div>
      <div id="Signature">
        <table cellpadding="4" cellspacing="0" style="font-family:Calibri,sans-serif;font-size:11pt;color:#1e293b">
          <tr>
            <td><img src="cid:logo-choice@01D" width="120" alt="Choice"></td>
            <td>
              <b>Kauê Borges</b><br>
              <span style="color:#0284c7">Engenharia &amp; Desenvolvimento</span><br>
              <a href="https://choicetech.com.br">choicetech.com.br</a> ·
              <a href="tel:+551140028922">+55 11 4002-8922</a><br>
              <img src="cid:icon-li@01D" width="16" alt="LinkedIn">
              <img src="cid:icon-wa@01D" width="16" alt="WhatsApp">
            </td>
          </tr>
        </table>
      </div>
      <div id="divRplyFwdMsg">
        <hr><b>De:</b> Fornecedor <vendas@someh.com>
        <div class="gmail_signature"><p>Assinatura de terceiros</p><img src="cid:terceiro@999"></div>
      </div>
    </body></html>
    """
    sent_v2 = sent_v1.replace("Engenharia &amp; Desenvolvimento", "Diretoria de Engenharia")
    atts_v1 = [
        {"@odata.type": "#microsoft.graph.fileAttachment", "name": "logo.png", "contentId": "<logo-choice@01D>", "contentType": "image/png", "contentBytes": _b64(PNG_1), "isInline": True},
        {"@odata.type": "#microsoft.graph.fileAttachment", "name": "li.gif", "contentId": "icon-li@01D", "contentType": "image/gif", "contentBytes": _b64(GIF_1), "isInline": True},
        {"@odata.type": "#microsoft.graph.fileAttachment", "name": "wa.png", "contentId": "icon-wa@01D", "contentType": "image/png", "contentBytes": _b64(PNG_1), "isInline": True},
        {"@odata.type": "#microsoft.graph.fileAttachment", "name": "terceiro.png", "contentId": "terceiro@999", "contentType": "image/png", "contentBytes": _b64(PNG_1), "isInline": True},
        {"@odata.type": "#microsoft.graph.fileAttachment", "name": "proposta.pdf", "contentId": "", "contentType": "application/pdf", "contentBytes": _b64(b"%PDF-1.4\n"), "isInline": False},
    ]

    state = {"msg": sent_v1, "msg_id": "MSG-SENT-123456"}

    def handler(req: httpx2.Request):
        p = req.url.path
        if p.endswith("/sentitems/messages"):
            return httpx2.Response(200, json={"value": [{"id": state["msg_id"], "subject": "Proposta SOMEH", "toRecipients": [{"emailAddress": {"address": "joao@someh.com"}}], "sentDateTime": "2026-12-15T10:00:00Z", "hasAttachments": True, "bodyPreview": "Olá João..."}]})
        if p.endswith(f"/messages/{state['msg_id']}"):
            return httpx2.Response(200, json={"id": state["msg_id"], "subject": "Proposta SOMEH", "body": {"contentType": "HTML", "content": state["msg"]}, "hasAttachments": True})
        if p.endswith(f"/messages/{state['msg_id']}/attachments"):
            return httpx2.Response(200, json={"value": atts_v1})
        return httpx2.Response(404, json={})

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(handler)
    _, events = ask(
        w,
        "Importa minha assinatura do Outlook.",
        tools_turn(call("outlook_listar_enviados")),
        tools_turn(call("outlook_extrair_assinatura", email_id="MSG-SENT-123456")),
        tools_turn(call("outlook_salvar_assinatura", nome="Choice Padrão", empresa="Choice", email_origem_id="MSG-SENT-123456")),
        TurnResult("Prévia da assinatura pronta para confirmar.", [], "end_turn"),
    )
    card = actions_of(events)[0]
    assert card["status"] == "aguardando_confirmacao" and card["result"]["preview"]["inline_count"] == 3
    with w.session() as db:
        assert db.scalar(select(IntelligenceEmailSignature)) is None

    confirmed = w.client.post(f"/api/v1/intelligence/actions/{card['id']}/confirm", headers=H).json()
    assert confirmed["status"] == "confirmada" and len(confirmed["result"]["imagens_inline"]) == 3
    saved_sig_id = confirmed["result"]["id"]

    # Mesmo e-mail enviado -> sem atualização disponível
    no_upd = w.client.post("/api/v1/intelligence/signatures/check-update", headers=H, json={}).json()
    assert no_upd["atualizacao_disponivel"] is False

    # Novo e-mail enviado com cargo alterado no Outlook -> detecta atualização, mas NÃO altera o banco sem confirmação
    state["msg"] = sent_v2
    state["msg_id"] = "MSG-SENT-789012"
    _, ev_upd = ask(
        w,
        "Verifica se mudei minha assinatura no Outlook e atualiza.",
        tools_turn(call("outlook_verificar_atualizacao_assinatura")),
        tools_turn(call("outlook_salvar_assinatura", assinatura_id=saved_sig_id, nome="Choice Padrão", empresa="Choice", email_origem_id="MSG-SENT-789012")),
        TurnResult("Encontrei nova assinatura; confirme para atualizar.", [], "end_turn"),
    )
    res_check = w.state.provider.log["results"][0][0][1]
    assert res_check["atualizacao_disponivel"] is True
    assert "Diretoria de Engenharia" in res_check["diferencas"]["texto_depois"]
    # Ainda não alterou no banco antes do Confirmar!
    with w.session() as db:
        assert "Diretoria de Engenharia" not in db.get(IntelligenceEmailSignature, uuid.UUID(saved_sig_id)).text_body
    upd_card = actions_of(ev_upd)[0]
    assert w.client.post(f"/api/v1/intelligence/actions/{upd_card['id']}/confirm", headers=H).json()["status"] == "confirmada"
    with w.session() as db:
        assert "Diretoria de Engenharia" in db.get(IntelligenceEmailSignature, uuid.UUID(saved_sig_id)).text_body


def test_all_five_email_flows_preserve_html_cid_and_attachments(world, monkeypatch, tmp_path):
    w = world
    ms_settings(w)
    _connect_with_scopes(w, monkeypatch, "User.Read Mail.Read Mail.ReadWrite Mail.Send Calendars.ReadWrite Contacts.ReadWrite")
    w.state.settings = w.state.settings.model_copy(update={"intelligence_storage_dir": str(tmp_path)})

    w.client.post("/api/v1/intelligence/signatures", headers=H, json={
        "nome": "Choice Engenharia",
        "empresa": "Choice",
        "conta_email": "kaue.teste@outlook.com",
        "html": (
            '<table style="font-family:Calibri,Arial;color:#0f172a"><tr>'
            '<td><img src="cid:logo-choice@01" width="90" alt="Choice"></td>'
            '<td><b>Kauê Borges</b><br>Engenharia<br><a href="https://choicetech.com.br">choicetech.com.br</a></td>'
            '</tr></table>'
        ),
        "assets": [{"content_id": "logo-choice@01", "name": "choice-logo.png", "content_type": "image/png", "content_base64": _b64(PNG_1)}],
        "usar_novos": True,
        "usar_respostas": True,
        "incluir_automaticamente": True,
    })

    conv = w.client.post("/api/v1/intelligence/conversations", headers=H).json()["id"]
    normal_file = w.client.post(f"/api/v1/intelligence/conversations/{conv}/files", headers=H,
                                files={"file": ("cotacao.txt", b"Tabela de precos")}).json()

    graph_calls = []

    def handler(req: httpx2.Request):
        body = json.loads(req.content.decode()) if req.content else {}
        graph_calls.append((req.method, req.url.path, body))
        p = req.url.path
        if req.method == "GET" and p.endswith("/messages/MSG-IN-999999"):
            return httpx2.Response(200, json={"id": "MSG-IN-999999", "subject": "Cotação M12", "hasAttachments": True,
                                              "from": {"emailAddress": {"name": "Ana", "address": "ana@bea.com"}},
                                              "toRecipients": [{"emailAddress": {"address": "kaue.teste@outlook.com"}}]})
        if req.method == "GET" and p.endswith("/messages/MSG-IN-999999/attachments"):
            return httpx2.Response(200, json={"value": [{"name": "especificacao.pdf", "isInline": False}]})
        if req.method == "POST" and p.endswith("/me/sendMail"):
            return httpx2.Response(202)
        if req.method == "POST" and p.endswith(("/createReply", "/createReplyAll", "/createForward")):
            kind = p.split("/")[-1]
            return httpx2.Response(201, json={"id": f"DRAFT-{kind}-111111", "body": {"contentType": "HTML", "content": "<html><body><div id='divRplyFwdMsg'>Original de Ana</div></body></html>"}})
        if req.method == "POST" and p.endswith("/attachments"):
            return httpx2.Response(201, json={"id": "ATT-1"})
        if req.method == "PATCH" and "/messages/DRAFT-" in p:
            return httpx2.Response(200, json={})
        if req.method == "POST" and p.endswith("/send"):
            return httpx2.Response(202)
        return httpx2.Response(404, json={})

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(handler)

    # 1 + 5) Novo e-mail + anexo normal + logo inline + dedup de assinatura em texto
    w.state.provider = FakeProvider([
        tools_turn(call("outlook_enviar_email", para=["ana@bea.com"], assunto="Cotação Sensores",
                        corpo="Olá Ana,\n\nSegue cotação em anexo.\n\nKauê Borges\nEngenharia\nchoicetech.com.br",
                        anexos_ids=[normal_file["id"]])),
        TurnResult("Confirme o envio.", [], "end_turn"),
    ])
    ev_send = sse(w.client.post(f"/api/v1/intelligence/conversations/{conv}/messages", headers=H,
                                json={"text": "Envia cotação para Ana por e-mail", "file_ids": [normal_file["id"]]}))
    send_card = actions_of(ev_send)[0]
    assert send_card["result"]["preview"]["html_doc"].count("Kauê Borges") == 1
    assert w.client.post(f"/api/v1/intelligence/actions/{send_card['id']}/confirm", headers=H).json()["status"] == "confirmada"
    sent_payload = next(c[2] for c in graph_calls if c[1].endswith("/me/sendMail"))["message"]
    assert sent_payload["body"]["contentType"] == "HTML" and sent_payload["body"]["content"].count('data-prm-signature="1"') == 1
    assert any(a["isInline"] is False and a["name"] == "cotacao.txt" for a in sent_payload["attachments"])
    assert any(a["isInline"] is True and a["contentId"] == "logo-choice@01" for a in sent_payload["attachments"])

    # 2) Resposta individual com logo inline via createReply
    _, ev_rep = ask(w, "Responde a Ana", tools_turn(call("outlook_responder_email", email_id="MSG-IN-999999", corpo="Confirmado.")),
                    TurnResult("Confirme.", [], "end_turn"))
    assert w.client.post(f"/api/v1/intelligence/actions/{actions_of(ev_rep)[0]['id']}/confirm", headers=H).json()["status"] == "confirmada"
    assert any(c[1].endswith("/DRAFT-createReply-111111/attachments") and c[2]["isInline"] is True for c in graph_calls)
    patch_rep = next(c[2] for c in graph_calls if c[0] == "PATCH" and "/DRAFT-createReply-111111" in c[1])["body"]
    assert 'src="cid:logo-choice@01"' in patch_rep["content"] and "Original de Ana" in patch_rep["content"]

    # 3) Responder a todos com logo inline via createReplyAll
    _, ev_rep_all = ask(w, "Responde a todos", tools_turn(call("outlook_responder_email", email_id="MSG-IN-999999", corpo="Confirmado a todos.", responder_todos=True)),
                        TurnResult("Confirme.", [], "end_turn"))
    assert w.client.post(f"/api/v1/intelligence/actions/{actions_of(ev_rep_all)[0]['id']}/confirm", headers=H).json()["status"] == "confirmada"
    assert any(c[1].endswith("/DRAFT-createReplyAll-111111/send") for c in graph_calls)

    # 4 + 5) Encaminhamento preservando anexos originais + anexo adicional + CC + logo inline via createForward
    w.state.provider = FakeProvider([
        tools_turn(call(
            "outlook_encaminhar_email", email_id="MSG-IN-999999", para=["djerke@choicetech.com.br"], cc=["garratini@choicetech.com.br"],
            comentario="Por favor revisar.", anexos_ids=[normal_file["id"]],
        )),
        TurnResult("Confirme o encaminhamento.", [], "end_turn"),
    ])
    ev_fwd = sse(w.client.post(f"/api/v1/intelligence/conversations/{conv}/messages", headers=H,
                               json={"text": "Encaminha para o Djerke"}))
    fwd_card = actions_of(ev_fwd)[0]
    assert fwd_card["result"]["preview"]["subject"] == "Fwd: Cotação M12"
    assert "especificacao.pdf" in fwd_card["result"]["preview"]["attachments"]
    assert "cotacao.txt" in fwd_card["result"]["preview"]["attachments"]
    assert w.client.post(f"/api/v1/intelligence/actions/{fwd_card['id']}/confirm", headers=H).json()["status"] == "confirmada"
    fwd_atts = [c[2] for c in graph_calls if c[1].endswith("/DRAFT-createForward-111111/attachments")]
    assert any(a["isInline"] is True and a["contentId"] == "logo-choice@01" for a in fwd_atts)
    assert any(a["isInline"] is False and a["name"] == "cotacao.txt" for a in fwd_atts)
    fwd_patch = next(c[2] for c in graph_calls if c[0] == "PATCH" and "/DRAFT-createForward-111111" in c[1])
    assert fwd_patch["toRecipients"][0]["emailAddress"]["address"] == "djerke@choicetech.com.br"
    assert fwd_patch["ccRecipients"][0]["emailAddress"]["address"] == "garratini@choicetech.com.br"
    assert 'src="cid:logo-choice@01"' in fwd_patch["body"]["content"] and "Original de Ana" in fwd_patch["body"]["content"]
    assert any(c[1].endswith("/DRAFT-createForward-111111/send") for c in graph_calls)


def test_no_silent_degradation_and_employee_isolation(world, monkeypatch):
    w = world
    ms_settings(w)
    # Conecta SEM Mail.ReadWrite
    _connect_with_scopes(w, monkeypatch, "User.Read Mail.Read Mail.Send Calendars.ReadWrite Contacts.ReadWrite")

    s_choice = w.client.post("/api/v1/intelligence/signatures", headers=H, json={
        "nome": "Choice", "empresa": "Choice",
        "html": '<table style="color:#111"><tr><td><img src="cid:logo@1" alt="Choice"></td><td>Assinatura Choice</td></tr></table>',
        "assets": [{"content_id": "logo@1", "name": "logo.png", "content_type": "image/png", "content_base64": _b64(PNG_1)}],
    }).json()

    calls = []

    def handler(req: httpx2.Request):
        calls.append((req.method, req.url.path))
        if req.method == "GET" and req.url.path.endswith("/messages/MSG-IN-888888"):
            return httpx2.Response(200, json={"id": "MSG-IN-888888", "subject": "Cotação", "from": {"emailAddress": {"address": "a@b.com"}}, "toRecipients": []})
        if req.url.path.endswith("/createReply"):
            return httpx2.Response(403, json={"error": {"code": "ErrorAccessDenied", "message": "Access denied"}})
        if req.url.path.endswith(("/reply", "/replyAll", "/forward")):
            pytest.fail("Nunca pode fazer fallback silencioso enviando sem a imagem aprovada!")
        return httpx2.Response(200, json={})

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(handler)

    # Sem Mail.ReadWrite: resposta/encaminhamento com imagem inline É RECUSADO antes do envio (zero envio silencioso sem logo!)
    _, ev_blk = ask(w, "Responde a Cotação", tools_turn(call("outlook_responder_email", email_id="MSG-IN-888888", corpo="Ok.")),
                    TurnResult("Sem permissão Mail.ReadWrite.", [], "end_turn"))
    assert actions_of(ev_blk) == []
    assert "Mail.ReadWrite" in w.state.provider.log["results"][0][0][1]["erro"]

    _, ev_blk_fwd = ask(w, "Encaminha a Cotação", tools_turn(call("outlook_encaminhar_email", email_id="MSG-IN-888888", para=["x@y.com"])),
                        TurnResult("Sem permissão Mail.ReadWrite.", [], "end_turn"))
    assert actions_of(ev_blk_fwd) == []
    assert "Mail.ReadWrite" in w.state.provider.log["results"][0][0][1]["erro"]

    # Isolamento entre funcionários (seller não vê, edita ou remove)
    w.state.user = w.seller
    assert w.client.get("/api/v1/intelligence/signatures").json()["items"] == []
    assert w.client.patch(f"/api/v1/intelligence/signatures/{s_choice['id']}", headers=H, json={"nome": "Roubada"}).status_code == 404
    assert w.client.delete(f"/api/v1/intelligence/signatures/{s_choice['id']}", headers=H).status_code == 404

    # Fidelidade à prévia aprovada: se assinatura mudar entre prévia e Confirmar, o backend RECUSA enviar
    w.state.user = w.manager
    _, ev_send = ask(w, "Envia novo e-mail", tools_turn(call("outlook_enviar_email", para=["dest@x.com"], assunto="Oi", corpo="Bom dia.")),
                     TurnResult("Confirme.", [], "end_turn"))
    card_id = actions_of(ev_send)[0]["id"]
    w.client.patch(f"/api/v1/intelligence/signatures/{s_choice['id']}", headers=H, json={"html": "<p>Mudada depois da previa</p>"})
    res_confirm = w.client.post(f"/api/v1/intelligence/actions/{card_id}/confirm", headers=H).json()
    assert res_confirm["status"] == "falhou" and "alterados depois da prévia" in res_confirm["error"]
    assert not any(p.endswith("/sendMail") for _, p in calls)


def _connect_email(w, email: str, *, kind: str = "pessoal", reauth: bool = False):
    tid = microsoft.PERSONAL_TENANT if kind == "pessoal" else "51751dcb-745e-4454-b778-703c2134994e"

    def entra(request):
        return httpx2.Response(200, json={
            "access_token": "AT-" + uuid.uuid4().hex,
            "refresh_token": "RT-" + uuid.uuid4().hex,
            "expires_in": 3600,
            "scope": "User.Read offline_access Mail.Read Mail.ReadWrite Mail.Send Calendars.ReadWrite Contacts.ReadWrite",
            "id_token": _jwt({"preferred_username": email, "name": email.split("@")[0], "tid": tid}),
        })

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(entra)
    url = "/api/v1/intelligence/microsoft/connect" + ("?reauth=1" if reauth else "")
    start = w.client.get(url, follow_redirects=False)
    assert start.status_code == 303
    query = parse_qs(urlsplit(start.headers["location"]).query)
    cb = w.client.get("/api/v1/intelligence/microsoft/callback", params={"code": "c0de", "state": query["state"][0]}, follow_redirects=False)
    assert cb.headers["location"] == "/intelligence?microsoft=conectado"


def test_disconnect_with_fk_enforcement_preserves_signatures_conversations_and_memories(world, monkeypatch):
    """Reproduz o cenário do erro 500 no PostgreSQL (FK ativa) e garante desconexão limpa preservando dados."""
    from datetime import datetime, timezone
    from sqlalchemy import event, text
    from app.models.intelligence import IntelligenceConversation, IntelligenceMemory, IntelligenceMessage

    w = world
    if w.engine.dialect.name == "sqlite":
        @event.listens_for(w.engine, "connect")
        def _fk_on(dbapi_conn, _rec):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
        with w.engine.connect() as conn:
            conn.execute(text("PRAGMA foreign_keys=ON"))

    ms_settings(w)
    _connect_email(w, "kaue-hoinatz@hotmail.com", kind="pessoal")

    # Cria assinatura com imagem inline + segunda assinatura sem account_email explícito (vinculada por account_id)
    s1 = w.client.post("/api/v1/intelligence/signatures", headers=H, json={
        "nome": "Pessoal Outlook", "empresa": "Choice",
        "html": '<p>Kauê<br><img src="cid:logo@hotmail" alt="Logo"></p>',
        "assets": [{"content_id": "logo@hotmail", "name": "logo.png", "content_type": "image/png", "content_base64": _b64(PNG_1)}],
    })
    assert s1.status_code == 201, s1.text
    s2 = w.client.post("/api/v1/intelligence/signatures", headers=H, json={
        "nome": "Legada sem email", "html": "<p>Assinatura legada</p>",
    })
    assert s2.status_code == 201

    with w.session() as db:
        sig2 = db.get(IntelligenceEmailSignature, uuid.UUID(s2.json()["id"]))
        sig2.account_email = ""  # simula assinatura vinculada apenas por account_id
        conv = IntelligenceConversation(organization_id=w.org.id, user_id=w.manager.id, title="Conversa preservada")
        db.add(conv)
        db.flush()
        db.add(IntelligenceMessage(organization_id=w.org.id, conversation_id=conv.id, user_id=w.manager.id, seq=1, role="user", text="Manter este histórico"))
        db.add(IntelligenceMemory(organization_id=w.org.id, user_id=w.manager.id, category="preferencia", subject="SOMEH", content="Prioridade de acompanhamento"))
        db.commit()

    # Desconecta com FK enforcement ativado -> retorna 200 {"disconnected": True}
    resp = w.client.post("/api/v1/intelligence/microsoft/disconnect", headers=H)
    assert resp.status_code == 200 and resp.json() == {"disconnected": True}
    assert w.client.get("/api/v1/intelligence/microsoft/status").json()["connected"] is False

    # Segunda chamada é idempotente e não falha
    resp2 = w.client.post("/api/v1/intelligence/microsoft/disconnect", headers=H)
    assert resp2.status_code == 200 and resp2.json() == {"disconnected": False}

    with w.session() as db:
        assert db.scalar(select(IntelligenceExternalAccount).where(IntelligenceExternalAccount.user_id == w.manager.id)) is None
        sigs = list(db.scalars(select(IntelligenceEmailSignature).where(IntelligenceEmailSignature.user_id == w.manager.id)))
        assert len(sigs) == 2
        assert all(s.account_id is None for s in sigs)
        assert all(s.account_email == "kaue-hoinatz@hotmail.com" for s in sigs)
        assert db.scalar(select(IntelligenceEmailSignatureAsset).where(IntelligenceEmailSignatureAsset.signature_id == uuid.UUID(s1.json()["id"]))) is not None
        assert db.scalar(select(IntelligenceConversation).where(IntelligenceConversation.user_id == w.manager.id, IntelligenceConversation.title == "Conversa preservada")) is not None
        assert db.scalar(select(IntelligenceMessage).where(IntelligenceMessage.user_id == w.manager.id, IntelligenceMessage.text == "Manter este histórico")) is not None
        assert db.scalar(select(IntelligenceMemory).where(IntelligenceMemory.user_id == w.manager.id, IntelligenceMemory.subject == "SOMEH")) is not None


def test_disconnect_succeeds_with_expired_revoked_or_corrupted_tokens_without_graph_calls(world):
    from datetime import datetime, timedelta, timezone

    w = world
    ms_settings(w)
    _connect_email(w, "expirado@hotmail.com", kind="pessoal")

    with w.session() as db:
        acc = microsoft.account_for(db, w.manager)
        acc.token_ciphertext = "ciphertext-corrompido-invalido"
        acc.access_expires_at = datetime.now(timezone.utc) - timedelta(days=30)
        acc.last_error = "AADSTS700082: refresh token expired or revoked"
        db.commit()

    def fail_if_called(_req):
        pytest.fail("disconnect() nunca deve chamar Microsoft Entra/Graph")

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(fail_if_called)
    resp = w.client.post("/api/v1/intelligence/microsoft/disconnect", headers=H)
    assert resp.status_code == 200 and resp.json() == {"disconnected": True}
    assert w.client.get("/api/v1/intelligence/microsoft/status").json()["connected"] is False


def test_reconnect_corporate_account_after_disconnect_isolates_personal_signature(world):
    w = world
    ms_settings(w)
    _connect_email(w, "kaue-hoinatz@hotmail.com", kind="pessoal")

    personal = w.client.post("/api/v1/intelligence/signatures", headers=H, json={
        "nome": "Pessoal Hotmail", "html": "<p>Assinatura Pessoal</p>",
    })
    assert personal.status_code == 201 and personal.json()["conta_email"] == "kaue-hoinatz@hotmail.com"

    assert w.client.post("/api/v1/intelligence/microsoft/disconnect", headers=H).json() == {"disconnected": True}

    # Conecta a conta corporativa logo em seguida
    _connect_email(w, "kaue.borges@choicetech.com.br", kind="corporativa")
    st = w.client.get("/api/v1/intelligence/microsoft/status").json()
    assert st["connected"] is True and st["email"] == "kaue.borges@choicetech.com.br" and st["kind"] == "corporativa"

    # A assinatura pessoal continua guardada com account_email original e NÃO é aplicada aos e-mails corporativos
    sigs_list = w.client.get("/api/v1/intelligence/signatures").json()["items"]
    assert len(sigs_list) == 1 and sigs_list[0]["conta_email"] == "kaue-hoinatz@hotmail.com"
    with w.session() as db:
        chosen, _ = signatures.resolve_signature(db, w.manager, account_email="kaue.borges@choicetech.com.br", for_reply=False)
        assert chosen is None
        p_row = db.get(IntelligenceEmailSignature, uuid.UUID(sigs_list[0]["id"]))
        assert p_row.account_id is None

    # Salva assinatura corporativa, desconecta e reconecta a pessoal: revincula apenas a assinatura do e-mail correspondente
    corp = w.client.post("/api/v1/intelligence/signatures", headers=H, json={
        "nome": "Choice Engenharia", "html": "<p>Kauê Borges - Choice</p>",
    })
    assert corp.status_code == 201 and corp.json()["conta_email"] == "kaue.borges@choicetech.com.br"

    assert w.client.post("/api/v1/intelligence/microsoft/disconnect", headers=H).json() == {"disconnected": True}
    _connect_email(w, "kaue-hoinatz@hotmail.com", kind="pessoal")
    with w.session() as db:
        acc = microsoft.account_for(db, w.manager)
        p_row = db.get(IntelligenceEmailSignature, uuid.UUID(sigs_list[0]["id"]))
        c_row = db.get(IntelligenceEmailSignature, uuid.UUID(corp.json()["id"]))
        assert p_row.account_id == acc.id
        assert c_row.account_id is None and c_row.account_email == "kaue.borges@choicetech.com.br"


def test_disconnect_isolates_other_employees_and_stops_monitoring(world):
    from datetime import datetime, timezone
    from app.services.intelligence import proactive

    w = world
    ms_settings(w)

    # Manager conecta e cria assinatura
    w.state.user = w.manager
    _connect_email(w, "gestora@choicetech.com.br", kind="corporativa")
    w.client.post("/api/v1/intelligence/signatures", headers=H, json={"nome": "Sig Gestora", "html": "<p>Gestora</p>"})

    # Seller conecta e cria assinatura
    w.state.user = w.seller
    _connect_email(w, "djerke@choicetech.com.br", kind="corporativa")
    s_seller = w.client.post("/api/v1/intelligence/signatures", headers=H, json={"nome": "Sig Djerke", "html": "<p>Djerke</p>"}).json()

    # Desconecta Manager -> Seller permanece 100% intacto
    w.state.user = w.manager
    assert w.client.post("/api/v1/intelligence/microsoft/disconnect", headers=H).json() == {"disconnected": True}

    def fail_graph(_req):
        pytest.fail("Usuário desconectado não deve disparar consultas ao Microsoft Graph")

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(fail_graph)
    with w.session() as db:
        # Monitoramento proativo para usuário desconectado não consulta o Outlook
        proactive.run_for_user(db, w.state.settings, w.manager, now=datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc), check_outlook=True)
        assert microsoft.account_for(db, w.manager) is None
        seller_acc = microsoft.account_for(db, w.seller)
        assert seller_acc is not None and seller_acc.account_email == "djerke@choicetech.com.br"
        seller_sig = db.get(IntelligenceEmailSignature, uuid.UUID(s_seller["id"]))
        assert seller_sig.account_id == seller_acc.id


def test_disconnect_returns_friendly_error_message_on_db_failure(world, monkeypatch):
    from sqlalchemy.exc import OperationalError

    w = world
    ms_settings(w)

    def broken_disconnect(_db, _user):
        raise OperationalError("DELETE FROM intelligence_external_accounts", {}, Exception("connection lost"))

    monkeypatch.setattr(microsoft, "disconnect", broken_disconnect)
    resp = w.client.post("/api/v1/intelligence/microsoft/disconnect", headers=H)
    assert resp.status_code == 500
    detail = resp.json()["detail"]
    assert "Não foi possível desconectar" in detail
    assert "DELETE FROM" not in detail and "connection lost" not in detail
