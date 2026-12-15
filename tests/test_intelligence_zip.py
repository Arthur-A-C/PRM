"""Testes de suporte seguro a arquivos ZIP no PRM Intelligence (assinaturas Outlook + documentos + segurança anti-ataques)."""
import base64
import io
import json
import stat
import tempfile
import uuid
import zipfile
from pathlib import Path

import httpx2
import pytest
from openpyxl import Workbook
from sqlalchemy import select

from app.models.intelligence import (
    IntelligenceEmailSignature,
    IntelligenceEmailSignatureAsset,
    IntelligenceFile,
)
from app.services.intelligence import microsoft
from test_intelligence import FakeProvider, H, TurnResult, actions_of, call, sse, tools_turn, world  # noqa: F401
from test_intelligence_fase1b import _connect, _jwt, _reset_transport, ms_settings, settings_with  # noqa: F401

PNG_1 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
GIF_1 = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
JPEG_1 = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\x09\x09\x08\n\x0c\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a\x1f\x1e\x1d\x1a\x1c\x1c $.' \",#\x1c\x1c(7),01444\x1f'9=82<.342\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00\xff\xc4\x00\x14\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x09\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xd2\xcf\x20\xff\xd9"


def _make_zip(items: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, raw in items.items():
            zf.writestr(path, raw)
    return buf.getvalue()


def _xlsx_bytes() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Catalogo"
    ws.append(["SKU", "Produto", "Tensao"])
    ws.append(["CH-M12-NA", "Sensor Indutivo M12 PNP", "24VDC"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _docx_bytes(text: str) -> bytes:
    return _make_zip({
        "[Content_Types].xml": b'<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>',
        "word/document.xml": f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>'.encode("utf-8"),
    })


def _pdf_bytes(text: str) -> bytes:
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    return doc.tobytes()


def test_outlook_signature_zip_with_seven_images_json_and_email_send(world, monkeypatch, tmp_path):
    w = world
    ms_settings(w)
    # Conecta conta Microsoft completa
    def entra(request):
        return httpx2.Response(200, json={
            "access_token": "AT-ZIP", "refresh_token": "RT-ZIP", "expires_in": 3600,
            "scope": "User.Read Mail.Read Mail.ReadWrite Mail.Send Calendars.ReadWrite Contacts.ReadWrite",
            "id_token": _jwt({"preferred_username": "kaue.borges@choicetech.com.br", "name": "Kauê Borges", "tid": microsoft.PERSONAL_TENANT}),
        })
    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(entra)
    start = w.client.get("/api/v1/intelligence/microsoft/connect", follow_redirects=False)
    state = [p.split("=")[1] for p in start.headers["location"].split("?")[1].split("&") if p.startswith("state=")][0]
    w.client.get("/api/v1/intelligence/microsoft/callback", params={"code": "c", "state": state}, follow_redirects=False)
    w.state.settings = w.state.settings.model_copy(update={"intelligence_storage_dir": str(tmp_path)})

    # 1) Config libera .zip e outros formatos
    cfg = w.client.get("/api/v1/intelligence/config").json()
    assert ".zip" in cfg["files"]["accept"] and ".xml" in cfg["files"]["accept"] and ".rtf" in cfg["files"]["accept"]

    # 2) Monta pacote equivalente a assinatura_kaue_prm.zip (HTML + 7 imagens originais + pasta Outlook + JSON + RTF + TXT + Thumbs.db)
    sig_html = """
    <html><head><style>p{font-family:Calibri;}</style></head><body>
    <table style="font-family:Calibri,Arial;color:#0f172a">
      <tr>
        <td><img src="assinatura%20kaue_arquivos/logo_choice.png" width="140" alt="Choice"></td>
        <td>
          <b>Kauê Borges</b><br>
          <span style="color:#0284c7">Engenharia &amp; Desenvolvimento</span><br>
          <a href="https://choicetech.com.br">choicetech.com.br</a><br>
          <img src="assinatura%20kaue_arquivos/img2.png" width="16">
          <img src="assinatura%20kaue_arquivos/img3.gif" width="16">
          <img src="assinatura%20kaue_arquivos/img4.jpg" width="16">
          <img src="assinatura%20kaue_arquivos/img5.png" width="16">
          <img src="assinatura%20kaue_arquivos/img6.png" width="16">
          <img src="cid:selo-qualidade@01D" width="40">
        </td>
      </tr>
    </table>
    <script>alert('xss')</script>
    </body></html>
    """.encode("utf-8")
    graph_cfg = json.dumps({
        "nome": "Choice Kauê",
        "empresa": "Choice",
        "conta_email": "kaue.borges@choicetech.com.br",
        "html_file": "kaue (kaue.borges@choicetech.com.br).htm",
        "attachments": [
            {"name": "assinatura kaue_arquivos/logo_choice.png", "contentId": "logo-choice@prm"},
            {"name": "assinatura kaue_arquivos/img7_selo.png", "contentId": "selo-qualidade@01D"},
        ],
    }).encode("utf-8")

    # Varia levemente os bytes de cada uma das 7 imagens para que tenham SHA-256 distintos
    img_variants = [PNG_1 + b"\x00" * i for i in range(6)]
    zip_bytes = _make_zip({
        "kaue (kaue.borges@choicetech.com.br).htm": sig_html,
        "kaue (kaue.borges@choicetech.com.br).txt": "Kauê Borges | ChoiceTech".encode("utf-16"),
        "kaue (kaue.borges@choicetech.com.br).rtf": rb"{\rtf1\ansi Kau\u234? Borges | ChoiceTech}",
        "graph_config.json": graph_cfg,
        "assinatura kaue_arquivos/logo_choice.png": img_variants[0],
        "assinatura kaue_arquivos/img2.png": img_variants[1],
        "assinatura kaue_arquivos/img3.gif": GIF_1,
        "assinatura kaue_arquivos/img4.jpg": JPEG_1,
        "assinatura kaue_arquivos/img5.png": img_variants[2],
        "assinatura kaue_arquivos/img6.png": img_variants[3],
        "assinatura kaue_arquivos/img7_selo.png": img_variants[4],
        "assinatura kaue_arquivos/themedata.thmx": b"theme-data-ignored",
        "Thumbs.db": b"binary-thumbs-ignored",
    })

    # 3) Fluxo direto no recurso Minha assinatura (/signatures/import-file): retorna prévia sem gravar ainda
    direct = w.client.post("/api/v1/intelligence/signatures/import-file", headers=H,
                           files={"file": ("assinatura_kaue_prm.zip", zip_bytes)})
    assert direct.status_code == 200
    djson = direct.json()
    assert len(djson["imagens_inline"]) == 7
    assert "alert" not in djson["html"] and "font-family:Calibri,Arial" in djson["html"]
    assert "cid:logo-choice@prm" in djson["html"] and "cid:selo-qualidade@01D" in djson["html"]
    assert djson["empresa_sugerida"] == "Choice"
    assert djson["html_doc"].count("data:image/") == 7
    with w.session() as db:
        assert db.scalar(select(IntelligenceEmailSignature)) is None  # nada salvo antes da confirmação

    # 4) Fluxo completo no chat: anexa assinatura_kaue_prm.zip e pede importação
    conv = w.client.post("/api/v1/intelligence/conversations", headers=H).json()["id"]
    up = w.client.post(f"/api/v1/intelligence/conversations/{conv}/files", headers=H,
                       files={"file": ("assinatura_kaue_prm.zip", zip_bytes)})
    assert up.status_code == 201 and up.json()["kind"] == "zip"
    file_id = up.json()["id"]

    w.state.provider = FakeProvider([
        tools_turn(call("outlook_salvar_assinatura", arquivo_id=file_id)),
        TurnResult("Aqui está a prévia da assinatura Choice Kauê com as 7 imagens. Clique em Confirmar.", [], "end_turn"),
    ])
    ev = sse(w.client.post(f"/api/v1/intelligence/conversations/{conv}/messages", headers=H,
                           json={"text": "Importa esse arquivo como minha assinatura padrão do Outlook.", "file_ids": [file_id]}))
    assert "outlook_salvar_assinatura" in w.state.provider.log["opened"][0]["tools"]
    card = actions_of(ev)[0]
    assert card["status"] == "aguardando_confirmacao"
    assert card["result"]["preview"]["inline_count"] == 7
    assert card["result"]["preview"]["name"] == "Choice Kauê"
    assert card["result"]["preview"]["html_doc"].count("data:image/") == 7

    # Confirma salvamento e verifica persistência no banco + envio real com 7 anexos CID
    saved = w.client.post(f"/api/v1/intelligence/actions/{card['id']}/confirm", headers=H).json()
    assert saved["status"] == "confirmada" and len(saved["result"]["imagens_inline"]) == 7

    with w.session() as db:
        assets = list(db.scalars(select(IntelligenceEmailSignatureAsset)))
        assert len(assets) == 7 and all(a.is_inline for a in assets)

    sent_payloads = []
    microsoft.HTTP_TRANSPORT = httpx2.MockTransport(lambda r: sent_payloads.append(json.loads(r.content.decode())) or httpx2.Response(202))
    w.state.provider = FakeProvider([
        tools_turn(call("outlook_enviar_email", para=["cliente@empresa.com"], assunto="Teste ZIP", corpo="Olá, bom dia.")),
        TurnResult("Confirme o envio.", [], "end_turn"),
    ])
    ev_mail = sse(w.client.post(f"/api/v1/intelligence/conversations/{conv}/messages", headers=H,
                                json={"text": "Envia e-mail para cliente@empresa.com"}))
    mail_card = actions_of(ev_mail)[0]
    assert w.client.post(f"/api/v1/intelligence/actions/{mail_card['id']}/confirm", headers=H).json()["status"] == "confirmada"
    msg = sent_payloads[0]["message"]
    assert msg["body"]["contentType"] == "HTML" and len(msg["attachments"]) == 7
    assert all(a["isInline"] is True and a["contentId"] in msg["body"]["content"] for a in msg["attachments"])


def test_html_base64_and_rtf_signature_import(world):
    w = world
    b64_html = f'<p style="color:#1b365d"><b>Assinatura B64</b></p><img src="data:image/png;base64,{base64.b64encode(PNG_1).decode()}">'.encode("utf-8")
    res_b64 = w.client.post("/api/v1/intelligence/signatures/import-file", headers=H,
                            files={"file": ("sig_b64.html", b64_html)})
    assert res_b64.status_code == 200
    assert len(res_b64.json()["imagens_inline"]) == 1 and "cid:sigimg-" in res_b64.json()["html"]

    rtf_zip = _make_zip({"assinatura.rtf": rb"{\rtf1\ansi {\colortbl;\red0\green0\blue0;}Kau\u234? Borges\par Portwell Brasil}"})
    res_rtf = w.client.post("/api/v1/intelligence/signatures/import-file", headers=H,
                            files={"file": ("sig_rtf.zip", rtf_zip)})
    assert res_rtf.status_code == 200 and "Portwell Brasil" in res_rtf.json()["texto"]


def test_general_zip_documents_listing_and_selective_read(world, tmp_path):
    w = world
    settings_with(w, intelligence_storage_dir=str(tmp_path))
    conv = w.client.post("/api/v1/intelligence/conversations", headers=H).json()["id"]

    docs_zip = _make_zip({
        "catalogo/sensores.xlsx": _xlsx_bytes(),
        "datasheets/sensor_m12.pdf": _pdf_bytes("Datasheet Sensor Indutivo M12 Alcance 4mm"),
        "docs/manual.docx": _docx_bytes("Manual tecnico ChoiceTech revisao 2026"),
        "dados/fornecedor.xml": b"<fornecedor><nome>BEA Sensors</nome></fornecedor>",
        "dados/config.json": b'{"modelo": "CH-M12-NA", "tensao": "24VDC"}',
        "dados/lista.csv": b"sku;preco\nCH-M12-NA;150.00\n",
        "fotos/produto.png": PNG_1,
        "notas.txt": b"Observacoes gerais do lote",
    })
    up = w.client.post(f"/api/v1/intelligence/conversations/{conv}/files", headers=H,
                       files={"file": ("pacote_tecnico.zip", docs_zip)})
    assert up.status_code == 201 and up.json()["kind"] == "zip"
    fid = up.json()["id"]

    with w.session() as db:
        row = db.get(IntelligenceFile, uuid.UUID(fid))
        assert "8 arquivo(s)" in row.extracted_text
        assert "datasheets/sensor_m12.pdf" in row.extracted_text
        assert "catalogo/sensores.xlsx" in row.extracted_text

    # IA lê seletivamente arquivos específicos de dentro do mesmo ZIP via ler_anexo(caminho_interno=...)
    w.state.provider = FakeProvider([
        tools_turn(
            call("ler_anexo", arquivo_id=fid, caminho_interno="datasheets/sensor_m12.pdf"),
            call("ler_anexo", arquivo_id=fid, caminho_interno="docs/manual.docx"),
            call("ler_anexo", arquivo_id=fid, caminho_interno="dados/fornecedor.xml"),
            call("ler_anexo", arquivo_id=fid, caminho_interno="catalogo/sensores.xlsx"),
        ),
        TurnResult("Cruzei os dados do PDF, DOCX, XML e XLSX do ZIP.", [], "end_turn"),
    ])
    ev = sse(w.client.post(f"/api/v1/intelligence/conversations/{conv}/messages", headers=H,
                           json={"text": "Cruza os dados dos arquivos dentro do ZIP.", "file_ids": [fid]}))
    assert ev[-1][0] == "done"
    results = w.state.provider.log["results"][0]
    assert "Alcance 4mm" in results[0][1]["texto"]
    assert "revisao 2026" in results[1][1]["texto"]
    assert "BEA Sensors" in results[2][1]["texto"]
    assert "Sensor Indutivo M12 PNP" in results[3][1]["texto"]

    # Outro funcionário NÃO lê nem o ZIP nem arquivos internos dele
    w.state.user = w.seller
    other = w.client.post("/api/v1/intelligence/conversations", headers=H).json()["id"]
    w.state.provider = FakeProvider([
        tools_turn(call("ler_anexo", arquivo_id=fid, caminho_interno="docs/manual.docx")),
        TurnResult("Sem acesso.", [], "end_turn"),
    ])
    sse(w.client.post(f"/api/v1/intelligence/conversations/{other}/messages", headers=H, json={"text": "lê"}))
    assert "não encontrado" in w.state.provider.log["results"][0][0][1]["erro"]


def _zip_with_custom_info(filename: str, payload: bytes, *, external_attr: int = 0, flag_bits: int = 0) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zi = zipfile.ZipInfo(filename)
        if external_attr:
            zi.external_attr = external_attr
        if flag_bits:
            zi.flag_bits = flag_bits
        zf.writestr(zi, payload)
    return buf.getvalue()


def test_zip_security_defenses_and_temp_cleanup(world, tmp_path):
    w = world
    settings_with(w, intelligence_storage_dir=str(tmp_path))
    conv = w.client.post("/api/v1/intelligence/conversations", headers=H).json()["id"]
    upload = lambda name, raw: w.client.post(f"/api/v1/intelligence/conversations/{conv}/files", headers=H, files={"file": (name, raw)})

    before_tmp = set(Path(tempfile.gettempdir()).glob("prm_zip_*"))

    # 1) Zip Slip / Path Traversal (../../ e absoluto)
    assert upload("slip.zip", _make_zip({"../../etc/passwd": b"root:x:0:0"})).status_code == 422
    assert upload("win_slip.zip", _make_zip({"..\\evil.txt": b"x"})).status_code == 422
    assert upload("abs.zip", _make_zip({"/etc/shadow": b"x"})).status_code == 422
    assert upload("drive.zip", _make_zip({"C:\\Windows\\win.ini": b"x"})).status_code == 422

    # 2) ZIP Bomb (alta taxa de compressão > 100x e > 512 KiB)
    bomb = _make_zip({"zeros.txt": b"A" * (6 * 1024 * 1024)})
    assert len(bomb) < 30 * 1024  # altamente compactado
    r_bomb = upload("bomb.zip", bomb)
    assert r_bomb.status_code == 422 and "ZIP bomb" in r_bomb.json()["detail"]

    # 3) Muitos arquivos (> 150)
    many = _make_zip({f"f{i}.txt": b"ok" for i in range(155)})
    assert upload("many.zip", many).status_code == 422

    # 4) Links simbólicos (POSIX S_IFLNK)
    symlink_zip = _zip_with_custom_info("link.txt", b"/etc/passwd", external_attr=(stat.S_IFLNK | 0o777) << 16)
    assert upload("symlink.zip", symlink_zip).status_code == 422

    # 5) Arquivo com senha (flag_bits bit 0 nos cabeçalhos PK\x03\x04 e PK\x01\x02)
    raw_enc = bytearray(_make_zip({"secret.txt": b"encrypted"}))
    lh = raw_enc.index(b"PK\x03\x04")
    cd = raw_enc.index(b"PK\x01\x02")
    raw_enc[lh + 6] |= 0x01
    raw_enc[cd + 8] |= 0x01
    assert upload("enc.zip", bytes(raw_enc)).status_code == 422

    # 6) Executáveis e scripts (por extensão E disfarçados por extensão segura!)
    assert upload("exe.zip", _make_zip({"setup.exe": b"MZ\x90\x00evil"})).status_code == 422
    assert upload("ps1.zip", _make_zip({"run.ps1": b"Invoke-WebRequest"})).status_code == 422
    assert upload("js.zip", _make_zip({"app.js": b"eval(1)"})).status_code == 422
    assert upload("svg.zip", _make_zip({"logo.svg": b"<svg onload=alert(1)>"})).status_code == 422
    assert upload("spoof_exe.zip", _make_zip({"foto.png": b"MZ\x90\x00fake-png"})).status_code == 422
    assert upload("spoof_elf.zip", _make_zip({"readme.txt": b"\x7fELF\x02\x01\x01"})).status_code == 422
    assert upload("spoof_sh.zip", _make_zip({"readme.txt": b"#!/bin/sh\nrm -rf /"})).status_code == 422

    # 7) Compactado aninhado (por extensão E por magic PK/RAR disfarçado de .txt)
    inner_zip = _make_zip({"ok.txt": b"oi"})
    assert upload("nested.zip", _make_zip({"interno.zip": inner_zip})).status_code == 422
    assert upload("nested_disguised.zip", _make_zip({"texto.txt": inner_zip})).status_code == 422
    assert upload("nested_rar.zip", _make_zip({"arq.rar": b"Rar!\x1a\x07\x00"})).status_code == 422

    # 8) Nenhum arquivo temporário prm_zip_* deixado para trás após sucessos e bloqueios
    after_tmp = set(Path(tempfile.gettempdir()).glob("prm_zip_*"))
    assert after_tmp == before_tmp
