"""Cálculo determinístico de datas, dias da semana e fusos horários no backend.

Evita que o modelo de IA faça aritmética de calendário de cabeça: toda referência temporal,
conversão de fuso e dia da semana é calculada no servidor com o fuso horário do funcionário.
"""
from __future__ import annotations

from datetime import date as Day, datetime, time as Time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field
from sqlalchemy import inspect, select

from app.models.intelligence import IntelligenceUserPreference
from app.services.intelligence.tools import Args, Tool, ToolError, ZONE

WEEKDAYS_PT = (
    "segunda-feira",
    "terça-feira",
    "quarta-feira",
    "quinta-feira",
    "sexta-feira",
    "sábado",
    "domingo",
)
WEEKDAYS_SHORT = ("seg", "ter", "qua", "qui", "sex", "sáb", "dom")

_REF_WEEKDAY = {
    "proxima_segunda": 0,
    "proxima_terca": 1,
    "proxima_quarta": 2,
    "proxima_quinta": 3,
    "proxima_sexta": 4,
    "proximo_sabado": 5,
    "proximo_domingo": 6,
}


def user_timezone_name(db, user) -> str:
    """Retorna o fuso horário IANA configurado pelo funcionário (ou America/Sao_Paulo)."""
    default_tz = "America/Sao_Paulo"
    if db is None or user is None:
        return default_tz
    try:
        if not inspect(db.connection()).has_table("intelligence_user_preferences"):
            return default_tz
        tz = db.scalar(
            select(IntelligenceUserPreference.timezone).where(
                IntelligenceUserPreference.user_id == user.id
            )
        )
        if tz:
            ZoneInfo(tz)
            return tz
    except Exception:
        return default_tz
    return default_tz


def user_zone(db, user) -> ZoneInfo:
    try:
        return ZoneInfo(user_timezone_name(db, user))
    except (ZoneInfoNotFoundError, ValueError):
        return ZONE


def weekday_pt(day: Day) -> str:
    return WEEKDAYS_PT[day.weekday()]


def weekday_short_pt(day: Day) -> str:
    return WEEKDAYS_SHORT[day.weekday()]


def format_date_pt(day: Day) -> str:
    return f"{weekday_pt(day)}, {day.strftime('%d/%m/%Y')}"


def parse_iso_day(value: str | None) -> Day | None:
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()[:10]
    if len(raw) < 10:
        return None
    try:
        return Day.fromisoformat(raw)
    except ValueError:
        return None


def windows_timezone_name(iana_tz: str) -> str:
    """Mapeia os principais fusos do Brasil/UTC para nomes Windows aceitos pelo header Prefer do Microsoft Graph."""
    mapping = {
        "America/Sao_Paulo": "E. South America Standard Time",
        "America/Fortaleza": "SA Eastern Standard Time",
        "America/Recife": "SA Eastern Standard Time",
        "America/Bahia": "Bahia Standard Time",
        "America/Belem": "SA Eastern Standard Time",
        "America/Manaus": "SA Western Standard Time",
        "America/Cuiaba": "Central Brazilian Standard Time",
        "America/Campo_Grande": "Central Brazilian Standard Time",
        "America/Rio_Branco": "SA Pacific Standard Time",
        "UTC": "UTC",
        "Etc/UTC": "UTC",
    }
    return mapping.get(iana_tz, "E. South America Standard Time")


def calendar_reference_line(now_local: datetime, days: int = 14) -> str:
    """Tabela compacta com os próximos `days` dias e seus dias da semana calculados no servidor."""
    today = now_local.date()
    entries = []
    for offset in range(max(1, min(days, 21))):
        d = today + timedelta(days=offset)
        if offset == 0:
            prefix = "hoje "
        elif offset == 1:
            prefix = "amanhã "
        else:
            prefix = ""
        date_txt = d.strftime("%d/%m/%Y") if offset == 0 else d.strftime("%d/%m")
        entries.append(f"{prefix}{weekday_short_pt(d)} {date_txt} ({d.isoformat()})")
    return "Calendário de referência (backend): " + "; ".join(entries)


class DateCalcArgs(Args):
    referencia: Literal[
        "",
        "hoje",
        "amanha",
        "depois_de_amanha",
        "proxima_segunda",
        "proxima_terca",
        "proxima_quarta",
        "proxima_quinta",
        "proxima_sexta",
        "proximo_sabado",
        "proximo_domingo",
        "esta_semana",
        "proxima_semana",
    ] = Field(default="", description="Expressão relativa a resolver a partir da data atual.")
    data: Day | None = Field(default=None, description="Data explícita (YYYY-MM-DD) para descobrir dia da semana ou deslocar.")
    deslocamento_dias: int = Field(default=0, ge=-365, le=365, description="Dias a somar (+) ou subtrair (-) após resolver referencia/data.")
    hora_inicio: Time | None = Field(default=None, description="Horário inicial opcional (HH:MM).")
    duracao_minutos: int | None = Field(default=None, ge=5, le=1440, description="Duração opcional em minutos para calcular horário final.")
    fuso_destino: str = Field(default="", max_length=64, description="Opcional: fuso horário IANA para conversão (ex.: UTC, America/Manaus).")


def calculate_datetime_tool(ctx, args: DateCalcArgs) -> dict:
    tz_name = user_timezone_name(ctx.db, ctx.user)
    tz = user_zone(ctx.db, ctx.user)
    now_local = datetime.now(tz)
    today = now_local.date()

    if args.data is not None:
        base_day = args.data
    elif args.referencia in ("", "hoje"):
        base_day = today
    elif args.referencia == "amanha":
        base_day = today + timedelta(days=1)
    elif args.referencia == "depois_de_amanha":
        base_day = today + timedelta(days=2)
    elif args.referencia == "esta_semana":
        base_day = today - timedelta(days=today.weekday())
    elif args.referencia == "proxima_semana":
        base_day = today + timedelta(days=(7 - today.weekday()))
    elif args.referencia in _REF_WEEKDAY:
        target_wd = _REF_WEEKDAY[args.referencia]
        delta = (target_wd - today.weekday()) % 7 or 7
        base_day = today + timedelta(days=delta)
    else:
        base_day = today

    target_day = base_day + timedelta(days=args.deslocamento_dias)
    week_monday = target_day - timedelta(days=target_day.weekday())
    week_days = [
        {
            "data_iso": (week_monday + timedelta(days=i)).isoformat(),
            "data_br": (week_monday + timedelta(days=i)).strftime("%d/%m/%Y"),
            "dia_semana": weekday_pt(week_monday + timedelta(days=i)),
        }
        for i in range(7)
    ]

    out: dict = {
        "fuso_horario": tz_name,
        "hoje_iso": today.isoformat(),
        "hoje_dia_semana": weekday_pt(today),
        "agora": now_local.strftime("%H:%M"),
        "data_iso": target_day.isoformat(),
        "data_br": target_day.strftime("%d/%m/%Y"),
        "dia_semana": weekday_pt(target_day),
        "data_formatada": format_date_pt(target_day),
        "eh_dia_util": target_day.weekday() < 5,
        "intervalo_semana": {
            "inicio_iso": week_monday.isoformat(),
            "fim_iso": (week_monday + timedelta(days=6)).isoformat(),
            "dias": week_days,
        },
    }

    if args.hora_inicio is not None:
        start_dt = datetime.combine(target_day, args.hora_inicio, tz)
        out["hora_inicio"] = args.hora_inicio.strftime("%H:%M")
        if args.duracao_minutos is not None:
            end_dt = start_dt + timedelta(minutes=args.duracao_minutos)
            out["hora_fim"] = end_dt.strftime("%H:%M")
            out["data_fim_iso"] = end_dt.date().isoformat()
            out["dia_semana_fim"] = weekday_pt(end_dt.date())

    if args.fuso_destino.strip():
        dest_name = args.fuso_destino.strip()
        try:
            dest_tz = ZoneInfo(dest_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ToolError(f"Fuso horário de destino inválido: {dest_name}") from exc
        ref_time = args.hora_inicio or now_local.time().replace(second=0, microsecond=0)
        converted = datetime.combine(target_day, ref_time, tz).astimezone(dest_tz)
        out["conversao_fuso"] = {
            "fuso_destino": dest_name,
            "data_iso": converted.date().isoformat(),
            "data_br": converted.strftime("%d/%m/%Y"),
            "dia_semana": weekday_pt(converted.date()),
            "hora": converted.strftime("%H:%M"),
        }
    return out


def date_tools() -> list[Tool]:
    return [
        Tool(
            "calcular_data_horario",
            "Calcula exatamente no backend datas, dias da semana, intervalos semanais, horários finais e conversões de fuso "
            "horário no fuso do funcionário (ex.: próxima segunda, semana que vem, qual dia da semana cai 21/12/2026).",
            DateCalcArgs,
            "read",
            calculate_datetime_tool,
            "Calculando datas e horários",
        )
    ]
