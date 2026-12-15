"""Testes das assinaturas de e-mail do Outlook no PRM Intelligence (importação, prévia, envio HTML+CID, isolamento e segurança)."""
import base64
import json
import uuid

import httpx2
import pytest
from sqlalchemy import select

from app.models.intelligence import (
    IntelligenceEmailSignature,
    IntelligenceEmailSignatureAsset,
)
from app.services.intelligence import microsoft, signatures
from test_intelligence import FakeProvider, H, TurnResult, actions_of, ask, call, sse, tools_turn, world  # noqa: F401
from test_intelligence_fase1b import _connect, _reset_transport, ms_settings, settings_with  # noqa: F401

PNG_1 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
GIF_1 = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def test_import_plain_text_and_manual_html_with_xss_and_external_img_blocked(world, monkeypatch):
    w = world
    ms_settings(w)
    _connect(w, monkeypatch)

    # 1) Assinatura em texto puro vinda dos Itens Enviados (com histórico abaixo que deve ser removido)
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

    # 2) Segurança HTML: script, onclick, javascript:, imagem externa não confiável são removidos; links/estilos ficam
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


def test_import_outlook_html_with_logo_multiple_images_links_and_strip_quoted_reply(world, monkeypatch):
    w = world
    ms_settings(w)
    _connect(w, monkeypatch)

    outlook_sent_html = """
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
        <div class="gmail_signature"><p>Assinatura de terceiros com logo abaixo</p><img src="cid:terceiro@999"></div>
      </div>
    </body></html>
    """
    attachments = [
        {"@odata.type": "#microsoft.graph.fileAttachment", "name": "logo.png", "contentId": "<logo-choice@01D>", "contentType": "image/png", "contentBytes": _b64(PNG_1), "isInline": True},
        {"@odata.type": "#microsoft.graph.fileAttachment", "name": "li.gif", "contentId": "icon-li@01D", "contentType": "image/gif", "contentBytes": _b64(GIF_1), "isInline": True},
        {"@odata.type": "#microsoft.graph.fileAttachment", "name": "wa.png", "contentId": "icon-wa@01D", "contentType": "image/png", "contentBytes": _b64(PNG_1), "isInline": True},
        {"@odata.type": "#microsoft.graph.fileAttachment", "name": "terceiro.png", "contentId": "terceiro@999", "contentType": "image/png", "contentBytes": _b64(PNG_1), "isInline": True},
        {"@odata.type": "#microsoft.graph.fileAttachment", "name": "proposta.pdf", "contentId": "", "contentType": "application/pdf", "contentBytes": _b64(b"%PDF-1.4\n"), "isInline": False},
    ]

    def handler(req: httpx2.Request):
        p = req.url.path
        if p.endswith("/sentitems/messages"):
            return httpx2.Response(200, json={"value": [{"id": "MSG-SENT-123456", "subject": "Proposta SOMEH", "toRecipients": [{"emailAddress": {"address": "joao@someh.com"}}], "sentDateTime": "2026-12-15T10:00:00Z", "hasAttachments": True, "bodyPreview": "Olá João..."}]})
        if p.endswith("/messages/MSG-SENT-123456"):
            return httpx2.Response(200, json={"id": "MSG-SENT-123456", "subject": "Proposta SOMEH", "body": {"contentType": "HTML", "content": outlook_sent_html}, "hasAttachments": True})
        if p.endswith("/messages/MSG-SENT-123456/attachments"):
            return httpx2.Response(200, json={"value": attachments})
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
    assert card["status"] == "aguardando_confirmacao"
    pv = card["result"]["preview"]
    assert pv["kind"] == "signature" and pv["inline_count"] == 3
    assert "data:image/png;base64," in pv["html_doc"]
    assert "Olá João" not in pv["html_doc"]
    assert "Assinatura de terceiros" not in pv["html_doc"]

    # Antes de confirmar, nada gravado no banco
    with w.session() as db:
        assert db.scalar(select(IntelligenceEmailSignature)) is None

    confirmed = w.client.post(f"/api/v1/intelligence/actions/{card['id']}/confirm", headers=H).json()
    assert confirmed["status"] == "confirmada"
    assert len(confirmed["result"]["imagens_inline"]) == 3
    with w.session() as db:
        sig = db.scalar(select(IntelligenceEmailSignature))
        assets = list(db.scalars(select(IntelligenceEmailSignatureAsset).where(IntelligenceEmailSignatureAsset.signature_id == sig.id)))
        assert sig is not None and len(assets) == 3
        assert {a.content_id for a in assets} == {"logo-choice@01D", "icon-li@01D", "icon-wa@01D"}
        assert "Proposta" not in sig.html_body and "Olá João" not in sig.html_body


def test_send_and_reply_emails_with_cid_assets_thread_preview_and_dedup(world, monkeypatch, tmp_path):
    w = world
    ms_settings(w)
    _connect(w, monkeypatch)
    w.state.settings = w.state.settings.model_copy(update={"intelligence_storage_dir": str(tmp_path)})

    # Cria assinatura HTML com logotipo inline + links + formatação de tabela
    created = w.client.post("/api/v1/intelligence/signatures", headers=H, json={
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
    }).json()
    sig_id = created["id"]

    # Anexa também um arquivo normal na conversa
    conv = w.client.post("/api/v1/intelligence/conversations", headers=H).json()["id"]
    normal_file = w.client.post(f"/api/v1/intelligence/conversations/{conv}/files", headers=H,
                                files={"file": ("cotacao.txt", b"Tabela de precos")}).json()

    graph_calls = []

    def handler(req: httpx2.Request):
        body = json.loads(req.content.decode()) if req.content else {}
        graph_calls.append((req.method, req.url.path, body))
        p = req.url.path
        if req.method == "GET" and p.endswith("/messages/MSG-IN-999999"):
            return httpx2.Response(200, json={"id": "MSG-IN-999999", "subject": "Cotação M12", "from": {"emailAddress": {"name": "Ana", "address": "ana@bea.com"}}, "toRecipients": [{"emailAddress": {"address": "kaue.teste@outlook.com"}}]})
        if req.method == "POST" and p.endswith("/me/sendMail"):
            return httpx2.Response(202)
        if req.method == "POST" and p.endswith("/messages/MSG-IN-999999/createReply"):
            return httpx2.Response(201, json={"id": "DRAFT-REPLY-111111", "body": {"contentType": "HTML", "content": "<html><body><div id='divRplyFwdMsg'>Original de Ana</div></body></html>"}})
        if req.method == "POST" and p.endswith("/messages/DRAFT-REPLY-111111/attachments"):
            return httpx2.Response(201, json={"id": "ATT-1"})
        if req.method == "PATCH" and p.endswith("/messages/DRAFT-REPLY-111111"):
            return httpx2.Response(200, json={})
        if req.method == "POST" and p.endswith("/messages/DRAFT-REPLY-111111/send"):
            return httpx2.Response(202)
        return httpx2.Response(404, json={})

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(handler)

    # 1) Novo e-mail (incluindo tentativa proposital do modelo de repetir a assinatura em texto no final — deve ser dedupada!)
    w.state.provider = FakeProvider([
        tools_turn(call(
            "outlook_enviar_email",
            para=["ana@bea.com"],
            assunto="Cotação Sensores",
            corpo="Olá Ana,\n\nSegue cotação em anexo.\n\nKauê Borges\nEngenharia\nchoicetech.com.br",
            anexos_ids=[normal_file["id"]],
        )),
        TurnResult("Confirme o envio.", [], "end_turn"),
    ])
    ev_send = sse(w.client.post(
        f"/api/v1/intelligence/conversations/{conv}/messages",
        headers=H,
        json={"text": "Envia cotação para Ana por e-mail", "file_ids": [normal_file["id"]]},
    ))
    send_card = actions_of(ev_send)[0]
    send_pv = send_card["result"]["preview"]
    assert "kaue.teste@outlook.com" in send_pv["from"]
    assert send_pv["to"] == ["ana@bea.com"] and send_pv["attachments"] == ["cotacao.txt"]
    assert send_pv["has_signature"] is True and send_pv["inline_count"] == 1
    assert "data:image/png;base64," in send_pv["html_doc"]
    # Sem duplicação da assinatura na prévia
    assert send_pv["html_doc"].count("Kauê Borges") == 1

    w.client.post(f"/api/v1/intelligence/actions/{send_card['id']}/confirm", headers=H)
    sent_payload = next(c[2] for c in graph_calls if c[1].endswith("/me/sendMail"))["message"]
    assert sent_payload["body"]["contentType"] == "HTML"
    assert sent_payload["body"]["content"].count('data-prm-signature="1"') == 1
    assert sent_payload["body"]["content"].count("Kauê Borges") == 1  # duplicação removida!
    assert 'src="cid:logo-choice@01"' in sent_payload["body"]["content"]
    atts = sent_payload["attachments"]
    assert any(a["isInline"] is False and a["name"] == "cotacao.txt" for a in atts)
    assert any(a["isInline"] is True and a["contentId"] == "logo-choice@01" and a["contentBytes"] == _b64(PNG_1) for a in atts)

    # 2) Resposta preservando encadeamento + anexo inline cid via createReply -> attachments -> patch -> send
    _, ev_rep = ask(
        w,
        "Responde a Ana confirmando o prazo",
        tools_turn(call("outlook_responder_email", email_id="MSG-IN-999999", corpo="Confirmado para sexta-feira.")),
        TurnResult("Confirme a resposta.", [], "end_turn"),
    )
    rep_card = actions_of(ev_rep)[0]
    assert rep_card["result"]["preview"]["subject"] == "Re: Cotação M12"
    w.client.post(f"/api/v1/intelligence/actions/{rep_card['id']}/confirm", headers=H)

    draft_att = next(c[2] for c in graph_calls if c[1].endswith("/messages/DRAFT-REPLY-111111/attachments"))
    assert draft_att["isInline"] is True and draft_att["contentId"] == "logo-choice@01"
    patch_body = next(c[2] for c in graph_calls if c[0] == "PATCH" and c[1].endswith("/messages/DRAFT-REPLY-111111"))["body"]
    assert patch_body["contentType"] == "HTML"
    assert "Confirmado para sexta-feira." in patch_body["content"]
    assert 'src="cid:logo-choice@01"' in patch_body["content"]
    assert "Original de Ana" in patch_body["content"]  # encadeamento preservado!
    assert any(c[1].endswith("/messages/DRAFT-REPLY-111111/send") for c in graph_calls)

    # 3) Desabilitar inclusão automática e alternar configurações
    patch_res = w.client.patch(f"/api/v1/intelligence/signatures/{sig_id}", headers=H, json={"incluir_automaticamente": False})
    assert patch_res.status_code == 200 and patch_res.json()["incluir_automaticamente"] is False
    with w.session() as db:
        sig_none, _ = signatures.resolve_signature(db, w.manager, account_email="kaue.teste@outlook.com")
        assert sig_none is None


def test_signature_isolation_per_employee_and_per_company_and_403_reply_fallback(world, monkeypatch):
    w = world
    ms_settings(w)
    _connect(w, monkeypatch)

    # Cria 2 assinaturas do gestor para empresas diferentes
    s_choice = w.client.post("/api/v1/intelligence/signatures", headers=H, json={
        "nome": "Choice", "empresa": "Choice", "html": "<p>Assinatura Choice</p>",
    }).json()
    w.client.post("/api/v1/intelligence/signatures", headers=H, json={
        "nome": "Portwell", "empresa": "Portwell", "html": "<p>Assinatura Portwell</p>", "usar_respostas": False,
    })

    with w.session() as db:
        resolved_p, _ = signatures.resolve_signature(db, w.manager, account_email="kaue.teste@outlook.com", company_label="Portwell", for_reply=False)
        assert resolved_p is not None and resolved_p.name == "Portwell"
        # Em resposta, Portwell tem usar_respostas=False então escolhe Choice
        resolved_rep, _ = signatures.resolve_signature(db, w.manager, account_email="kaue.teste@outlook.com", company_label="Portwell", for_reply=True)
        assert resolved_rep is not None and resolved_rep.name == "Choice"

    # Outro usuário (seller) NÃO enxerga, NÃO altera, NÃO remove e NÃO usa assinatura do gestor
    w.state.user = w.seller
    assert w.client.get("/api/v1/intelligence/signatures").json()["items"] == []
    assert w.client.patch(f"/api/v1/intelligence/signatures/{s_choice['id']}", headers=H, json={"nome": "Roubada"}).status_code == 404
    assert w.client.delete(f"/api/v1/intelligence/signatures/{s_choice['id']}", headers=H).status_code == 404
    with w.session() as db:
        s_seller, _ = signatures.resolve_signature(db, w.seller)
        assert s_seller is None

    # Volta para o gestor e valida fallback quando createReply retorna 403 (token sem Mail.ReadWrite)
    w.state.user = w.manager
    fallback_calls = []

    def handler_403(req: httpx2.Request):
        body = json.loads(req.content.decode()) if req.content else {}
        fallback_calls.append((req.method, req.url.path, body))
        if req.method == "GET":
            return httpx2.Response(200, json={"id": "MSG-IN-888888", "subject": "Teste 403", "from": {"emailAddress": {"address": "a@b.com"}}, "toRecipients": []})
        if req.url.path.endswith("/createReply"):
            return httpx2.Response(403, json={"error": {"code": "ErrorAccessDenied", "message": "Access is denied"}})
        if req.url.path.endswith("/reply"):
            return httpx2.Response(202)
        return httpx2.Response(404, json={})

    # Salva logo inline para forçar caminho createReply -> fallback 403
    w.client.patch(f"/api/v1/intelligence/signatures/{s_choice['id']}", headers=H, json={
        "html": '<p>Assinatura Choice</p><img src="cid:logo@1" alt="Logo">',
    })
    with w.session() as db:
        db.add(IntelligenceEmailSignatureAsset(
            organization_id=w.org.id, user_id=w.manager.id, signature_id=uuid.UUID(s_choice["id"]),
            content_id="logo@1", name="l.png", content_type="image/png", content_base64=_b64(PNG_1),
            size=len(PNG_1), sha256="abc", is_inline=True,
        ))
        db.commit()

    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(handler_403)
    _, ev = ask(w, "Responde", tools_turn(call("outlook_responder_email", email_id="MSG-IN-888888", corpo="Ok, combinado.")),
                TurnResult("Pronto.", [], "end_turn"))
    res = w.client.post(f"/api/v1/intelligence/actions/{actions_of(ev)[0]['id']}/confirm", headers=H).json()
    assert res["status"] == "confirmada" and "Mail.ReadWrite" in res["result"]["aviso"]
    rep = next(c[2] for c in fallback_calls if c[1].endswith("/reply"))
    assert "Assinatura Choice" in rep["comment"] and "cid:" not in rep["comment"]
