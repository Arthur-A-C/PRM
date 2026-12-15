"""Extração segura e leitura seletiva de arquivos ZIP para o PRM Intelligence.

Defesas aplicadas antes e durante a descompressão em diretório temporário isolado:
- Zip Slip / Path Traversal (rejeita NUL, ``..``, caminhos absolutos, unidades Windows e verificação ``relative_to``).
- ZIP Bomb (limites de quantidade de arquivos, tamanho máximo por item, total real descompactado e taxa de compressão).
- Bloqueio de links simbólicos, arquivos especiais POSIX e entradas criptografadas com senha.
- Bloqueio de arquivos compactados aninhados (``.zip``, ``.rar``, ``.7z``, etc., por extensão e assinatura mágica).
- Bloqueio de executáveis, bibliotecas e scripts (``.exe``, ``.ps1``, ``.js``, ``.bat``, ``.sh``, ``.svg``, MZ/ELF/Mach-O/#!).
- Validação do tipo real pelo conteúdo (magic bytes / decodificação textual) de cada arquivo extraído.
- Extração em diretório temporário exclusivo com limpeza automática garantida ao término.
"""
from __future__ import annotations

import io
import os
import re
import stat
import tempfile
import zipfile
from pathlib import Path

from app.services.intelligence import files as file_store

ZIP_ARCHIVE_MAX_ENTRIES = 150
ZIP_ARCHIVE_MAX_TOTAL_BYTES = 50 * 1024 * 1024
ZIP_ARCHIVE_MAX_SINGLE_FILE_BYTES = 15 * 1024 * 1024
ZIP_ARCHIVE_MAX_RATIO = 100
ZIP_ARCHIVE_RATIO_FLOOR = 512 * 1024
ZIP_MAX_PATH_LEN = 260
ZIP_MAX_DEPTH = 10
CHUNK_BYTES = 64 * 1024

ALLOWED_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".pdf", ".xlsx", ".docx",
    ".html", ".htm", ".txt", ".md", ".csv", ".json", ".xml", ".vtt", ".rtf",
})

BLOCKED_EXTS = frozenset({
    ".exe", ".dll", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".mjs", ".cjs",
    ".jse", ".wsf", ".wsh", ".msi", ".msp", ".com", ".scr", ".pif", ".cpl", ".hta", ".jar",
    ".war", ".ear", ".sh", ".bash", ".zsh", ".py", ".pyc", ".rb", ".pl", ".php", ".asp",
    ".aspx", ".jsp", ".so", ".dylib", ".elf", ".apk", ".dmg", ".pkg", ".lnk", ".reg",
    ".inf", ".sys", ".drv", ".svg", ".xsl", ".xslt", ".chm", ".scf", ".url", ".vxd",
})

NESTED_ARCHIVE_EXTS = frozenset({
    ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".cab", ".iso", ".zst", ".lz", ".lzma",
})

SAFE_SKIP_FILENAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini", "themedata.thmx"})
SAFE_SKIP_EXTS = frozenset({".thmx", ".mso"})

EXECUTABLE_MAGIC = (
    b"MZ",
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
)
ARCHIVE_MAGIC = (
    b"Rar!\x1a\x07",
    b"7z\xbc\xaf\x27\x1c",
    b"\x1f\x8b\x08",
    b"BZh",
    b"\xfd7zXZ\x00",
    b"MSCF",
)
PK_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


def _should_skip_metadata(raw_name: str) -> bool:
    norm = (raw_name or "").replace("\\", "/").lstrip("/")
    if not norm or norm.endswith("/"):
        return True
    parts = [p for p in norm.split("/") if p]
    if any(p == "__MACOSX" or p.startswith("._") for p in parts):
        return True
    base = parts[-1].lower()
    if base in SAFE_SKIP_FILENAMES:
        return True
    if Path(base).suffix.lower() in SAFE_SKIP_EXTS:
        return True
    return False


def _validate_member_path(raw_name: str) -> str:
    if not raw_name or "\x00" in raw_name:
        raise file_store.FileRejected("Caminho inválido detectado dentro do ZIP.")
    if raw_name.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", raw_name):
        raise file_store.FileRejected(f"Caminho absoluto bloqueado no ZIP: {raw_name[:80]}.")
    parts = [p for p in re.split(r"[\\/]+", raw_name) if p != ""]
    if not parts or any(p in (".", "..") for p in parts):
        raise file_store.FileRejected(f"Tentativa de path traversal bloqueada no ZIP: {raw_name[:80]}.")
    rel = "/".join(parts)
    if len(rel) > ZIP_MAX_PATH_LEN or len(parts) > ZIP_MAX_DEPTH:
        raise file_store.FileRejected("Caminho ou profundidade de pastas excessiva dentro do ZIP.")
    return rel


def _check_member_flags(info: zipfile.ZipInfo) -> None:
    if info.flag_bits & 0x1:
        raise file_store.FileRejected(f"Arquivo protegido por senha não é aceito no ZIP ({info.filename[:80]}).")
    unix_mode = (info.external_attr >> 16) & 0xFFFF
    if unix_mode:
        if stat.S_ISLNK(unix_mode):
            raise file_store.FileRejected(f"Links simbólicos não são permitidos no ZIP ({info.filename[:80]}).")
        if stat.S_ISFIFO(unix_mode) or stat.S_ISCHR(unix_mode) or stat.S_ISBLK(unix_mode) or stat.S_ISSOCK(unix_mode):
            raise file_store.FileRejected(f"Entrada especial de sistema bloqueada no ZIP ({info.filename[:80]}).")


def _validate_entry_content(rel_path: str, ext: str, raw: bytes) -> tuple[str, str]:
    if any(raw.startswith(sig) for sig in EXECUTABLE_MAGIC) or raw.lstrip().startswith(b"#!"):
        raise file_store.FileRejected(f"Arquivo executável ou script bloqueado no ZIP ({rel_path}).")
    if any(raw.startswith(sig) for sig in ARCHIVE_MAGIC):
        raise file_store.FileRejected(f"Arquivo compactado aninhado bloqueado no ZIP ({rel_path}).")
    if any(raw.startswith(sig) for sig in PK_MAGIC):
        if ext in (".xlsx", ".docx"):
            names = set(file_store._safe_zip(raw).namelist())
            if ext == ".xlsx" and "xl/workbook.xml" in names:
                return "sheet", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            if ext == ".docx" and "word/document.xml" in names:
                return "document", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        raise file_store.FileRejected(f"Arquivo compactado aninhado bloqueado no ZIP ({rel_path}).")
    if raw.startswith(b"\xd0\xcf\x11\xe0"):
        raise file_store.FileRejected(f"Formato antigo do Office não aceito no ZIP ({rel_path}); converta para .xlsx/.docx.")

    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
        detected = None
        for magic, media in file_store.IMAGE_MAGIC.items():
            if raw.startswith(magic):
                detected = media
                break
        if detected is None and len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            detected = "image/webp"
        if not detected:
            raise file_store.FileRejected(f"Conteúdo de imagem inválido no ZIP ({rel_path}).")
        return "image", detected

    if ext == ".pdf":
        if not raw.startswith(b"%PDF-"):
            raise file_store.FileRejected(f"Arquivo .pdf inválido dentro do ZIP ({rel_path}).")
        return "pdf", "application/pdf"

    if ext in (".xlsx", ".docx"):
        raise file_store.FileRejected(f"Documento {ext} inválido dentro do ZIP ({rel_path}).")

    if ext == ".rtf":
        if not raw.lstrip()[:20].lower().startswith(b"{\\rtf"):
            raise file_store.FileRejected(f"Arquivo .rtf inválido dentro do ZIP ({rel_path}).")
        return "text", "application/rtf"

    # Arquivos textuais (HTML, HTM, TXT, CSV, JSON, XML, MD, VTT)
    enc = file_store._unicode_bom_encoding(raw)
    if enc:
        try:
            decoded = raw.decode(enc)
        except UnicodeDecodeError as exc:
            raise file_store.FileRejected(f"Arquivo de texto inválido no ZIP ({rel_path}).") from exc
        if not file_store._looks_like_text(decoded):
            raise file_store.FileRejected(f"Arquivo de texto parece binário no ZIP ({rel_path}).")
    elif b"\x00" in raw[:4096]:
        raise file_store.FileRejected(f"Arquivo de texto parece binário no ZIP ({rel_path}).")

    kind = "sheet" if ext == ".csv" else "text"
    media = file_store.TEXT_TYPES.get(ext, "text/plain")
    return kind, media


def extract_safe_zip(data: bytes) -> tuple[list[dict], list[str]]:
    """Valida e extrai entradas permitidas em diretório temporário isolado (removido automaticamente)."""
    if not data:
        raise file_store.FileRejected("Arquivo ZIP vazio.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise file_store.FileRejected("Arquivo ZIP inválido ou corrompido.") from exc

    infos = archive.infolist()
    if len(infos) > ZIP_ARCHIVE_MAX_ENTRIES:
        raise file_store.FileRejected(f"ZIP possui muitas entradas (máximo {ZIP_ARCHIVE_MAX_ENTRIES}).")

    header_total = sum(max(0, i.file_size) for i in infos)
    ratio_limit = max(len(data) * ZIP_ARCHIVE_MAX_RATIO, ZIP_ARCHIVE_RATIO_FLOOR)
    if header_total > ZIP_ARCHIVE_MAX_TOTAL_BYTES or header_total > ratio_limit:
        raise file_store.FileRejected("ZIP excede o limite de segurança de tamanho descompactado (possível ZIP bomb).")

    entries: list[dict] = []
    ignored: list[str] = []
    actual_total = 0

    with tempfile.TemporaryDirectory(prefix="prm_zip_") as tmpdir:
        root = Path(tmpdir).resolve()
        for info in infos:
            raw_name = info.filename or ""
            _check_member_flags(info)
            if info.is_dir() or raw_name.endswith(("/", "\\")):
                continue
            rel = _validate_member_path(raw_name)
            if _should_skip_metadata(rel):
                ignored.append(rel)
                continue

            ext = Path(rel).suffix.lower()
            if ext in NESTED_ARCHIVE_EXTS:
                raise file_store.FileRejected(f"Arquivos compactados aninhados não são permitidos ({rel}).")
            if ext in BLOCKED_EXTS:
                raise file_store.FileRejected(f"Tipo de arquivo bloqueado por segurança dentro do ZIP ({rel}).")
            if ext not in ALLOWED_EXTS:
                raise file_store.FileRejected(f"Formato não aceito dentro do ZIP ({rel}).")
            if info.file_size > ZIP_ARCHIVE_MAX_SINGLE_FILE_BYTES:
                raise file_store.FileRejected(f"Arquivo dentro do ZIP excede 15 MB ({rel}).")

            dest = (root / rel).resolve()
            try:
                dest.relative_to(root)
            except ValueError as exc:
                raise file_store.FileRejected(f"Caminho fora do diretório isolado bloqueado ({rel}).") from exc
            dest.parent.mkdir(parents=True, exist_ok=True)

            # Leitura por streaming verificando o tamanho real descompactado (protege contra cabeçalho adulterado)
            buf = bytearray()
            try:
                with archive.open(info, "r") as src, dest.open("wb") as out_fh:
                    while True:
                        chunk = src.read(CHUNK_BYTES)
                        if not chunk:
                            break
                        if len(buf) + len(chunk) > ZIP_ARCHIVE_MAX_SINGLE_FILE_BYTES:
                            raise file_store.FileRejected(f"Arquivo excede o limite real ao descompactar ({rel}).")
                        actual_total += len(chunk)
                        if actual_total > ZIP_ARCHIVE_MAX_TOTAL_BYTES or actual_total > ratio_limit:
                            raise file_store.FileRejected("ZIP excedeu o limite seguro ao descompactar (proteção ZIP bomb).")
                        buf.extend(chunk)
                        out_fh.write(chunk)
            except RuntimeError as exc:
                raise file_store.FileRejected(f"Arquivo protegido por senha ou método não suportado no ZIP ({rel}).") from exc

            raw_bytes = dest.read_bytes()
            kind, media = _validate_entry_content(rel, ext, raw_bytes)
            entries.append({
                "path": rel,
                "name": Path(rel).name,
                "ext": ext,
                "kind": kind,
                "media_type": media,
                "size": len(raw_bytes),
                "data": raw_bytes,
            })

    if not entries:
        raise file_store.FileRejected("O arquivo ZIP não contém nenhum arquivo suportado.")
    return entries, ignored


def _looks_like_signature_package(entries: list[dict]) -> bool:
    has_sig_markup = any(e["ext"] in (".html", ".htm", ".rtf") for e in entries)
    has_images = any(e["kind"] == "image" for e in entries)
    names_text = " ".join(e["path"].casefold() for e in entries)
    return has_sig_markup and (has_images or any(tok in names_text for tok in ("assinatura", "signature", "outlook")))


def _fmt_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def summarize_zip(data: bytes, *, limit: int = 60000) -> str:
    """Monta manifesto enxuto dos arquivos do ZIP e pequenos trechos iniciais sem estourar tokens."""
    entries, ignored = extract_safe_zip(data)
    lines = [f"Pacote ZIP validado com {len(entries)} arquivo(s)" + (f" ({len(ignored)} metadado(s) do sistema ignorado(s))" if ignored else "") + ":"]
    for idx, e in enumerate(entries, start=1):
        lines.append(f"[{idx}] {e['path']} ({e['kind']}, {e['media_type']}, {_fmt_size(e['size'])})")

    if _looks_like_signature_package(entries):
        imgs = [e["path"] for e in entries if e["kind"] == "image"]
        lines.append("")
        lines.append(
            f"[Detecção automática de assinatura de e-mail: contém HTML/texto e {len(imgs)} imagem(ns). "
            "Para importar como assinatura do Outlook com todas as imagens convertidas para CID sem alterar o HTML original, "
            "chame diretamente outlook_salvar_assinatura(arquivo_id='<id_deste_zip>') para exibir a prévia visual e pedir confirmação.]"
        )

    lines.append("")
    lines.append("Prévia de conteúdos textuais (para ler qualquer arquivo completo do ZIP, use ler_anexo com arquivo_id e caminho_interno='<caminho>'):")
    excerpt_budget = min(10000, max(2000, limit // 3))
    used = 0
    for e in entries:
        if e["kind"] == "image" or used >= excerpt_budget:
            continue
        try:
            text = file_store._extract(e["kind"], e["media_type"], e["data"], 1500)
        except file_store.FileRejected:
            text = ""
        if not text:
            continue
        snippet = text[: min(1000, excerpt_budget - used)].strip()
        if snippet:
            lines.append(f"\n--- {e['path']} ---\n{snippet}")
            used += len(snippet)
    return "\n".join(lines)[:limit]


def read_zip_entry(data: bytes, inner_path: str, *, limit: int = 60000) -> dict:
    """Lê com segurança um arquivo específico de dentro de um ZIP validado."""
    entries, _ = extract_safe_zip(data)
    target = _validate_member_path(inner_path)
    match = next((e for e in entries if e["path"] == target), None)
    if match is None:
        match = next((e for e in entries if e["path"].casefold() == target.casefold()), None)
    if match is None:
        available = ", ".join(e["path"] for e in entries[:25])
        raise file_store.FileRejected(f"Arquivo '{target}' não encontrado no ZIP. Disponíveis: {available}")
    if match["kind"] == "image":
        texto = f"[Imagem {match['name']} ({match['media_type']}, {_fmt_size(match['size'])})]"
    else:
        texto = file_store._extract(match["kind"], match["media_type"], match["data"], limit)
    return {
        "caminho_interno": match["path"],
        "tipo": match["kind"],
        "media_type": match["media_type"],
        "tamanho": match["size"],
        "texto": texto,
    }
