"""Normalização de texto, códigos e números usada por todos os adaptadores (sem efeitos colaterais)."""
from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from decimal import Decimal, InvalidOperation

from app.services.dimensional_csv import valid_gtin

MOJIBAKE = re.compile(r"Ã[\x80-\xbf§£¡­©ª³µº¢¤¨°±´¹½¾¶·]|â€|Â[\xa0-\xbf]")


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def fix_mojibake(value: str) -> tuple[str, bool]:
    """Repara UTF-8 lido como Latin-1 ("EspecificaÃ§Ãµes"). Devolve (texto, reparado?); nunca perde o original."""
    if not value or not MOJIBAKE.search(value):
        return value, False
    try:
        repaired = value.encode("cp1252", errors="strict").decode("utf-8", errors="strict")
        return repaired, True
    except (UnicodeEncodeError, UnicodeDecodeError):
        pieces, changed = [], False
        for part in re.split(r"(\s+)", value):          # repara trecho a trecho quando o texto mistura codificações
            try:
                fixed = part.encode("cp1252").decode("utf-8")
                changed |= fixed != part
                pieces.append(fixed)
            except (UnicodeEncodeError, UnicodeDecodeError):
                pieces.append(part)
        return "".join(pieces), changed


def clean_text(value) -> str:
    """Texto legível: entidades HTML, _x000D_ do Excel, NBSP, tags e espaços repetidos."""
    text = "" if value is None else str(value)
    text = text.replace("_x000D_", "\n")
    text = html.unescape(html.unescape(text))
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace(" ", " ").replace(" ", " ")
    return re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()


def plain(value) -> str:
    """Minúsculo, sem acentos, só letras/dígitos separados por espaço (para busca e regras de título)."""
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def plain_keep(value) -> str:
    """Como ``plain``, preservando / > . , + - (caminhos de categoria e regras de título dos pacotes)."""
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9/>.,+\-]+", " ", text).split())


def compact(value) -> str:
    return re.sub(r"[^a-z0-9]", "", plain(value))


def decimal_or_none(value) -> Decimal | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d{1,3}(\.\d{3})+,\d+", text):          # 1.234,56
        text = text.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d+,\d+", text):                        # 12,50
        text = text.replace(",", ".")
    if not re.fullmatch(r"-?\d+(\.\d+)?", text):
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def gtin_status(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return "ausente"
    if not value.isdigit():
        return "formato_invalido"
    return "valido" if valid_gtin(value) else "digito_invalido"


SCIENTIFIC = re.compile(r"^[+-]?(?:\d+(?:[,.]\d*)?|[,.]\d+)[Ee][+-]?\d+$")
