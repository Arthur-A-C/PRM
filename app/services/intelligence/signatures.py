"""Assinaturas individuais de e-mail para Outlook / Microsoft Graph no PRM Intelligence.

- Importação assistida a partir de mensagens dos Itens Enviados (sem armazenar o corpo do e-mail original) ou de
  anexos `.htm`/`.html`/`.txt` enviados no chat.
- Sanitização HTML por allowlist mantendo a formatação visual original do Outlook (fontes, cores, tabelas, links e
  logotipos `cid:`), bloqueando scripts, manipuladores `on*`, CSS perigoso e carregamento automático de imagens
  externas não confiáveis.
- Inclusão determinística (custo zero de tokens) no envio e resposta de e-mails, com prevenção de duplicidade e
  isolamento estrito por organização, usuário e conta Microsoft.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import re
import secrets
import uuid
from datetime import timezone
from html import escape, unescape
from html.parser import HTMLParser
from typing import Literal

from pydantic import Field
from sqlalchemy import delete, func, select

from app.models.intelligence import (
    IntelligenceEmailSignature,
    IntelligenceEmailSignatureAsset,
    IntelligenceExternalAccount,
    IntelligenceFile,
)
from app.services.intelligence import files as file_store
from app.services.intelligence.tools import Args, Tool, ToolError

MAX_ASSETS = 20
MAX_ASSET_BYTES = 2 * 1024 * 1024
MAX_TOTAL_ASSET_BYTES = 8 * 1024 * 1024
MAX_HTML_CHARS = 120_000

DROP_WITH_CONTENT = frozenset({
    "script", "style", "head", "iframe", "object", "embed", "form", "input",
    "button", "textarea", "select", "svg", "math", "link", "meta", "base",
    "noscript", "template", "applet", "frame", "frameset", "xml",
})
VOID_TAGS = frozenset({"br", "hr", "img", "col"})
ALLOWED_TAGS = frozenset({
    "div", "p", "span", "br", "hr", "table", "thead", "tbody", "tfoot",
    "tr", "td", "th", "colgroup", "col", "a", "b", "strong", "i", "em",
    "u", "s", "small", "sub", "sup", "font", "img", "ul", "ol", "li",
    "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "center",
})
COMMON_ATTRS = frozenset({"style", "align", "valign", "width", "height", "dir", "class"})
TAG_ATTRS = {
    "table": frozenset({"border", "cellpadding", "cellspacing", "bgcolor"}),
    "td": frozenset({"colspan", "rowspan", "bgcolor", "nowrap"}),
    "th": frozenset({"colspan", "rowspan", "bgcolor", "nowrap"}),
    "tr": frozenset({"bgcolor"}),
    "font": frozenset({"color", "face", "size"}),
    "a": frozenset({"href", "title", "target", "rel"}),
    "img": frozenset({"src", "alt", "border", "title", "data-prm-cid"}),
}
SAFE_CSS_PROPS = frozenset({
    "color", "background-color", "background", "font", "font-family", "font-size",
    "font-weight", "font-style", "font-variant", "line-height", "letter-spacing",
    "text-align", "text-decoration", "text-transform", "vertical-align", "white-space",
    "margin", "margin-top", "margin-right", "margin-bottom", "margin-left",
    "padding", "padding-top", "padding-right", "padding-bottom", "padding-left",
    "border", "border-top", "border-right", "border-bottom", "border-left",
    "border-collapse", "border-spacing", "border-radius", "width", "max-width",
    "min-width", "height", "max-height", "display",
})
CSS_DANGEROUS = re.compile(r"(?:url\s*\(|expression\s*\(|javascript:|vbscript:|@import|behavior\s*:|-moz-binding)", re.I)
SAFE_HREF = re.compile(r"^(?:https?://|mailto:|tel:)", re.I)
DATA_IMG_RE = re.compile(r"^data:(image/(?:png|jpeg|jpg|gif|webp));base64,([A-Za-z0-9+/=\s]+)$", re.I)
CID_REF_RE = re.compile(r"""(?:src\s*=\s*["']?\s*cid:|cid:)([^\s"'<>)]+)""", re.I)


def _detect_image_type(raw: bytes) -> str | None:
    for magic, media in file_store.IMAGE_MAGIC.items():
        if raw.startswith(magic):
            return media
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _norm_cid(value: str) -> str:
    return (value or "").strip().strip("<>").strip()


def _sanitize_style(raw: str) -> str:
    if not raw:
        return ""
    kept = []
    for part in raw.split(";"):
        if ":" not in part:
            continue
        prop, val = part.split(":", 1)
        prop_l = prop.strip().lower()
        val_s = re.sub(r"[\x00-\x1f\x7f]", " ", val).strip()
        if not val_s or prop_l not in SAFE_CSS_PROPS:
            continue
        if CSS_DANGEROUS.search(val_s):
            continue
        kept.append(f"{prop_l}:{val_s}")
    return ";".join(kept)


class _SignatureHTMLSanitizer(HTMLParser):
    def __init__(self, *, allow_data_images: bool = True):
        super().__init__(convert_charrefs=False)
        self.allow_data_images = allow_data_images
        self.out: list[str] = []
        self.skip_depth = 0
        self.data_assets: list[dict] = []
        self.warnings: list[str] = []
        self._seen_external_warning = False

    def handle_starttag(self, tag: str, attrs):
        t = tag.lower()
        if self.skip_depth:
            if t not in VOID_TAGS:
                self.skip_depth += 1
            return
        if t in DROP_WITH_CONTENT:
            if t not in VOID_TAGS:
                self.skip_depth = 1
            return
        if t not in ALLOWED_TAGS:
            return
        self._emit_tag(t, attrs, self_closing=(t in VOID_TAGS))

    def handle_startendtag(self, tag: str, attrs):
        t = tag.lower()
        if self.skip_depth or t in DROP_WITH_CONTENT or t not in ALLOWED_TAGS:
            return
        self._emit_tag(t, attrs, self_closing=(t in VOID_TAGS))
        if t not in VOID_TAGS:
            self.out.append(f"</{t}>")

    def handle_endtag(self, tag: str):
        t = tag.lower()
        if self.skip_depth:
            if t not in VOID_TAGS:
                self.skip_depth = max(0, self.skip_depth - 1)
            return
        if t in ALLOWED_TAGS and t not in VOID_TAGS:
            self.out.append(f"</{t}>")

    def handle_data(self, data: str):
        if not self.skip_depth:
            self.out.append(escape(data, quote=False))

    def handle_entityref(self, name: str):
        if not self.skip_depth:
            self.out.append(f"&{name};")

    def handle_charref(self, name: str):
        if not self.skip_depth:
            self.out.append(f"&#{name};")

    def _emit_tag(self, tag: str, attrs, *, self_closing: bool):
        allowed = COMMON_ATTRS | TAG_ATTRS.get(tag, frozenset())
        rendered = []
        if tag == "img":
            src_val = next((v or "" for k, v in attrs if k.lower() == "src"), "").strip()
            resolved_src = self._resolve_img_src(src_val)
            if not resolved_src:
                return
            rendered.append(f'src="{escape(resolved_src, quote=True)}"')
        href_ok = False
        for k, v in attrs:
            kl = k.lower()
            if kl.startswith("on") or kl not in allowed:
                continue
            val = (v or "").strip()
            if tag == "img" and kl == "src":
                continue
            if kl == "style":
                clean_css = _sanitize_style(val)
                if clean_css:
                    rendered.append(f'style="{escape(clean_css, quote=True)}"')
                continue
            if kl == "href" and tag == "a":
                clean_href = re.sub(r"[\x00-\x20]", "", val)
                if SAFE_HREF.match(clean_href):
                    rendered.append(f'href="{escape(clean_href, quote=True)}"')
                    href_ok = True
                continue
            if tag == "a" and kl in ("target", "rel"):
                continue
            if kl == "class":
                # Mantém apenas nomes simples sem prefixos perigosos
                classes = " ".join(re.findall(r"[A-Za-z0-9_-]{1,40}", val)[:6])
                if classes:
                    rendered.append(f'class="{classes}"')
                continue
            if len(val) <= 300:
                rendered.append(f'{kl}="{escape(val, quote=True)}"')
        if tag == "a" and href_ok:
            rendered.append('target="_blank"')
            rendered.append('rel="noopener noreferrer"')
        attrs_str = (" " + " ".join(rendered)) if rendered else ""
        self.out.append(f"<{tag}{attrs_str}>")

    def _resolve_img_src(self, src_val: str) -> str | None:
        if src_val.lower().startswith("cid:"):
            cid = _norm_cid(src_val[4:])
            return f"cid:{cid}" if cid else None
        m = DATA_IMG_RE.match(src_val)
        if m and self.allow_data_images:
            b64_clean = re.sub(r"\s+", "", m.group(2))
            try:
                raw = base64.b64decode(b64_clean, validate=True)
            except (binascii.Error, ValueError):
                return None
            detected = _detect_image_type(raw)
            if not detected or len(raw) > MAX_ASSET_BYTES or len(self.data_assets) >= MAX_ASSETS:
                return None
            digest = hashlib.sha256(raw).hexdigest()
            ext = detected.split("/")[-1].replace("jpeg", "jpg")
            cid = f"sigimg-{digest[:12]}@prm.local"
            if not any(a["content_id"] == cid for a in self.data_assets):
                self.data_assets.append({
                    "content_id": cid,
                    "name": f"logo-{digest[:8]}.{ext}",
                    "content_type": detected,
                    "content_base64": base64.b64encode(raw).decode("ascii"),
                    "size": len(raw),
                    "sha256": digest,
                    "is_inline": True,
                })
            return f"cid:{cid}"
        if src_val and not self._seen_external_warning:
            self._seen_external_warning = True
            self.warnings.append("Imagem externa removida por segurança (apenas imagens inline cid ou enviadas diretamente são mantidas).")
        return None


def sanitize_signature_html(raw_html: str, *, allow_data_images: bool = True) -> tuple[str, list[dict], list[str]]:
    parser = _SignatureHTMLSanitizer(allow_data_images=allow_data_images)
    parser.feed((raw_html or "")[:MAX_HTML_CHARS])
    parser.close()
    cleaned = "".join(parser.out).strip()
    return cleaned, parser.data_assets, parser.warnings


def html_to_plain(raw_html: str) -> str:
    if not raw_html:
        return ""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>|</(?:p|div|tr|li|h[1-6])>", "\n", text, flags=re.I)
    text = re.sub(r"</t[dh]>", " | ", text, flags=re.I)
    text = unescape(re.sub(r"<[^>]+>", "", text)).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def text_to_safe_html(plain_text: str) -> str:
    blocks = []
    for para in re.split(r"\n{2,}", (plain_text or "").replace("\r\n", "\n").strip()):
        lines_html = "<br>".join(escape(line) for line in para.split("\n"))
        blocks.append(f'<p style="margin:0 0 10px 0;">{lines_html}</p>')
    return "\n".join(blocks)


def _extract_cids(html_text: str) -> list[str]:
    seen, out = set(), []
    for raw in CID_REF_RE.findall(html_text or ""):
        cid = _norm_cid(raw)
        if cid and cid.casefold() not in seen:
            seen.add(cid.casefold())
            out.append(cid)
    return out


# ------------------------------------------------------------------------------------------------ extração de Itens Enviados

QUOTED_MARKERS = (
    re.compile(r"""<div\b[^>]*id\s*=\s*["']?(?:appendonsend|divRplyFwdMsg)["']?""", re.I),
    re.compile(r"""<div\b[^>]*class\s*=\s*["'][^"']*(?:OutlookMessageHeader|gmail_quote|yahoo_quoted)[^"']*["']""", re.I),
    re.compile(r"""<blockquote\b""", re.I),
    re.compile(r"""<hr\b[^>]*>\s*<div[^>]*>\s*<b>\s*(?:De|From|Enviado|Sent|Para|To)\s*:</b>""", re.I | re.S),
    re.compile(r"""-{4,}\s*(?:Mensagem Original|Original Message|Forwarded message)\s*-{4,}""", re.I),
    re.compile(r"""_{15,}\s*(?:<br\s*/?>|\r?\n)\s*(?:<[^>]+>)*\s*(?:De|From)\s*:""", re.I),
)


def _strip_quoted_history(html_text: str) -> str:
    cut = len(html_text)
    for rx in QUOTED_MARKERS:
        m = rx.search(html_text)
        if m and m.start() < cut:
            cut = m.start()
    return html_text[:cut]


class _BalancedBlockExtractor(HTMLParser):
    """Extrai o primeiro elemento completo cujo id ou class coincida com marcador explícito de assinatura."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.capturing = False
        self.depth = 0
        self.chunks: list[str] = []
        self.found: str = ""

    def _matches(self, attrs) -> bool:
        for k, v in attrs:
            kl = k.lower()
            vl = (v or "").lower()
            if kl == "id" and vl in ("signature", "x_signature", "ms-outlook-mobile-signature"):
                return True
            if kl == "class" and any(tok in vl.split() for tok in ("gmail_signature", "signature", "email-signature")):
                return True
            if kl == "data-smartmail" and "signature" in vl:
                return True
        return False

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        raw = self.get_starttag_text() or f"<{tag}>"
        if not self.capturing and not self.found and t in ("div", "table", "section", "p") and self._matches(attrs):
            self.capturing = True
            self.depth = 1
            self.chunks = [raw]
            return
        if self.capturing:
            self.chunks.append(raw)
            if t not in VOID_TAGS:
                self.depth += 1

    def handle_startendtag(self, tag, attrs):
        if self.capturing:
            self.chunks.append(self.get_starttag_text() or f"<{tag}/>")

    def handle_endtag(self, tag):
        if self.capturing:
            self.chunks.append(f"</{tag}>")
            if tag.lower() not in VOID_TAGS:
                self.depth -= 1
                if self.depth <= 0:
                    self.capturing = False
                    self.found = "".join(self.chunks)

    def handle_data(self, data):
        if self.capturing:
            self.chunks.append(data)

    def handle_entityref(self, name):
        if self.capturing:
            self.chunks.append(f"&{name};")

    def handle_charref(self, name):
        if self.capturing:
            self.chunks.append(f"&#{name};")


def _extract_top_blocks(html_fragment: str) -> list[str]:
    """Divide o trecho antes do histórico em blocos de topo mantendo tabelas/divs inteiros."""
    # Remove wrapper <html>/<body> externo se existir para enxergar os blocos internos
    body = re.search(r"<body\b[^>]*>(.*)</body>", html_fragment, flags=re.I | re.S)
    src = body.group(1) if body else html_fragment
    # Se todo o conteúdo estiver envolvido em um único <div> raiz (ex.: WordSection1), desembrulha uma vez
    stripped = src.strip()
    m_wrap = re.match(r"^<(div)\b[^>]*>(.*)</\1>\s*$", stripped, flags=re.I | re.S)
    if m_wrap:
        inner = m_wrap.group(2)
        if inner.count("<div") <= inner.count("</div>"):
            src = inner

    blocks: list[str] = []
    pos = 0
    tag_rx = re.compile(r"<(/?)(div|table|p|hr)\b[^>]*>", re.I)
    depth = 0
    block_tag = None
    block_start = None
    for m in tag_rx.finditer(src):
        is_close = bool(m.group(1))
        t = m.group(2).lower()
        if depth == 0 and not is_close:
            if m.start() > pos and src[pos:m.start()].strip():
                blocks.append(src[pos:m.start()])
            if t == "hr":
                blocks.append(m.group(0))
                pos = m.end()
            else:
                block_tag = t
                block_start = m.start()
                depth = 1
        elif depth > 0 and t == block_tag:
            depth += -1 if is_close else 1
            if depth == 0:
                blocks.append(src[block_start:m.end()])
                pos = m.end()
    if pos < len(src) and src[pos:].strip():
        blocks.append(src[pos:])
    return [b for b in blocks if html_to_plain(b) or CID_REF_RE.search(b)]


def _signature_score(block_html: str, *, user_email: str, user_name: str) -> int:
    text = html_to_plain(block_html)
    lower = text.casefold()
    score = 0
    if CID_REF_RE.search(block_html):
        score += 3
    if user_email and user_email.casefold() in lower:
        score += 3
    if user_name:
        parts = [p.casefold() for p in user_name.split() if len(p) >= 3]
        if parts and sum(1 for p in parts if p in lower) >= min(2, len(parts)):
            score += 2
    if re.search(r"(?:\+?55|\(\d{2}\)|\b(?:tel|fone|cel|whatsapp)\b[:\s]*\d)", lower):
        score += 2
    if re.search(r"https?://|www\.|[a-z0-9-]+\.(?:com|ind|net|org)(?:\.br)?", lower):
        score += 1
    if "<table" in block_html.lower():
        score += 1
    if any(w in lower for w in ("engenharia", "comercial", "diretoria", "portwell", "choice", "sag", "ltda")):
        score += 1
    # Parágrafos longos de corpo sem contato dificilmente são assinatura
    if len(text) > 500 and score < 4:
        return 0
    return score


SIGNOFF_RE = re.compile(r"^(?:atenciosamente|att\.?|cordialmente|abraços?|obrigad[oa]|grato|regards|best regards|sincerely)[,!\s.]*$", re.I)


def _isolate_signature_html(raw_html: str, *, user_email: str, user_name: str) -> tuple[str, str]:
    """Retorna (signature_html, confianca: 'alta' | 'media' | 'baixa')."""
    top = _strip_quoted_history(raw_html or "")
    if not top.strip():
        return "", "baixa"

    # 1) Marcador explícito do Outlook / Webmail (#Signature, .gmail_signature)
    explicit = _BalancedBlockExtractor()
    explicit.feed(top)
    explicit.close()
    if explicit.found and (html_to_plain(explicit.found) or CID_REF_RE.search(explicit.found)):
        return explicit.found, "alta"

    # 2) Delimitador RFC "-- " no HTML ou após <hr>
    rfc = re.split(r"(?:^|<br\s*/?>|<p[^>]*>)\s*--\s*(?:<br\s*/?>|</p>|\n)", top, maxsplit=1, flags=re.I)
    if len(rfc) == 2 and (html_to_plain(rfc[1]) or CID_REF_RE.search(rfc[1])):
        return rfc[1], "alta"

    # 3) Blocos inferiores com sinais reais de assinatura
    blocks = _extract_top_blocks(top)
    if not blocks:
        return "", "baixa"
    scores = [_signature_score(b, user_email=user_email, user_name=user_name) for b in blocks]
    # Procura do fim para o começo uma sequência contígua com pontuação de assinatura
    sig_indices: list[int] = []
    for idx in range(len(blocks) - 1, -1, -1):
        txt = html_to_plain(blocks[idx]).strip()
        if blocks[idx].lower().startswith("<hr"):
            if sig_indices:
                break
            continue
        if scores[idx] >= 2:
            sig_indices.append(idx)
        elif sig_indices and SIGNOFF_RE.match(txt):
            sig_indices.append(idx)
            break
        elif sig_indices and len(txt) <= 80 and scores[idx] >= 1:
            sig_indices.append(idx)
        elif sig_indices:
            break
        elif SIGNOFF_RE.match(txt):
            # Saudações isoladas sem bloco de contato abaixo não bastam sozinhas
            continue
        elif len(sig_indices) == 0 and len(blocks) - idx > 4:
            break
    if sig_indices:
        sig_indices.reverse()
        # Confiança alta se houver contato/cid/tabela claro, média se pontuação total modesta
        best = max(scores[i] for i in sig_indices)
        total = sum(scores[i] for i in sig_indices)
        # Se toda a mensagem tem apenas 1 bloco sem contato claro, não arrisca apagar corpo do e-mail
        if len(blocks) == 1 and best < 3:
            return "", "baixa"
        joined = "\n".join(blocks[i] for i in sig_indices)
        conf = "alta" if (best >= 3 or total >= 4) else "media"
        return joined, conf
    return "", "baixa"


def _filter_inline_assets(raw_attachments: list[dict], referenced_cids: list[str]) -> tuple[list[dict], list[str]]:
    wanted = {c.casefold() for c in referenced_cids}
    if not wanted:
        return [], []
    by_cid = {}
    warnings = []
    for att in raw_attachments or []:
        if not isinstance(att, dict):
            continue
        if att.get("@odata.type") and "fileAttachment" not in str(att.get("@odata.type")):
            continue
        cid = _norm_cid(att.get("contentId") or "")
        if not cid or cid.casefold() not in wanted:
            continue
        if cid.casefold() in by_cid:
            continue
        b64 = re.sub(r"\s+", "", att.get("contentBytes") or "")
        if not b64:
            continue
        try:
            raw = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            warnings.append(f"Imagem inline ignorada (base64 inválido): {att.get('name') or cid}.")
            continue
        detected = _detect_image_type(raw)
        if not detected:
            warnings.append(f"Anexo inline ignorado (não é imagem suportada): {att.get('name') or cid}.")
            continue
        if len(raw) > MAX_ASSET_BYTES:
            warnings.append(f"Imagem inline maior que 2 MB ignorada: {att.get('name') or cid}.")
            continue
        by_cid[cid.casefold()] = {
            "content_id": cid,
            "name": (att.get("name") or f"{cid}.{detected.split('/')[-1]}")[:255],
            "content_type": detected,
            "content_base64": base64.b64encode(raw).decode("ascii"),
            "size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "is_inline": True,
        }
    assets = list(by_cid.values())[:MAX_ASSETS]
    total = 0
    kept = []
    for a in assets:
        if total + a["size"] > MAX_TOTAL_ASSET_BYTES:
            warnings.append(f"Limite de imagens na assinatura (5 MB) atingido; {a['name']} omitida.")
            break
        total += a["size"]
        kept.append(a)
    return kept, warnings


def extract_signature_from_message(
    raw_content: str,
    content_type: str,
    raw_attachments: list[dict] | None = None,
    *,
    user_email: str = "",
    user_name: str = "",
) -> dict:
    """Isola e sanitiza apenas a assinatura do funcionário em um e-mail enviado."""
    is_html = (content_type or "html").strip().lower() == "html"
    source_html = raw_content if is_html else text_to_safe_html(raw_content)
    isolated, conf = _isolate_signature_html(source_html, user_email=user_email, user_name=user_name)
    if not isolated or conf == "baixa":
        return {
            "detectada": False,
            "confianca": "baixa",
            "html": "",
            "texto": "",
            "assets": [],
            "avisos": ["Não foi possível identificar automaticamente o bloco da assinatura nesta mensagem."],
        }
    clean_html, data_assets, san_warnings = sanitize_signature_html(isolated)
    cids = _extract_cids(clean_html)
    att_assets, att_warnings = _filter_inline_assets(raw_attachments or [], cids)
    # Combina ativos inline vindos do Graph com eventuais data:image convertidos em cid
    by_cid = {a["content_id"].casefold(): a for a in att_assets}
    for da in data_assets:
        by_cid.setdefault(da["content_id"].casefold(), da)
    assets = list(by_cid.values())[:MAX_ASSETS]
    plain = html_to_plain(clean_html)
    if not plain and not assets:
        return {
            "detectada": False,
            "confianca": "baixa",
            "html": "",
            "texto": "",
            "assets": [],
            "avisos": ["O bloco detectado ficou vazio após a sanitização."],
        }
    return {
        "detectada": True,
        "confianca": conf,
        "html": clean_html,
        "texto": plain,
        "assets": assets,
        "avisos": [*san_warnings, *att_warnings],
    }


# ------------------------------------------------------------------------------------------------ prévia isolada e composição

def _replace_cid_with_data_uri(html_fragment: str, assets: list[dict]) -> str:
    by_cid = {(_norm_cid(a["content_id"]).casefold()): a for a in assets or [] if a.get("content_base64")}
    if not by_cid:
        return html_fragment

    def repl(match):
        cid = _norm_cid(match.group(2)).casefold()
        asset = by_cid.get(cid)
        if not asset:
            return match.group(0)
        return f'{match.group(1)}data:{asset["content_type"]};base64,{asset["content_base64"]}'

    return re.sub(r"""(src\s*=\s*["']?)cid:([^"'\s>]+)""", repl, html_fragment, flags=re.I)


def build_preview_doc(body_html: str, signature_html: str, assets: list[dict]) -> str:
    """Documento HTML autocontido para prévia em iframe sandboxed (`default-src 'none'; img-src data:; style-src 'unsafe-inline'`)."""
    merged = ""
    if body_html:
        merged += f'<div class="prm-mail-body">{body_html}</div>'
    if signature_html:
        rendered_sig = _replace_cid_with_data_uri(signature_html, assets)
        sep = '<div style="margin-top:14px;padding-top:10px;border-top:1px solid #e2e8f0;">' if body_html else "<div>"
        merged += f"{sep}{rendered_sig}</div>"
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; img-src data:; style-src 'unsafe-inline';\">"
        "<style>html,body{margin:0;padding:10px 12px;background:#ffffff;color:#111827;"
        "font-family:Calibri,Arial,sans-serif;font-size:13px;line-height:1.45;word-break:break-word;}"
        "img{max-width:100%;height:auto;}</style></head><body>"
        f"{merged}</body></html>"
    )


def _strip_trailing_text_signature(body_text: str, sig_text: str) -> tuple[str, bool]:
    """Remove cópia acidental da assinatura em texto puro ao final de ``body_text`` para evitar duplicidade."""
    sig_lines = [re.sub(r"\s+", " ", ln).strip().casefold() for ln in (sig_text or "").splitlines() if ln.strip()]
    if len(sig_lines) < 2:
        return body_text, False
    body_lines = (body_text or "").replace("\r\n", "\n").splitlines()
    while body_lines and not body_lines[-1].strip():
        body_lines.pop()
    tail_norm = [(i, re.sub(r"\s+", " ", ln).strip().casefold()) for i, ln in enumerate(body_lines) if ln.strip()]
    if not tail_norm:
        return body_text, False
    sig_set = set(sig_lines)
    matched_idx = []
    for idx, norm in reversed(tail_norm):
        if norm in sig_set or (len(norm) >= 6 and any(norm in s or s in norm for s in sig_set)):
            matched_idx.append(idx)
        elif matched_idx:
            break
        else:
            break
    if len(matched_idx) >= 2:
        cut = min(matched_idx)
        trimmed = "\n".join(body_lines[:cut]).rstrip()
        if trimmed:
            return trimmed, True
    return body_text, False


def asset_to_dict(asset: IntelligenceEmailSignatureAsset) -> dict:
    return {
        "content_id": asset.content_id,
        "name": asset.name,
        "content_type": asset.content_type,
        "content_base64": asset.content_base64,
        "size": asset.size,
        "sha256": asset.sha256,
        "is_inline": asset.is_inline,
    }


def graph_inline_attachment(asset: IntelligenceEmailSignatureAsset | dict) -> dict:
    d = asset if isinstance(asset, dict) else asset_to_dict(asset)
    return {
        "@odata.type": "#microsoft.graph.fileAttachment",
        "name": d["name"],
        "contentType": d["content_type"],
        "contentBytes": d["content_base64"],
        "isInline": True,
        "contentId": d["content_id"],
    }


def compose_email_html(
    body_text: str,
    signature: IntelligenceEmailSignature | None,
    assets: list[IntelligenceEmailSignatureAsset],
) -> tuple[str, list[dict], bool, bool]:
    """Monta corpo HTML seguro + anexa assinatura + inline attachments sem duplicidade.

    Retorna ``(final_html, graph_inline_attachments, signature_included, stripped_plain_dup)``.
    """
    raw = body_text or ""
    if signature is None or not (signature.html_body or signature.text_body):
        return text_to_safe_html(raw), [], False, False
    marker = signature.marker_token or str(signature.id)
    if 'data-prm-signature="1"' in raw or (marker and marker in raw):
        return raw if "<" in raw else text_to_safe_html(raw), [graph_inline_attachment(a) for a in assets], True, False
    cleaned_body, stripped = _strip_trailing_text_signature(raw, signature.text_body)
    body_html = text_to_safe_html(cleaned_body)
    sig_html = signature.html_body or text_to_safe_html(signature.text_body)
    final_html = (
        f"{body_html}\n"
        f'<div data-prm-signature="1" data-prm-sig-token="{escape(marker, quote=True)}" style="margin-top:16px;">'
        f"{sig_html}</div>"
    )
    inline_atts = [graph_inline_attachment(a) for a in assets if a.is_inline]
    return final_html, inline_atts, True, stripped


# ------------------------------------------------------------------------------------------------ persistência e escopo

def count_signatures(db, user) -> int:
    return db.scalar(
        select(func.count()).select_from(IntelligenceEmailSignature).where(
            IntelligenceEmailSignature.organization_id == user.organization_id,
            IntelligenceEmailSignature.user_id == user.id,
        )
    ) or 0


def signature_assets(db, user, signature_id) -> list[IntelligenceEmailSignatureAsset]:
    return list(db.scalars(
        select(IntelligenceEmailSignatureAsset).where(
            IntelligenceEmailSignatureAsset.organization_id == user.organization_id,
            IntelligenceEmailSignatureAsset.user_id == user.id,
            IntelligenceEmailSignatureAsset.signature_id == signature_id,
        ).order_by(IntelligenceEmailSignatureAsset.created_at)
    ))


def serialize_signature(db, user, sig: IntelligenceEmailSignature, *, with_preview_doc: bool = True) -> dict:
    assets = signature_assets(db, user, sig.id)
    asset_dicts = [asset_to_dict(a) for a in assets]
    out = {
        "id": str(sig.id),
        "nome": sig.name,
        "empresa": sig.company_label,
        "conta_email": sig.account_email,
        "usar_novos": sig.use_for_new,
        "usar_respostas": sig.use_for_replies,
        "incluir_automaticamente": sig.auto_include,
        "origem": sig.source_kind,
        "html": sig.html_body,
        "texto": sig.text_body,
        "imagens_inline": [{"nome": a.name, "content_id": a.content_id, "tipo": a.content_type, "tamanho": a.size} for a in assets],
    }
    if with_preview_doc:
        out["html_doc"] = build_preview_doc("", sig.html_body or text_to_safe_html(sig.text_body), asset_dicts)
    return out


def _default_signature_ids(db, user, account_email: str = "") -> tuple[uuid.UUID | None, uuid.UUID | None]:
    acct_email = (account_email or "").strip().casefold()
    if not acct_email:
        from app.services.intelligence import microsoft as ms
        acc = ms.account_for(db, user)
        acct_email = (acc.account_email if acc else "") or ""
    sig_new, _ = resolve_signature(db, user, account_email=acct_email, for_reply=False, auto_only=True)
    sig_rep, _ = resolve_signature(db, user, account_email=acct_email, for_reply=True, auto_only=True)
    return (sig_new.id if sig_new else None, sig_rep.id if sig_rep else None)


def list_signatures(db, user, *, with_preview_doc: bool = True, account_email: str = "") -> list[dict]:
    rows = list(db.scalars(
        select(IntelligenceEmailSignature).where(
            IntelligenceEmailSignature.organization_id == user.organization_id,
            IntelligenceEmailSignature.user_id == user.id,
        ).order_by(IntelligenceEmailSignature.updated_at.desc())
    ))
    def_new_id, def_rep_id = _default_signature_ids(db, user, account_email=account_email)
    items = []
    for r in rows:
        item = serialize_signature(db, user, r, with_preview_doc=with_preview_doc)
        item["padrao_novos"] = r.id == def_new_id
        item["padrao_respostas"] = r.id == def_rep_id
        items.append(item)
    return items


def get_signature(db, user, signature_id: uuid.UUID) -> IntelligenceEmailSignature:
    row = db.scalar(
        select(IntelligenceEmailSignature).where(
            IntelligenceEmailSignature.id == signature_id,
            IntelligenceEmailSignature.organization_id == user.organization_id,
            IntelligenceEmailSignature.user_id == user.id,
        )
    )
    if row is None:
        raise ToolError("Assinatura não encontrada para o seu usuário.")
    return row


def resolve_signature(
    db,
    user,
    *,
    account_email: str = "",
    for_reply: bool = False,
    signature_id: uuid.UUID | None = None,
    company_label: str = "",
    auto_only: bool = True,
) -> tuple[IntelligenceEmailSignature | None, list[IntelligenceEmailSignatureAsset]]:
    if signature_id is not None:
        row = get_signature(db, user, signature_id)
        return row, signature_assets(db, user, row.id)

    stmt = select(IntelligenceEmailSignature).where(
        IntelligenceEmailSignature.organization_id == user.organization_id,
        IntelligenceEmailSignature.user_id == user.id,
    )
    if auto_only:
        stmt = stmt.where(IntelligenceEmailSignature.auto_include.is_(True))
    if for_reply:
        stmt = stmt.where(IntelligenceEmailSignature.use_for_replies.is_(True))
    else:
        stmt = stmt.where(IntelligenceEmailSignature.use_for_new.is_(True))
    candidates = list(db.scalars(stmt.order_by(IntelligenceEmailSignature.updated_at.desc())))
    if not candidates:
        return None, []
    acct_l = (account_email or "").strip().casefold()
    comp_l = (company_label or "").strip().casefold()

    def _sig_ts(sig: IntelligenceEmailSignature) -> float:
        dt = sig.updated_at or sig.created_at
        if dt is None:
            return 0.0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()

    def rank(sig: IntelligenceEmailSignature) -> tuple[int, int, float, str]:
        s_acct = (sig.account_email or "").strip().casefold()
        s_comp = (sig.company_label or "").strip().casefold()
        acct_score = 2 if (acct_l and s_acct == acct_l) else (1 if not s_acct else -10)
        comp_score = 2 if (comp_l and s_comp == comp_l) else (1 if not s_comp else 0)
        return (acct_score, comp_score, _sig_ts(sig), str(sig.id))

    valid = [c for c in candidates if rank(c)[0] >= 0]
    if not valid:
        return None, []
    chosen = max(valid, key=rank)
    return chosen, signature_assets(db, user, chosen.id)


def _sig_ts_key(sig: IntelligenceEmailSignature) -> tuple[float, str]:
    dt = sig.updated_at or sig.created_at
    if dt is None:
        return (0.0, str(sig.id))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt.timestamp(), str(sig.id))


def _demote_competing_defaults(
    db,
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    winner: IntelligenceEmailSignature,
    others: list[IntelligenceEmailSignature] | None = None,
) -> int:
    """Garante no máximo 1 assinatura padrão automática por conta Microsoft, empresa e tipo de envio."""
    if not winner.auto_include or (not winner.use_for_new and not winner.use_for_replies):
        return 0
    w_acct = (winner.account_email or "").strip().casefold()
    w_comp = (winner.company_label or "").strip().casefold()
    candidates = others if others is not None else list(db.scalars(
        select(IntelligenceEmailSignature).where(
            IntelligenceEmailSignature.organization_id == organization_id,
            IntelligenceEmailSignature.user_id == user_id,
            IntelligenceEmailSignature.id != winner.id,
            IntelligenceEmailSignature.auto_include.is_(True),
        )
    ))
    demoted = 0
    for other in candidates:
        if other.id == winner.id or not other.auto_include:
            continue
        o_acct = (other.account_email or "").strip().casefold()
        o_comp = (other.company_label or "").strip().casefold()
        if o_acct != w_acct:
            continue
        if w_comp and o_comp and w_comp != o_comp:
            continue  # empresas distintas explícitas podem coexistir na mesma conta
        changed = False
        if winner.use_for_new and other.use_for_new:
            other.use_for_new = False
            changed = True
        if winner.use_for_replies and other.use_for_replies:
            other.use_for_replies = False
            changed = True
        if not other.use_for_new and not other.use_for_replies and other.auto_include:
            other.auto_include = False
            changed = True
        if changed:
            demoted += 1
    return demoted


def deduplicate_active_signatures(db, user=None) -> int:
    """Normaliza assinaturas legadas ativas mantendo apenas a mais recente como padrão por conta/tipo."""
    stmt = select(IntelligenceEmailSignature).where(IntelligenceEmailSignature.auto_include.is_(True))
    if user is not None:
        stmt = stmt.where(
            IntelligenceEmailSignature.organization_id == user.organization_id,
            IntelligenceEmailSignature.user_id == user.id,
        )
    rows = list(db.scalars(stmt))
    by_user: dict[tuple[uuid.UUID, uuid.UUID], list[IntelligenceEmailSignature]] = {}
    for r in rows:
        by_user.setdefault((r.organization_id, r.user_id), []).append(r)
    total_demoted = 0
    for (org_id, uid), group in by_user.items():
        ordered = sorted(group, key=_sig_ts_key, reverse=True)
        for idx, winner in enumerate(ordered):
            if winner.auto_include:
                total_demoted += _demote_competing_defaults(
                    db,
                    organization_id=org_id,
                    user_id=uid,
                    winner=winner,
                    others=ordered[idx + 1:],
                )
    if total_demoted:
        db.flush()
    return total_demoted


def _validate_asset_inputs(assets: list[dict] | None) -> list[dict]:
    out, total = [], 0
    for item in (assets or [])[:MAX_ASSETS]:
        cid = _norm_cid(item.get("content_id") or "")
        b64 = re.sub(r"\s+", "", item.get("content_base64") or "")
        if not cid or not b64:
            continue
        try:
            raw = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ToolError(f"Imagem inline inválida: {item.get('name') or cid}.") from exc
        detected = _detect_image_type(raw)
        if not detected:
            raise ToolError(f"Tipo de imagem inline não aceito para {item.get('name') or cid}. Use PNG, JPEG, GIF ou WEBP.")
        if len(raw) > MAX_ASSET_BYTES:
            raise ToolError(f"Imagem inline maior que 2 MB: {item.get('name') or cid}.")
        if total + len(raw) > MAX_TOTAL_ASSET_BYTES:
            raise ToolError("Total de imagens na assinatura excede 5 MB.")
        total += len(raw)
        out.append({
            "content_id": cid,
            "name": (item.get("name") or f"logo.{detected.split('/')[-1]}")[:255],
            "content_type": detected,
            "content_base64": base64.b64encode(raw).decode("ascii"),
            "size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "is_inline": True,
        })
    return out


def save_signature(
    db,
    user,
    *,
    name: str,
    html_body: str = "",
    text_body: str = "",
    assets: list[dict] | None = None,
    signature_id: uuid.UUID | None = None,
    account_email: str = "",
    company_label: str = "",
    use_for_new: bool = True,
    use_for_replies: bool = True,
    auto_include: bool = True,
    source_kind: str = "manual",
    source_message_ref: str = "",
) -> dict:
    clean_html, data_assets, warnings = sanitize_signature_html(html_body or "") if (html_body or "").strip() else ("", [], [])
    if not clean_html and (text_body or "").strip():
        clean_html = text_to_safe_html(text_body)
    if not clean_html:
        raise ToolError("Informe o conteúdo HTML ou em texto da assinatura.")
    plain = html_to_plain(clean_html) or (text_body or "").strip()

    merged_assets = _validate_asset_inputs([*(assets or []), *data_assets])
    if signature_id is not None:
        row = get_signature(db, user, signature_id)
    else:
        row = IntelligenceEmailSignature(
            organization_id=user.organization_id,
            user_id=user.id,
            marker_token=secrets.token_hex(12),
        )
        db.add(row)

    ms_account = db.scalar(
        select(IntelligenceExternalAccount).where(
            IntelligenceExternalAccount.user_id == user.id,
            IntelligenceExternalAccount.organization_id == user.organization_id,
            IntelligenceExternalAccount.provider == "microsoft",
        )
    )
    resolved_acct_email = (account_email or (ms_account.account_email if ms_account else "") or "").strip().casefold()
    row.account_id = ms_account.id if ms_account and (not resolved_acct_email or resolved_acct_email == (ms_account.account_email or "").casefold()) else None
    row.account_email = resolved_acct_email[:320]
    row.company_label = (company_label or "").strip()[:120]
    row.name = (name or "Principal").strip()[:160]
    row.html_body = clean_html
    row.text_body = plain
    row.use_for_new = bool(use_for_new)
    row.use_for_replies = bool(use_for_replies)
    row.auto_include = bool(auto_include)
    row.source_kind = source_kind[:30]
    row.source_message_ref = (source_message_ref or "")[:160]
    if not row.marker_token:
        row.marker_token = secrets.token_hex(12)
    db.flush()

    if assets is not None or data_assets or signature_id is None:
        db.execute(delete(IntelligenceEmailSignatureAsset).where(
            IntelligenceEmailSignatureAsset.signature_id == row.id,
            IntelligenceEmailSignatureAsset.user_id == user.id,
        ))
        seen_cid = set()
        for a in merged_assets:
            if a["content_id"].casefold() in seen_cid:
                continue
            seen_cid.add(a["content_id"].casefold())
            db.add(IntelligenceEmailSignatureAsset(
                organization_id=user.organization_id,
                user_id=user.id,
                signature_id=row.id,
                **a,
            ))
    _demote_competing_defaults(db, organization_id=user.organization_id, user_id=user.id, winner=row)
    db.commit()
    db.refresh(row)
    res = serialize_signature(db, user, row)
    if warnings:
        res["avisos"] = warnings
    return res


def update_signature_settings(
    db,
    user,
    signature_id: uuid.UUID,
    *,
    name: str | None = None,
    company_label: str | None = None,
    account_email: str | None = None,
    html_body: str | None = None,
    text_body: str | None = None,
    assets: list[dict] | None = None,
    use_for_new: bool | None = None,
    use_for_replies: bool | None = None,
    auto_include: bool | None = None,
) -> dict:
    row = get_signature(db, user, signature_id)
    if html_body is not None or text_body is not None or assets is not None:
        return save_signature(
            db,
            user,
            signature_id=row.id,
            name=name if name is not None else row.name,
            html_body=html_body if html_body is not None else row.html_body,
            text_body=text_body if text_body is not None else row.text_body,
            assets=assets if assets is not None else [asset_to_dict(a) for a in signature_assets(db, user, row.id)],
            account_email=account_email if account_email is not None else row.account_email,
            company_label=company_label if company_label is not None else row.company_label,
            use_for_new=row.use_for_new if use_for_new is None else use_for_new,
            use_for_replies=row.use_for_replies if use_for_replies is None else use_for_replies,
            auto_include=row.auto_include if auto_include is None else auto_include,
            source_kind=row.source_kind,
            source_message_ref=row.source_message_ref,
        )
    if name is not None and name.strip():
        row.name = name.strip()[:160]
    if company_label is not None:
        row.company_label = company_label.strip()[:120]
    if account_email is not None:
        row.account_email = account_email.strip().casefold()[:320]
    if use_for_new is not None:
        row.use_for_new = bool(use_for_new)
    if use_for_replies is not None:
        row.use_for_replies = bool(use_for_replies)
    if auto_include is not None:
        row.auto_include = bool(auto_include)
    _demote_competing_defaults(db, organization_id=user.organization_id, user_id=user.id, winner=row)
    db.commit()
    db.refresh(row)
    return serialize_signature(db, user, row)


def delete_signature(db, user, signature_id: uuid.UUID) -> dict:
    row = get_signature(db, user, signature_id)
    name = row.name
    db.execute(delete(IntelligenceEmailSignatureAsset).where(
        IntelligenceEmailSignatureAsset.signature_id == row.id,
        IntelligenceEmailSignatureAsset.user_id == user.id,
    ))
    db.delete(row)
    db.commit()
    return {"removida": True, "id": str(signature_id), "nome": name}


# ------------------------------------------------------------------------------------------------ integração Graph / anexos

def list_sent_items(ctx, *, limite: int = 12) -> dict:
    from app.services.intelligence import microsoft as ms
    data = ms.graph(ctx, "GET", "/me/mailFolders/sentitems/messages", params={
        "$top": max(1, min(limite, 25)),
        "$orderby": "sentDateTime desc",
        "$select": "id,subject,toRecipients,sentDateTime,hasAttachments,bodyPreview",
    })
    items = []
    for m in data.get("value", []):
        to_list = [ms._addr(x) for x in (m.get("toRecipients") or [])][:4]
        items.append({
            "id": m.get("id"),
            "assunto": m.get("subject") or "(sem assunto)",
            "para": to_list,
            "enviado_em": m.get("sentDateTime"),
            "tem_anexos": bool(m.get("hasAttachments")),
            "previa": (m.get("bodyPreview") or "")[:160],
        })
    return {"enviados": items}


def extract_from_sent_item(ctx, email_id: str) -> dict:
    from app.services.intelligence import microsoft as ms
    acct = ms.account_for(ctx.db, ctx.user)
    gid = ms._gid(email_id)
    msg = ms.graph(ctx, "GET", f"/me/messages/{gid}", params={
        "$select": "id,subject,from,body,hasAttachments,sentDateTime",
    })
    body = msg.get("body") or {}
    content = body.get("content") or ""
    ctype = body.get("contentType") or "HTML"
    raw_atts = []
    if msg.get("hasAttachments") or "cid:" in content.lower():
        att_data = ms.graph(ctx, "GET", f"/me/messages/{gid}/attachments", params={"$top": 30})
        raw_atts = att_data.get("value", []) or []
    # Não armazena o corpo do e-mail original; devolve apenas o bloco da assinatura extraída.
    extracted = extract_signature_from_message(
        content,
        ctype,
        raw_atts,
        user_email=(acct.account_email if acct else "") or ctx.user.email or "",
        user_name=(acct.account_name if acct else "") or ctx.user.name or "",
    )
    msg_ref = hashlib.sha256(email_id.encode("utf-8")).hexdigest()[:16]
    assets = extracted["assets"]
    preview_doc = build_preview_doc("", extracted["html"], assets) if extracted["detectada"] else ""
    return {
        "detectada": extracted["detectada"],
        "confianca": extracted["confianca"],
        "assunto_origem": msg.get("subject") or "",
        "referencia": msg_ref,
        "conta_email": (acct.account_email if acct else "") or "",
        "html": extracted["html"],
        "texto": extracted["texto"],
        "imagens_inline": [{"nome": a["name"], "content_id": a["content_id"], "tipo": a["content_type"], "tamanho": a["size"]} for a in assets],
        "assets": assets,
        "avisos": extracted["avisos"],
        "html_doc": preview_doc,
    }


def _parse_zip_config(entries: list[dict]) -> dict:
    """Lê arquivos JSON opcionais de configuração da assinatura dentro do ZIP (ex.: metadados e mapa cid -> imagem)."""
    import json
    cfg = {"nome": "", "empresa": "", "conta_email": "", "html_file": "", "path_to_cid": {}, "cid_to_path": {}}
    for e in entries:
        if e["ext"] != ".json" or e["size"] > 512 * 1024:
            continue
        try:
            obj = json.loads(file_store._decode(e["data"]))
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        cfg["nome"] = cfg["nome"] or str(obj.get("nome") or obj.get("name") or obj.get("assinatura") or "")[:160]
        cfg["empresa"] = cfg["empresa"] or str(obj.get("empresa") or obj.get("company") or "")[:120]
        cfg["conta_email"] = cfg["conta_email"] or str(obj.get("conta_email") or obj.get("email") or obj.get("account_email") or "")[:320]
        cfg["html_file"] = cfg["html_file"] or str(obj.get("html_file") or obj.get("html") or obj.get("arquivo_html") or "")
        for att in obj.get("attachments") or obj.get("anexos") or obj.get("imagens") or []:
            if not isinstance(att, dict):
                continue
            cid = _norm_cid(str(att.get("contentId") or att.get("content_id") or ""))
            ref = str(att.get("file") or att.get("path") or att.get("arquivo") or att.get("name") or "")
            if cid and ref:
                cfg["cid_to_path"][cid.casefold()] = ref
                cfg["path_to_cid"][ref.casefold()] = cid
        for k, v in (obj.get("cids") or obj.get("cid_map") or {}).items():
            if isinstance(k, str) and isinstance(v, str):
                ck, cv = _norm_cid(k), _norm_cid(v)
                if ck and cv:
                    cfg["cid_to_path"].setdefault(ck.casefold(), v)
                    cfg["path_to_cid"].setdefault(v.casefold(), ck)
    return cfg


def _index_zip_images(entries: list[dict]) -> tuple[dict, dict, dict]:
    from urllib.parse import unquote
    by_path, by_name, by_stem = {}, {}, {}
    for e in entries:
        if e["kind"] != "image":
            continue
        for candidate in (e["path"], unquote(e["path"])):
            by_path.setdefault(candidate.strip("./").casefold(), e)
        by_name.setdefault(e["name"].casefold(), e)
        by_name.setdefault(unquote(e["name"]).casefold(), e)
        by_stem.setdefault(e["name"].rsplit(".", 1)[0].casefold(), e)
    return by_path, by_name, by_stem


def _match_zip_image(ref: str, html_dir: str, by_path: dict, by_name: dict, by_stem: dict):
    from pathlib import PurePosixPath
    from urllib.parse import unquote
    clean = unquote((ref or "").split("?", 1)[0].split("#", 1)[0]).replace("\\", "/").strip()
    if not clean:
        return None
    candidates = []
    if html_dir:
        joined = "/".join(p for p in PurePosixPath(html_dir, clean).parts if p not in (".", ""))
        candidates.append(joined)
    candidates.append(clean.lstrip("./"))
    for c in candidates:
        hit = by_path.get(c.casefold())
        if hit:
            return hit
    base = clean.rsplit("/", 1)[-1]
    hit = by_name.get(base.casefold())
    if hit:
        return hit
    stem = base.rsplit(".", 1)[0]
    return by_stem.get(stem.casefold())


def extract_signature_from_zip(data: bytes, *, filename: str = "") -> dict:
    """Extrai assinatura HTML/RTF/TXT + imagens originais de um pacote ZIP convertido para CID inline."""
    from pathlib import PurePosixPath
    from app.services.intelligence import zip_archive
    entries, ignored = zip_archive.extract_safe_zip(data)
    cfg = _parse_zip_config(entries)
    by_path, by_name, by_stem = _index_zip_images(entries)
    warnings: list[str] = []

    html_entries = [e for e in entries if e["ext"] in (".html", ".htm")]
    chosen_html = None
    if cfg["html_file"] and html_entries:
        want = cfg["html_file"].replace("\\", "/").lstrip("./").casefold()
        chosen_html = next((e for e in html_entries if e["path"].casefold() == want or e["name"].casefold() == want), None)
    if chosen_html is None and html_entries:
        chosen_html = sorted(
            html_entries,
            key=lambda e: (
                0 if any(tok in e["name"].casefold() for tok in ("assinatura", "signature")) else 1,
                e["path"].count("/"),
                e["name"].casefold(),
            ),
        )[0]

    assets: list[dict] = []
    seen_cid: set[str] = set()

    def add_asset(entry: dict, desired_cid: str = "") -> str:
        digest = hashlib.sha256(entry["data"]).hexdigest()
        ext = entry["media_type"].split("/")[-1].replace("jpeg", "jpg")
        stem = re.sub(r"[^A-Za-z0-9._-]", "_", entry["name"].rsplit(".", 1)[0])[:32] or "img"
        cid = _norm_cid(desired_cid) or f"{stem}-{digest[:8]}@prm.local"
        if cid.casefold() not in seen_cid and len(assets) < MAX_ASSETS:
            seen_cid.add(cid.casefold())
            assets.append({
                "content_id": cid,
                "name": entry["name"],
                "content_type": entry["media_type"],
                "content_base64": base64.b64encode(entry["data"]).decode("ascii"),
                "size": entry["size"],
                "sha256": digest,
                "is_inline": True,
            })
        return cid

    if chosen_html is not None:
        raw_html = file_store._decode(chosen_html["data"])
        html_dir = str(PurePosixPath(chosen_html["path"]).parent)
        html_dir = "" if html_dir == "." else html_dir

        def rewrite_src(match):
            prefix, raw_src, suffix = match.group(1), unescape(match.group(2)).strip(), match.group(3)
            lower = raw_src.lower()
            if lower.startswith("data:"):
                return match.group(0)
            if lower.startswith("cid:"):
                cid_val = _norm_cid(raw_src[4:])
                mapped_ref = cfg["cid_to_path"].get(cid_val.casefold())
                img = (_match_zip_image(mapped_ref, html_dir, by_path, by_name, by_stem) if mapped_ref else None) \
                    or _match_zip_image(cid_val.split("@", 1)[0], html_dir, by_path, by_name, by_stem)
                if img:
                    final_cid = add_asset(img, cid_val)
                    return f"{prefix}cid:{final_cid}{suffix}"
                return match.group(0)
            if lower.startswith(("http://", "https://")):
                return match.group(0)
            img = _match_zip_image(raw_src, html_dir, by_path, by_name, by_stem)
            if img:
                hint_cid = cfg["path_to_cid"].get(img["path"].casefold()) or cfg["path_to_cid"].get(img["name"].casefold()) or ""
                final_cid = add_asset(img, hint_cid)
                return f"{prefix}cid:{final_cid}{suffix}"
            warnings.append(f"Imagem referenciada no HTML não encontrada no ZIP: {raw_src[:120]}.")
            return match.group(0)

        rewritten = re.sub(r"""(<img\b[^>]*\bsrc\s*=\s*["']?)([^"'\s>]+)(["']?)""", rewrite_src, raw_html, flags=re.I)
        clean_html, data_assets, san_warn = sanitize_signature_html(rewritten)
        warnings.extend(san_warn)
        for da in data_assets:
            if da["content_id"].casefold() not in seen_cid and len(assets) < MAX_ASSETS:
                seen_cid.add(da["content_id"].casefold())
                assets.append(da)
        plain = html_to_plain(clean_html)
    else:
        txt_entries = [e for e in entries if e["ext"] in (".rtf", ".txt")]
        if not txt_entries:
            raise ToolError("O pacote ZIP não contém arquivo HTML, HTM, RTF ou TXT para a assinatura.")
        chosen_txt = sorted(txt_entries, key=lambda e: (0 if e["ext"] == ".txt" else 1, e["path"].count("/")))[0]
        raw_text = file_store._decode(chosen_txt["data"])
        plain = file_store._rtf_to_plain(raw_text) if chosen_txt["ext"] == ".rtf" else raw_text.strip()
        clean_html = text_to_safe_html(plain)

    # Inclui imagens restantes do ZIP apenas se o HTML já as referenciou (ou se não houver nenhuma vinculada e usuário enviar)
    validated_assets = _validate_asset_inputs(assets)
    suggested_name = cfg["nome"] or (cfg["empresa"] or "") or Path_stem(filename) or "Outlook ZIP"
    return {
        "html": clean_html,
        "texto": plain,
        "assets": validated_assets,
        "imagens_inline": [{"nome": a["name"], "content_id": a["content_id"], "tipo": a["content_type"], "tamanho": a["size"]} for a in validated_assets],
        "avisos": warnings,
        "html_doc": build_preview_doc("", clean_html, validated_assets),
        "nome_sugerido": suggested_name[:160],
        "empresa_sugerida": cfg["empresa"][:120],
        "conta_email_sugerida": cfg["conta_email"][:320],
        "arquivos_zip": [e["path"] for e in entries],
        "ignorados": ignored,
    }


def Path_stem(filename: str) -> str:
    if not filename:
        return ""
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[0]


def _extract_from_uploaded_file(ctx, file_id: uuid.UUID) -> dict:
    row = ctx.db.scalar(
        select(IntelligenceFile).where(
            IntelligenceFile.id == file_id,
            IntelligenceFile.user_id == ctx.user.id,
            IntelligenceFile.organization_id == ctx.user.organization_id,
        )
    )
    if row is None or (ctx.conversation_id and row.conversation_id != ctx.conversation_id):
        raise ToolError("Arquivo anexo não encontrado nesta conversa.")
    raw = file_store.path_for(ctx.settings, row).read_bytes()
    if row.kind == "zip" or row.name.lower().endswith(".zip"):
        try:
            ext = extract_signature_from_zip(raw, filename=row.name)
        except file_store.FileRejected as exc:
            raise ToolError(str(exc)) from exc
        return {
            "html": ext["html"],
            "texto": ext["texto"],
            "assets": ext["assets"],
            "warnings": ext["avisos"],
            "account_email": ext["conta_email_sugerida"],
            "company_label": ext["empresa_sugerida"],
            "suggested_name": ext["nome_sugerido"],
        }
    decoded = file_store._decode(raw)
    if row.media_type == "text/html" or row.name.lower().endswith((".htm", ".html")):
        clean, assets, warnings = sanitize_signature_html(decoded)
        return {"html": clean, "texto": html_to_plain(clean), "assets": assets, "warnings": warnings,
                "account_email": "", "company_label": "", "suggested_name": Path_stem(row.name)}
    plain = file_store._rtf_to_plain(decoded) if row.name.lower().endswith(".rtf") else decoded.strip()
    return {"html": text_to_safe_html(plain), "texto": plain, "assets": [], "warnings": [],
            "account_email": "", "company_label": "", "suggested_name": Path_stem(row.name)}


# ------------------------------------------------------------------------------------------------ ferramentas do chat

class ListSentArgs(Args):
    limite: int = Field(default=10, ge=1, le=20)


class ExtractSigArgs(Args):
    email_id: str = Field(min_length=10, max_length=400, description="Id do e-mail nos Itens Enviados.")


class ListSignaturesArgs(Args):
    pass


class SaveSignatureArgs(Args):
    nome: str = Field(default="Principal", min_length=1, max_length=160)
    empresa: str = Field(default="", max_length=120, description="Opcional: Choice, Portwell, SAG ou outra empresa.")
    conta_email: str = Field(default="", max_length=320, description="Opcional: e-mail da conta vinculada.")
    email_origem_id: str | None = Field(default=None, max_length=400, description="Id do e-mail nos Itens Enviados para extrair diretamente.")
    arquivo_id: uuid.UUID | None = Field(default=None, description="Id do arquivo .htm/.html/.txt anexado na conversa.")
    html: str = Field(default="", max_length=120000, description="HTML exato extraído/fornecido da assinatura.")
    texto: str = Field(default="", max_length=20000, description="Texto alternativo quando não houver HTML.")
    imagens_inline: list[dict] | None = Field(default=None, description="Ativos inline cid extraídos.")
    assinatura_id: uuid.UUID | None = Field(default=None, description="Id de uma assinatura existente para atualizar.")
    usar_novos: bool = True
    usar_respostas: bool = True
    incluir_automaticamente: bool = True


class ManageSignatureArgs(Args):
    assinatura_id: uuid.UUID
    acao: Literal["atualizar", "remover"] = "atualizar"
    nome: str | None = Field(default=None, max_length=160)
    empresa: str | None = Field(default=None, max_length=120)
    conta_email: str | None = Field(default=None, max_length=320)
    html: str | None = Field(default=None, max_length=120000)
    texto: str | None = Field(default=None, max_length=20000)
    usar_novos: bool | None = None
    usar_respostas: bool | None = None
    incluir_automaticamente: bool | None = None


def _list_sent_tool(ctx, args: ListSentArgs):
    return list_sent_items(ctx, limite=args.limite)


def _extract_sig_tool(ctx, args: ExtractSigArgs):
    res = extract_from_sent_item(ctx, args.email_id)
    # Remove bytes base64 pesados da resposta enviada ao LLM; mantém metadados e preview seguro
    return {
        "detectada": res["detectada"],
        "confianca": res["confianca"],
        "assunto_origem": res["assunto_origem"],
        "referencia": res["referencia"],
        "conta_email": res["conta_email"],
        "texto": res["texto"],
        "html": res["html"][:40000],
        "imagens_inline": res["imagens_inline"],
        "avisos": res["avisos"],
        "instrucao": (
            "Se detectada=true e quiser salvar mantendo todos os logotipos originais, chame "
            "outlook_salvar_assinatura passando email_origem_id igual ao id deste e-mail enviado."
            if res["detectada"] else
            "Peça ao funcionário para escolher outro e-mail enviado ou enviar o arquivo .htm/.txt da assinatura."
        ),
    }


def _list_sigs_tool(ctx, _args: ListSignaturesArgs):
    from app.services.intelligence import microsoft as ms
    acc = ms.account_for(ctx.db, ctx.user)
    acct_email = (acc.account_email if acc else "") or ""
    items = list_signatures(ctx.db, ctx.user, with_preview_doc=False, account_email=acct_email)
    def_new = next((i["id"] for i in items if i.get("padrao_novos")), None)
    def_rep = next((i["id"] for i in items if i.get("padrao_respostas")), None)
    return {
        "conta_conectada": acct_email or None,
        "padrao_ativo": {"novos_emails_id": def_new, "respostas_id": def_rep},
        "assinaturas": items,
    }


def _resolve_save_payload(ctx, args: SaveSignatureArgs) -> dict:
    if args.email_origem_id:
        ext = extract_from_sent_item(ctx, args.email_origem_id)
        if not ext["detectada"]:
            raise ToolError("; ".join(ext["avisos"]) or "Assinatura não detectada nessa mensagem.")
        return {
            "html": ext["html"],
            "texto": ext["texto"],
            "assets": ext["assets"],
            "account_email": args.conta_email or ext["conta_email"],
            "source_kind": "outlook_sent",
            "source_ref": ext["referencia"],
            "warnings": ext["avisos"],
        }
    if args.arquivo_id:
        ext = _extract_from_uploaded_file(ctx, args.arquivo_id)
        return {
            "html": ext["html"],
            "texto": ext["texto"],
            "assets": ext["assets"],
            "account_email": args.conta_email or ext["account_email"],
            "company_label": args.empresa or ext["company_label"],
            "suggested_name": ext["suggested_name"],
            "source_kind": "upload",
            "source_ref": str(args.arquivo_id),
            "warnings": ext["warnings"],
        }
    clean_html, data_assets, warnings = sanitize_signature_html(args.html) if (args.html or "").strip() else ("", [], [])
    if not clean_html and (args.texto or "").strip():
        clean_html = text_to_safe_html(args.texto)
    if not clean_html:
        raise ToolError("Informe email_origem_id, arquivo_id, html ou texto para salvar a assinatura.")
    assets = _validate_asset_inputs([*(args.imagens_inline or []), *data_assets])
    return {
        "html": clean_html,
        "texto": html_to_plain(clean_html) or (args.texto or "").strip(),
        "assets": assets,
        "account_email": args.conta_email,
        "source_kind": "manual",
        "source_ref": "",
        "warnings": warnings,
    }


def _save_sig_preview(ctx, args: SaveSignatureArgs):
    payload = _resolve_save_payload(ctx, args)
    sig_name = args.nome if (args.nome and args.nome != "Principal") else (payload.get("suggested_name") or args.nome)
    sig_company = args.empresa or payload.get("company_label") or ""
    verb = "Atualizar" if args.assinatura_id else "Salvar"
    rules = []
    if args.usar_novos:
        rules.append("novos e-mails")
    if args.usar_respostas:
        rules.append("respostas")
    summary = (
        f"{verb} assinatura “{sig_name}”"
        + (f" ({sig_company})" if sig_company else "")
        + (f" — {', '.join(rules)}" if rules else " — apenas manual")
        + (f" · {len(payload['assets'])} imagem(ns) inline" if payload["assets"] else "")
    )
    return {
        "summary": summary,
        "preview": {
            "kind": "signature",
            "name": sig_name,
            "company": sig_company,
            "account_email": payload["account_email"],
            "auto_include": args.incluir_automaticamente,
            "use_for_new": args.usar_novos,
            "use_for_replies": args.usar_respostas,
            "inline_count": len(payload["assets"]),
            "html_doc": build_preview_doc("", payload["html"], payload["assets"]),
        },
    }


def _save_sig_tool(ctx, args: SaveSignatureArgs):
    payload = _resolve_save_payload(ctx, args)
    sig_name = args.nome if (args.nome and args.nome != "Principal") else (payload.get("suggested_name") or args.nome)
    sig_company = args.empresa or payload.get("company_label") or ""
    saved = save_signature(
        ctx.db,
        ctx.user,
        name=sig_name,
        html_body=payload["html"],
        text_body=payload["texto"],
        assets=payload["assets"],
        signature_id=args.assinatura_id,
        account_email=payload["account_email"],
        company_label=sig_company,
        use_for_new=args.usar_novos,
        use_for_replies=args.usar_respostas,
        auto_include=args.incluir_automaticamente,
        source_kind=payload["source_kind"],
        source_message_ref=payload["source_ref"],
    )
    saved.pop("html_doc", None)
    return saved


def _manage_sig_preview(ctx, args: ManageSignatureArgs):
    sig = get_signature(ctx.db, ctx.user, args.assinatura_id)
    if args.acao == "remover":
        return f"Remover assinatura “{sig.name}”" + (f" ({sig.company_label})" if sig.company_label else "")
    return f"Atualizar configurações/conteúdo da assinatura “{args.nome or sig.name}”"


def _manage_sig_tool(ctx, args: ManageSignatureArgs):
    if args.acao == "remover":
        return delete_signature(ctx.db, ctx.user, args.assinatura_id)
    updated = update_signature_settings(
        ctx.db,
        ctx.user,
        args.assinatura_id,
        name=args.nome,
        company_label=args.empresa,
        account_email=args.conta_email,
        html_body=args.html,
        text_body=args.texto,
        use_for_new=args.usar_novos,
        use_for_replies=args.usar_respostas,
        auto_include=args.incluir_automaticamente,
    )
    updated.pop("html_doc", None)
    return updated


def local_signature_tools() -> list[Tool]:
    """Ferramentas de gerenciamento local da assinatura (disponíveis sempre para o usuário)."""
    return [
        Tool("outlook_consultar_assinaturas", "Lista as assinaturas de e-mail salvas pelo próprio funcionário no PRM.",
             ListSignaturesArgs, "read", _list_sigs_tool, "Consultando suas assinaturas"),
        Tool("outlook_salvar_assinatura", "Salva ou atualiza a assinatura de e-mail do funcionário (de Itens Enviados via "
             "email_origem_id, de anexo .zip/.htm/.html/.rtf/.txt via arquivo_id, ou HTML/texto exato). Sempre exibe prévia renderizada e pede confirmação.",
             SaveSignatureArgs, "write", _save_sig_tool, "Preparando prévia da assinatura", _save_sig_preview, always_confirm=True),
        Tool("outlook_gerenciar_assinatura", "Altera preferências (novos e-mails, respostas, inclusão automática, empresa, conta) "
             "ou remove uma assinatura do funcionário. Sempre pede confirmação.",
             ManageSignatureArgs, "write", _manage_sig_tool, "Preparando atualização da assinatura", _manage_sig_preview, always_confirm=True),
    ]


class CheckSigUpdateArgs(Args):
    assinatura_id: uuid.UUID | None = Field(default=None, description="Opcional: id da assinatura salva para comparar.")
    limite: int = Field(default=8, ge=1, le=15)


def signature_fingerprint(html_body: str, assets: list[dict]) -> str:
    norm_html = re.sub(r"\s+", " ", (html_body or "").strip())
    norm_html = re.sub(r'src="cid:[^"]+"', 'src="cid:ASSET"', norm_html, flags=re.I)
    hashes = sorted(str(a.get("sha256") or "") for a in (assets or []) if a.get("sha256"))
    raw = f"{norm_html}||{'|'.join(hashes)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def check_signature_update_from_sent(ctx, *, signature_id: uuid.UUID | None = None, limite: int = 8) -> dict:
    """Compara a assinatura salva com os e-mails mais recentes nos Itens Enviados; nunca grava sem confirmação."""
    from app.services.intelligence import microsoft as ms
    acct = ms.account_for(ctx.db, ctx.user)
    if acct is None:
        raise ToolError("Conta Microsoft não conectada.")
    current_sig, current_assets = resolve_signature(
        ctx.db,
        ctx.user,
        account_email=acct.account_email or "",
        signature_id=signature_id,
        auto_only=False,
    )
    if current_sig is None and signature_id is None:
        # Busca qualquer assinatura recente da conta ou do usuário caso nenhuma esteja marcada como ativa
        current_sig = ctx.db.scalar(
            select(IntelligenceEmailSignature).where(
                IntelligenceEmailSignature.organization_id == ctx.user.organization_id,
                IntelligenceEmailSignature.user_id == ctx.user.id,
            ).order_by(IntelligenceEmailSignature.updated_at.desc())
        )
        current_assets = signature_assets(ctx.db, ctx.user, current_sig.id) if current_sig else []

    sent_data = list_sent_items(ctx, limite=limite)
    newest_ext = None
    newest_item = None
    for item in sent_data.get("enviados", []):
        ext = extract_from_sent_item(ctx, item["id"])
        if ext.get("detectada") and ext.get("confianca") in ("alta", "media"):
            newest_ext = ext
            newest_item = item
            break

    if newest_ext is None:
        return {
            "atualizacao_disponivel": False,
            "assinatura_atual_id": str(current_sig.id) if current_sig else None,
            "assinatura_atual_nome": current_sig.name if current_sig else None,
            "mensagem": "Nenhuma assinatura foi detectada nos últimos e-mails enviados do Outlook.",
        }

    if current_sig is not None:
        cur_fp = signature_fingerprint(current_sig.html_body, [asset_to_dict(a) for a in current_assets])
        new_fp = signature_fingerprint(newest_ext["html"], newest_ext["assets"])
        if cur_fp == new_fp:
            return {
                "atualizacao_disponivel": False,
                "assinatura_atual_id": str(current_sig.id),
                "assinatura_atual_nome": current_sig.name,
                "email_origem_id": newest_item["id"],
                "assunto_origem": newest_ext["assunto_origem"],
                "mensagem": "Sua assinatura salva já está igual à encontrada no e-mail mais recente dos Itens Enviados.",
            }

    return {
        "atualizacao_disponivel": True,
        "assinatura_atual_id": str(current_sig.id) if current_sig else None,
        "assinatura_atual_nome": current_sig.name if current_sig else None,
        "email_origem_id": newest_item["id"],
        "assunto_origem": newest_ext["assunto_origem"],
        "enviado_em": newest_item.get("enviado_em"),
        "confianca": newest_ext["confianca"],
        "conta_email": newest_ext["conta_email"],
        "referencia": newest_ext["referencia"],
        "diferencas": {
            "texto_antes": current_sig.text_body if current_sig else "(nenhuma assinatura salva)",
            "texto_depois": newest_ext["texto"],
            "imagens_antes": len(current_assets),
            "imagens_depois": len(newest_ext["imagens_inline"]),
        },
        "html": newest_ext["html"],
        "texto": newest_ext["texto"],
        "imagens_inline": newest_ext["imagens_inline"],
        "assets": newest_ext["assets"],
        "avisos": newest_ext["avisos"],
        "html_doc": newest_ext["html_doc"],
    }


def _check_sig_update_tool(ctx, args: CheckSigUpdateArgs):
    res = check_signature_update_from_sent(ctx, signature_id=args.assinatura_id, limite=args.limite)
    out = {k: v for k, v in res.items() if k not in ("assets", "html_doc")}
    if res.get("atualizacao_disponivel"):
        out["html"] = (res.get("html") or "")[:30000]
        out["instrucao"] = (
            "Apresente as diferenças encontradas e chame outlook_salvar_assinatura("
            + (f"assinatura_id='{res['assinatura_atual_id']}', " if res.get("assinatura_atual_id") else "")
            + f"email_origem_id='{res['email_origem_id']}', nome='{res.get('assinatura_atual_nome') or 'Principal'}') "
            "para exibir a prévia visual e pedir confirmação antes de atualizar."
        )
    return out


def graph_signature_tools() -> list[Tool]:
    """Ferramentas que lêem Itens Enviados via Microsoft Graph (exigem Mail.Read)."""
    return [
        Tool("outlook_listar_enviados", "Lista mensagens recentes da pasta Itens Enviados do Outlook do funcionário para escolher de onde importar a assinatura.",
             ListSentArgs, "read", _list_sent_tool, "Listando Itens Enviados"),
        Tool("outlook_extrair_assinatura", "Extrai e sanitiza apenas a assinatura HTML (e logotipos inline cid) de uma mensagem dos Itens Enviados, removendo o histórico.",
             ExtractSigArgs, "read", _extract_sig_tool, "Extraindo assinatura do Outlook"),
        Tool("outlook_verificar_atualizacao_assinatura", "Verifica nos Itens Enviados recentes se existe uma assinatura mais nova que a salva e mostra a diferença sem gravar automaticamente.",
             CheckSigUpdateArgs, "read", _check_sig_update_tool, "Verificando atualizações da assinatura"),
    ]
