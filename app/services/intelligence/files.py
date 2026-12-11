"""Anexos do PRM Intelligence: validação pelo conteúdo (não pela extensão), armazenamento fora do banco e extração de texto.

Tipos aceitos: imagens (PNG, JPEG, WEBP, GIF), PDF, planilhas (XLSX, CSV), documentos (DOCX, TXT, MD).
Imagens e PDF vão ao modelo como imagem/documento na mensagem em que foram enviados; o texto extraído (PDF, planilha,
documento) fica guardado para a ferramenta ``ler_anexo`` consultar depois. Tudo é dado do funcionário, nunca instrução.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import re
import uuid
import zipfile
from pathlib import Path

from app.models.intelligence import IntelligenceFile

IMAGE_MAGIC = {b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF87a": "image/gif", b"GIF89a": "image/gif"}
TEXT_TYPES = {".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv", ".json": "application/json", ".vtt": "text/vtt"}


# Arquivos compactados (XLSX/DOCX): limites contra "bomba de descompressão".
ZIP_MAX_TOTAL = 80 * 1024 * 1024
ZIP_MAX_ENTRIES = 2000
ZIP_MAX_RATIO = 120


class FileRejected(Exception):
    pass


def _safe_zip(data: bytes) -> zipfile.ZipFile:
    """Abre o ZIP só depois de conferir o tamanho descompactado total, a quantidade de entradas e a taxa de compressão."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise FileRejected("Arquivo compactado inválido.") from exc
    infos = archive.infolist()
    total = sum(i.file_size for i in infos)
    if len(infos) > ZIP_MAX_ENTRIES or total > ZIP_MAX_TOTAL or total > max(len(data), 1) * ZIP_MAX_RATIO:
        raise FileRejected("Arquivo compactado grande demais quando aberto; divida ou simplifique o arquivo.")
    return archive


def _detect(name: str, data: bytes):
    """(kind, media_type) pelo conteúdo. kind: image | pdf | sheet | document | text."""
    suffix = Path(name).suffix.lower()
    for magic, media in IMAGE_MAGIC.items():
        if data.startswith(magic):
            return "image", media
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image", "image/webp"
    if data.startswith(b"%PDF-"):
        return "pdf", "application/pdf"
    if data.startswith(b"PK\x03\x04"):
        names = set(_safe_zip(data).namelist())
        if "xl/workbook.xml" in names and suffix == ".xlsx":
            return "sheet", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if "word/document.xml" in names and suffix == ".docx":
            return "document", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        raise FileRejected("Formato compactado não aceito. Envie XLSX, DOCX, PDF, CSV, TXT ou imagens.")
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        raise FileRejected("Formatos antigos do Office (.xls/.doc) não são aceitos; salve como .xlsx ou .docx.")
    if suffix in TEXT_TYPES:
        if b"\x00" in data[:4096]:
            raise FileRejected("O arquivo de texto parece binário.")
        return ("sheet" if suffix == ".csv" else "text"), TEXT_TYPES[suffix]
    raise FileRejected("Tipo de arquivo não aceito. Envie imagens, PDF, XLSX, CSV, DOCX, TXT ou MD.")


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _extract(kind, media, data: bytes, limit: int) -> str:
    if kind == "image":
        return ""
    if kind == "pdf":
        import pymupdf
        try:
            with pymupdf.open(stream=data, filetype="pdf") as pdf:
                if pdf.needs_pass:
                    raise FileRejected("PDF protegido por senha.")
                parts = []
                for number, page in enumerate(pdf, start=1):
                    parts.append(f"--- página {number} ---\n{page.get_text()}")
                    if sum(len(p) for p in parts) > limit:
                        break
                return "\n".join(parts)[:limit]
        except FileRejected:
            raise
        except Exception as exc:
            raise FileRejected("Não foi possível ler este PDF.") from exc
    if kind == "sheet" and media.endswith("sheet"):
        import openpyxl
        _safe_zip(data)  # recusa antes de o openpyxl descompactar
        try:
            book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:
            raise FileRejected("Não foi possível ler esta planilha.") from exc
        out, size = [], 0
        for sheet in book.worksheets:
            out.append(f"--- aba: {sheet.title} ---")
            for row in sheet.iter_rows(values_only=True):
                if not any(v not in (None, "") for v in row):
                    continue
                line = ";".join("" if v is None else str(v) for v in row).rstrip(";")
                out.append(line)
                size += len(line)
                if size > limit:
                    break
            if size > limit:
                break
        book.close()
        return "\n".join(out)[:limit]
    if kind == "sheet":  # CSV
        text = _decode(data)
        try:
            dialect = csv.Sniffer().sniff(text[:5000], delimiters=";,\t")
            rows = csv.reader(io.StringIO(text), dialect)
            return "\n".join(";".join(r) for r in rows)[:limit]
        except csv.Error:
            return text[:limit]
    if kind == "document":
        try:
            with _safe_zip(data).open("word/document.xml") as entry:
                xml = entry.read(ZIP_MAX_TOTAL).decode("utf-8", "replace")
        except (KeyError, zipfile.BadZipFile) as exc:
            raise FileRejected("Não foi possível ler este documento.") from exc
        xml = re.sub(r"</w:p>", "\n", xml)
        xml = re.sub(r"<w:tab/>", "\t", xml)
        text = re.sub(r"<[^>]+>", "", xml)
        from html import unescape
        return unescape(text)[:limit]
    return _decode(data)[:limit]


def path_for(settings, row) -> Path:
    return Path(settings.intelligence_storage_dir) / str(row.organization_id) / str(row.user_id) / str(row.id)


def save(db, settings, user, conversation, name: str, data: bytes) -> IntelligenceFile:
    name = (Path(name or "arquivo").name or "arquivo")[:200]
    if not data:
        raise FileRejected("Arquivo vazio.")
    if len(data) > settings.intelligence_max_file_mb * 1024 * 1024:
        raise FileRejected(f"Arquivo maior que {settings.intelligence_max_file_mb} MB.")
    kind, media = _detect(name, data)
    text = _extract(kind, media, data, settings.intelligence_file_text_chars)
    row = IntelligenceFile(id=uuid.uuid4(), organization_id=user.organization_id, conversation_id=conversation.id, user_id=user.id,
                           name=name, media_type=media, kind=kind, size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                           extracted_text=text)
    target = path_for(settings, row)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    db.add(row)
    db.flush()
    return row


def provider_part(settings, row) -> dict:
    """Parte neutra da mensagem para o provedor: imagem e PDF com os bytes; demais tipos com o texto extraído."""
    if row.kind in ("image", "pdf"):
        data = base64.b64encode(path_for(settings, row).read_bytes()).decode()
        return {"type": "attachment", "kind": row.kind, "media_type": row.media_type, "name": row.name, "data": data}
    return {"type": "attachment", "kind": "text", "media_type": "text/plain", "name": row.name, "text": row.extracted_text or "(sem texto)"}


def describe(row) -> dict:
    return {"id": str(row.id), "name": row.name, "kind": row.kind, "size": row.size}


def remove(settings, row):
    try:
        path_for(settings, row).unlink(missing_ok=True)
    except OSError:
        pass
