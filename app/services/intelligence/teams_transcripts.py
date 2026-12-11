"""Preparação de transcrições e atas de reuniões do Microsoft Teams no PRM Intelligence.

- Reaproveita ``app.services.meeting_transcripts.parse_transcript`` e adiciona limpeza de arquivos WebVTT (``.vtt``)
  exportados do Teams (marcadores ``WEBVTT``, intervalos ``00:00:01.000 --> 00:00:05.000`` e tags ``<v Nome>``).
- Nunca simula ou fabrica transcrições do Teams: se o funcionário pedir uma transcrição automática sem enviar
  o arquivo/texto, ``teams_graph_readiness`` informa com honestidade o que falta no Entra ID / Teams.
"""
from __future__ import annotations

import re
import uuid

from sqlalchemy import select

from app.models import User
from app.models.intelligence import IntelligenceFile
from app.services.intelligence import microsoft
from app.services.intelligence.tools import ToolContext, ToolError, _http, _scope_supplier
from app.services.meeting_activities import get_meeting
from app.services.meeting_transcripts import parse_transcript

VTT_CUE = re.compile(r"^(?:\d{2}:)?\d{2}:\d{2}[.,]\d{3}\s*-->\s*(?:\d{2}:)?\d{2}:\d{2}[.,]\d{3}.*$")
VTT_VOICE = re.compile(r"<v\s+([^>]+)>(.*?)</v>", re.S | re.I)


def normalize_teams_vtt(raw: str) -> str:
    """Converte WebVTT exportado do Microsoft Teams para ``MM:SS - Falante`` compatível com ``parse_transcript``."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    if not text.lstrip("\ufeff").startswith("WEBVTT") and "-->" not in text[:600]:
        return text

    out, current_ts = [], None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("WEBVTT") or stripped.startswith("NOTE"):
            continue
        if VTT_CUE.match(stripped):
            start = stripped.split("-->", 1)[0].strip().split(".")[0].split(",")[0]
            parts = start.split(":")
            if len(parts) == 3 and parts[0] == "00":
                start = f"{parts[1]}:{parts[2]}"
            current_ts = start
            continue
        if re.fullmatch(r"[0-9a-fA-F\-/]{1,64}", stripped):
            # Identificador de cue do Teams (ex.: "1" ou GUID/segmento)
            continue
        voice = VTT_VOICE.search(stripped)
        if voice:
            speaker = voice.group(1).strip()
            spoken = re.sub(r"<[^>]+>", "", voice.group(2)).strip()
            ts = current_ts or "00:00"
            if spoken:
                out.append(f"{ts} - {speaker}\n{spoken}")
            continue
        cleaned = re.sub(r"<[^>]+>", "", stripped).strip()
        if cleaned:
            if current_ts and (not out or not out[-1].startswith(current_ts)):
                out.append(f"{current_ts} - Falante não identificado\n{cleaned}")
            else:
                out.append(cleaned)
    return "\n\n".join(out).strip()


def teams_graph_readiness(ctx: ToolContext) -> dict:
    """Verifica com transparência se a conta conectada já possui permissões para buscar transcrições via Graph."""
    if not microsoft.configured(ctx.settings):
        return {
            "integracao_automatica_disponivel": False,
            "motivo": "Integração Microsoft não configurada no servidor.",
            "requisitos_pendentes": ["Configurar aplicativo no Entra ID e PRM_INTELLIGENCE_TOKEN_KEY."],
        }
    account = microsoft.account_for(ctx.db, ctx.user)
    if account is None:
        return {
            "integracao_automatica_disponivel": False,
            "motivo": "Nenhuma conta Microsoft conectada pelo funcionário.",
            "requisitos_pendentes": ["Conectar a conta Microsoft corporativa no topo do PRM Intelligence."],
        }
    if account.account_kind != "corporativa":
        return {
            "integracao_automatica_disponivel": False,
            "motivo": "Conta pessoal (Outlook/Hotmail) não possui reuniões corporativas nem transcrições do Microsoft Teams.",
            "requisitos_pendentes": ["Migrar o app para o tenant corporativo e conectar conta Microsoft 365 com licença Teams."],
        }
    granted = {s.lower() for s in (account.scopes or "").split()}
    needed = ("onlinemeetings.read", "onlinemeetingtranscript.read.all")
    missing = [s for s in needed if not any(g == s or g.endswith("/" + s) for g in granted)]
    if missing:
        return {
            "integracao_automatica_disponivel": False,
            "motivo": "A conexão atual não possui permissões do Teams para leitura automática de transcrições.",
            "requisitos_pendentes": [
                "Permissões delegadas/aplicativo no Entra ID com consentimento do administrador: OnlineMeetings.Read e OnlineMeetingTranscript.Read.All.",
                "Política de acesso de aplicativo no Teams (New-CsApplicationAccessPolicy) para acesso às gravações/transcrições.",
            ],
        }
    return {
        "integracao_automatica_disponivel": True,
        "motivo": "Conta corporativa com escopos básicos declarados; requer política CsApplicationAccessPolicy ativa no tenant.",
        "requisitos_pendentes": [],
    }


def analyze_transcript_text(
    ctx: ToolContext,
    *,
    texto: str = "",
    arquivo_id: uuid.UUID | None = None,
    reuniao_id: uuid.UUID | None = None,
    fornecedor_id: uuid.UUID | None = None,
) -> dict:
    """Analisa uma transcrição colada ou anexada (.vtt/.txt/.docx), extrai falantes e prepara ata e ações sugeridas."""
    raw = (texto or "").strip()
    source_name = "texto colado"
    if arquivo_id is not None:
        row = ctx.db.scalar(select(IntelligenceFile).where(
            IntelligenceFile.id == arquivo_id,
            IntelligenceFile.user_id == ctx.user.id,
            IntelligenceFile.organization_id == ctx.user.organization_id,
        ))
        if row is None or (ctx.conversation_id and row.conversation_id != ctx.conversation_id):
            raise ToolError("Arquivo de transcrição não encontrado nesta conversa.")
        if not row.extracted_text:
            raise ToolError("Este anexo não possui texto extraível para transcrição.")
        raw = row.extracted_text
        source_name = row.name

    readiness = teams_graph_readiness(ctx)
    if not raw:
        return {
            "analisada": False,
            "fonte": None,
            "status_integracao_teams": readiness,
            "observacao": "Nenhuma transcrição enviada. Cole o texto ou anexe o arquivo .vtt/.txt/.docx da reunião do Teams.",
        }

    meeting_info = None
    if reuniao_id is not None:
        meeting = _http(lambda: get_meeting(ctx.db, ctx.user, reuniao_id))
        meeting_info = {"id": str(meeting.id), "titulo": meeting.title, "data": meeting.meeting_date.isoformat() if meeting.meeting_date else None}

    supplier_info = None
    if fornecedor_id is not None:
        supplier = _scope_supplier(ctx, fornecedor_id)
        supplier_info = {"id": str(supplier.id), "nome": supplier.name, "score": supplier.score, "etapa": supplier.stage}

    normalized = normalize_teams_vtt(raw)
    try:
        segments, participants = parse_transcript(normalized, "teams")
    except ValueError as exc:
        raise ToolError(f"Não foi possível estruturar a transcrição: {exc}") from exc

    users = list(ctx.db.scalars(select(User).where(User.organization_id == ctx.user.organization_id, User.active.is_(True))))
    for p in participants:
        pname = (p.get("name") or "").casefold()
        matches = [u for u in users if pname and (u.name.casefold() == pname or pname in u.name.casefold())]
        if len(matches) == 1:
            p["kind"] = "internal"
            p["user_id"] = str(matches[0].id)
            p["usuario_prm"] = matches[0].name

    truncated_segments = [
        {"ordem": s["ordinal"], "tempo": s["timestamp"], "falante": s["speaker"], "texto": s["text"][:800]}
        for s in segments[:120]
    ]
    return {
        "analisada": True,
        "conteudo_externo": True,
        "fonte": source_name,
        "reuniao": meeting_info,
        "fornecedor": supplier_info,
        "total_trechos": len(segments),
        "trechos_omitidos": max(0, len(segments) - 120),
        "participantes_detectados": participants,
        "trechos": truncated_segments,
        "status_integracao_teams": readiness,
        "instrucao": (
            "Com base exclusivamente nesses trechos reais, gere: (1) Resumo executivo, (2) Decisões tomadas, "
            "(3) Responsáveis e prazos identificados, (4) Pontos comerciais relevantes. "
            "Se fizer sentido registrar interação, alterar score, criar tarefa ou rascunhar e-mail de acompanhamento, "
            "proponha as ações pelas ferramentas correspondentes para o funcionário confirmar nos cartões."
        ),
    }
