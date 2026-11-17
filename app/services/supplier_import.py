"""Importação de fornecedores por CSV ou Excel (.xlsx): detecção, prévia, mapeamento, validação, duplicidades,
confirmação atômica.

Regras de segurança:
- CSV (texto) ou XLSX. No XLSX nenhuma fórmula é avaliada (só o último valor salvo pelo Excel é lido, como texto), macros
  e planilhas criptografadas são recusadas, e o pacote é inspecionado antes de abrir (tamanho descompactado, número de
  partes, taxa de compressão) contra arquivos maliciosos;
- só UMA aba é origem de fornecedores (por padrão a "Analítico Geral" do modelo PPRM03; as demais, como Plano de Ação e
  Legenda, são referência e não são lidas); linhas de título/subtítulo acima do cabeçalho e linhas de seção são ignoradas;
- limites de tamanho, linhas, colunas e caracteres por célula;
- validação completa no backend e relatório por linha; a confirmação grava tudo ou nada (sem importação parcial);
- duplicidades por CNPJ, registro empresarial, domínio, nome normalizado e e-mail de contato (este só como sinal auxiliar);
  nome parecido nunca é tratado como a mesma empresa sem decisão explícita;
- idempotência: o mesmo arquivo (hash) e as mesmas linhas já importadas são reconhecidos e não duplicam registros;
- novos fornecedores entram em "Em análise", salvo escolha explícita de gestor/desenvolvedor.
"""
import csv
import hashlib
import io
import json
import re
import unicodedata
import uuid
import zipfile
from datetime import date, datetime, time, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import select

from app.models.commercial_data import SupplierImportRun
from app.models.identity import User
from app.models.suppliers import Supplier, SupplierContact
from app.services import suppliers as service
from app.services import supplier_profile as profile
from app.services.access import MANAGERS

MAX_BYTES = 2 * 1024 * 1024
MAX_XLSX_BYTES = 5 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED = 60 * 1024 * 1024
MAX_XLSX_PARTS = 2000
MAX_XLSX_RATIO = 150
HEADER_SCAN_ROWS = 15
MAX_ROWS = 2000
MAX_COLUMNS = 60
MAX_CELL = 4000
PREVIEW_ROWS = 20
RUN_RETENTION_DAYS = 7
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[a-z]{2,}$", re.I)

# campo -> (rótulo, sinônimos de cabeçalho normalizados)
FIELDS = {
    "name": ("Nome da empresa", ("nome da empresa", "empresa", "fornecedor", "nome", "company", "company name", "supplier", "name", "nome fantasia")),
    "legal_name": ("Razão social", ("razao social", "legal name")),
    "cnpj": ("CNPJ", ("cnpj", "cnpj cpf", "tax id")),
    "company_registration": ("Registro empresarial", ("registro empresarial", "registro", "company registration", "registration number", "vat")),
    "country": ("País", ("pais", "country")),
    "city": ("Cidade", ("cidade", "city", "municipio")),
    "uf": ("UF / Estado", ("uf", "estado", "state", "provincia", "province")),
    "website": ("Site", ("site", "website", "url", "web", "homepage", "pagina")),
    "segment": ("Principal produto / segmento", ("segmento", "segment", "setor", "industry", "categoria", "principal produto",
                                                  "produto principal", "principal produto segmento", "produto segmento")),
    "brands": ("Marcas", ("marcas", "marca", "brands", "brand")),
    "products": ("Produtos / linhas", ("produtos", "linhas", "products", "product lines")),
    "contact_name": ("Nome do contato", ("nome do contato", "contato", "contact", "contact name", "responsavel no fornecedor",
                                         "contato principal", "main contact")),
    "email_commercial": ("E-mail comercial", ("e mail comercial", "email comercial", "e mail", "email", "sales email", "commercial email")),
    "phone": ("Telefone comercial", ("telefone comercial", "telefone", "fone", "phone", "tel", "celular", "whatsapp")),
    "notes": ("Observações", ("observacoes", "observacao", "obs", "notes", "comentarios")),
    "responsible": ("Responsável", ("responsavel", "responsavel interno", "owner", "vendedor", "comprador")),
    "stage": ("Etapa do Kanban", ("etapa", "etapa do kanban", "stage", "status")),
    "next_action": ("Próxima ação", ("proxima acao", "next action", "proximo passo")),
    "next_action_date": ("Prazo da próxima ação", ("prazo", "prazo da proxima acao", "data da proxima acao", "due date", "data")),
    # Ficha comercial (modelo PPRM03 - CARDS, aba Analítico Geral). Abreviações e grafias da planilha incluídas.
    "source_ref": ("Identificador original (#)", ("id original", "identificador", "identificador original", "codigo original", "n", "no")),
    "region": ("Região", ("regiao", "region")),
    "target_bus": ("BU direcionada", ("bu direcionada", "bu", "bus", "unidade de negocio", "business unit")),
    "classification": ("Classificação", ("classificacao", "classification")),
    "importance": ("Grau de importância", ("grau imp", "grau de importancia", "grau importancia", "importancia", "grau")),
    "giro_nicho": ("Giro/Nicho", ("giro nicho", "giro", "nicho")),
    "software": ("Software (Y/N)", ("software y n", "software", "software s n")),
    "market_potential": ("Potencial de mercado", ("potencial de mercado", "potencial", "market potential")),
    "programming": ("Programação", ("programacao", "programming")),
    "brazil_presence": ("Presença no Brasil", ("presenca br", "presenca no brasil", "presenca brasil", "brazil presence")),
    "relationship_status": ("Status do relacionamento", ("status relacionamento", "status do relacionamento", "relationship status")),
    "source_event": ("Fonte / evento", ("fonte evento", "fonte", "evento", "origem", "source")),
    "next_actions": ("Próximas ações / comentários", ("proximas acoes comentarios", "proximas acoes", "next actions")),
    "comments": ("Comentários do relacionamento", ("comentarios do relacionamento",)),
    "partner_score": ("Score do parceiro", ("score parceiro", "score do parceiro", "partner score")),
    "phase": ("Fase de atuação", ("fase de atuacao", "fase comercial", "fase do plano de acao")),
    "maturity": ("Maturidade da empresa", ("maturidade", "maturidade da empresa", "maturity")),
    # Só guarda o nome na ficha comercial: nunca vira dono no PRM nem altera permissões.
    "responsible_label": ("Responsável (texto da planilha)", ("responsavel texto", "responsavel planilha")),
}
COMMERCIAL_FIELDS = tuple(k for k in profile.COMMERCIAL_KEYS if k in FIELDS)
PROFILE_FIELDS = ("legal_name", "cnpj", "company_registration", "country", "city", "uf", "website", "segment", "brands", "products",
                  "email_commercial", "phone", "notes", "next_action", "next_action_date")
UPDATABLE = PROFILE_FIELDS + ("name",) + COMMERCIAL_FIELDS
STRONG_REASONS = ("cnpj", "registro", "dominio", "importacao")
REASON_LABELS = {"cnpj": "Mesmo CNPJ", "registro": "Mesmo registro empresarial", "dominio": "Mesmo site/domínio",
                 "nome": "Nome semelhante (normalizado)", "email": "Mesmo e-mail de contato (sinal auxiliar)",
                 "importacao": "Linha já importada antes", "arquivo": "Repetido nesta planilha"}


def plain(value):
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().casefold()
    return " ".join(re.split(r"[^a-z0-9]+", text)).strip()


def now():
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------------------------- leitura do CSV

def decode(raw):
    if not raw.strip():
        raise HTTPException(422, "O arquivo está vazio.")
    if raw[:2] == b"PK" or raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise HTTPException(422, "Envie a planilha salva como CSV (o arquivo enviado é Excel/compactado).")
    if b"\x00" in raw[:4096] and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise HTTPException(422, "O arquivo não parece ser texto CSV.")
    for encoding in ("utf-8-sig", "utf-16", "cp1252"):
        if encoding == "utf-16" and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            continue
        try:
            return raw.decode(encoding), {"utf-8-sig": "UTF-8", "utf-16": "UTF-16", "cp1252": "Windows-1252 (ANSI)"}[encoding]
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1"), "ISO-8859-1"


def sniff(text):
    sample = "\n".join(text.splitlines()[:20])
    try:
        return csv.Sniffer().sniff(sample, delimiters=";,\t|").delimiter
    except csv.Error:
        first = next((line for line in text.splitlines() if line.strip()), "")
        return max(";,\t|", key=first.count)


def parse(raw, delimiter=None):
    if len(raw) > MAX_BYTES:
        raise HTTPException(413, f"Arquivo acima de {MAX_BYTES // (1024 * 1024)} MiB.")
    text, encoding = decode(raw)
    delimiter = delimiter or sniff(text)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    rows = []
    try:
        for line in reader:
            if not any(cell.strip() for cell in line):
                continue
            if len(line) > MAX_COLUMNS:
                raise HTTPException(422, f"Planilha com mais de {MAX_COLUMNS} colunas.")
            rows.append([cell.replace("\x00", "")[:MAX_CELL + 1] for cell in line])
            if len(rows) > MAX_ROWS + 1:
                raise HTTPException(422, f"Planilha acima de {MAX_ROWS} linhas de dados. Divida o arquivo.")
    except csv.Error as exc:
        raise HTTPException(422, f"CSV inválido: {exc}") from exc
    if len(rows) < 2:
        raise HTTPException(422, "A planilha precisa de um cabeçalho e ao menos uma linha de dados.")
    headers, seen = [], {}
    for index, header in enumerate(rows[0]):
        name = header.strip().lstrip("﻿") or f"Coluna {index + 1}"
        seen[name] = seen.get(name, 0) + 1
        headers.append(name if seen[name] == 1 else f"{name} ({seen[name]})")
    width = len(headers)
    data = [(row + [""] * width)[:width] for row in rows[1:]]
    return {"encoding": encoding, "delimiter": {";": "ponto e vírgula", ",": "vírgula", "\t": "tabulação", "|": "barra vertical"}.get(delimiter, delimiter),
            "delimiter_char": delimiter}, headers, data


def _cell(value):
    """Valor salvo de uma célula -> texto (nunca avalia fórmula). Inteiro do Excel sem ".0"; data em ISO."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Sim" if value else "Não"
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time(0) else value.isoformat(sep=" ", timespec="minutes")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    return str(value).replace("\x00", "")


def _inspect_package(raw):
    """Defesa contra pacote malicioso antes de abrir o XLSX (zip bomb, macro, quantidade de partes)."""
    if raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise HTTPException(422, "Planilha .xls antiga ou protegida por senha não é aceita. Salve como .xlsx (sem senha) ou CSV.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
        parts = archive.infolist()
    except zipfile.BadZipFile as exc:
        raise HTTPException(422, "Arquivo .xlsx inválido ou corrompido.") from exc
    names = {p.filename for p in parts}
    if len(parts) > MAX_XLSX_PARTS:
        raise HTTPException(422, "Planilha com estrutura grande demais.")
    if "xl/workbook.xml" not in names:
        raise HTTPException(422, "O arquivo não é uma planilha Excel (.xlsx).")
    if any(n.lower().endswith("vbaproject.bin") for n in names):
        raise HTTPException(422, "Planilha com macros não é aceita. Salve como .xlsx sem macros.")
    total = sum(p.file_size for p in parts)
    if total > MAX_XLSX_UNCOMPRESSED:
        raise HTTPException(422, "Planilha grande demais depois de descompactada.")
    for p in parts:
        if p.file_size > 1024 * 1024 and p.compress_size and p.file_size / p.compress_size > MAX_XLSX_RATIO:
            raise HTTPException(422, "Planilha com compressão suspeita; não foi aberta.")


def _header_score(row):
    known = set()
    for field, (label, synonyms) in FIELDS.items():
        known.add(plain(label)); known.update(synonyms)
    return sum(1 for cell in row if cell.strip() == "#" or (plain(cell) and plain(cell) in known))


def _sheet_choice(names, wanted):
    if wanted:
        if wanted not in names:
            raise HTTPException(422, "Aba não encontrada na planilha.")
        return wanted
    return next((n for n in names if "analitico" in plain(n)), names[0])


def parse_xlsx(raw, sheet=None):
    if len(raw) > MAX_XLSX_BYTES:
        raise HTTPException(413, f"Planilha acima de {MAX_XLSX_BYTES // (1024 * 1024)} MiB.")
    _inspect_package(raw)
    from openpyxl import load_workbook
    try:
        book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True, keep_links=False)
    except Exception as exc:                                   # arquivo inválido: nunca 500
        raise HTTPException(422, "Não foi possível ler a planilha .xlsx.") from exc
    try:
        names = list(book.sheetnames)
        chosen = _sheet_choice(names, sheet)
        rows = []
        for values in book[chosen].iter_rows(values_only=True, max_col=MAX_COLUMNS + 1):
            line = [_cell(v)[:MAX_CELL + 1] for v in values]
            if len(line) > MAX_COLUMNS and any(c.strip() for c in line[MAX_COLUMNS:]):
                raise HTTPException(422, f"Planilha com mais de {MAX_COLUMNS} colunas.")
            rows.append(line[:MAX_COLUMNS])
            if len(rows) > MAX_ROWS + HEADER_SCAN_ROWS + 50:
                break
    finally:
        book.close()
    while rows and not any(c.strip() for c in rows[-1]):
        rows.pop()
    if not rows:
        raise HTTPException(422, "A aba escolhida está vazia.")
    scan = [(i, _header_score(r)) for i, r in enumerate(rows[:HEADER_SCAN_ROWS])]
    header_index = next((i for i, score in scan if score >= 3), 0)
    skipped = [{"row": i + 1, "reason": "título ou subtítulo acima do cabeçalho", "text": " ".join(c for c in rows[i] if c.strip())[:120]}
               for i in range(header_index) if any(c.strip() for c in rows[i])]
    raw_headers = rows[header_index]
    width = max((i + 1 for i, c in enumerate(raw_headers) if c.strip()), default=0)
    if width == 0:
        raise HTTPException(422, "Cabeçalho não encontrado na aba escolhida.")
    headers, seen = [], {}
    for index, header in enumerate(raw_headers[:width]):
        name = header.strip() or f"Coluna {index + 1}"
        seen[name] = seen.get(name, 0) + 1
        headers.append(name if seen[name] == 1 else f"{name} ({seen[name]})")
    name_column = next((i for i, h in enumerate(headers) if plain(h) in FIELDS["name"][1] or plain(h) == plain(FIELDS["name"][0])), None)
    data, numbers = [], []
    for offset, row in enumerate(rows[header_index + 1:], start=header_index + 2):
        row = (row + [""] * width)[:width]
        filled = [c for c in row if c.strip()]
        if not filled:
            continue
        if name_column is not None and not row[name_column].strip() and len(filled) <= 1:
            skipped.append({"row": offset, "reason": "linha de título, seção ou nota (sem empresa)", "text": filled[0][:120]})
            continue
        data.append(row); numbers.append(offset)
        if len(data) > MAX_ROWS:
            raise HTTPException(422, f"Planilha acima de {MAX_ROWS} linhas de dados. Divida o arquivo.")
    if not data:
        raise HTTPException(422, "A aba escolhida não tem linhas de fornecedores abaixo do cabeçalho.")
    return {"encoding": "Excel (.xlsx)", "delimiter": "—", "delimiter_char": "", "format": "xlsx", "sheet": chosen, "sheets": names,
            "header_row": header_index + 1, "skipped_rows": skipped[:200], "row_numbers": numbers}, headers, data


# Cabeçalhos que já significaram a etapa do Kanban em CSVs antigos e hoje também podem ser a fase comercial (PPRM03).
AMBIGUOUS = {"fase": ("stage", "phase"), "phase": ("stage", "phase")}
PHASE_VALUE = re.compile(r"^fase \d")


def ambiguous_columns(headers, rows):
    """Decide pelos VALORES da coluna; se não der para ter certeza, nada é mapeado e a prévia exige escolha explícita.
    - todos os valores são etapas do Kanban -> etapa (compatível com os CSVs antigos; a etapa da planilha continua só
      valendo com a opção explícita de gestor, e nunca move fornecedor existente);
    - todos começam com "Fase <número>" -> fase comercial;
    - coluna vazia, mista ou com outros valores -> ambígua (mapeamento obrigatório na prévia)."""
    found = []
    for index, header in enumerate(headers):
        if plain(header) not in AMBIGUOUS:
            continue
        values = [row[index].strip() for row in rows if index < len(row) and row[index].strip()]
        stage_like = bool(values) and all(_stage(v) for v in values)
        phase_like = bool(values) and all(PHASE_VALUE.match(plain(v)) for v in values)
        suggestion = "stage" if stage_like and not phase_like else "phase" if phase_like and not stage_like else None
        reason = ("valores são etapas do Kanban" if suggestion == "stage" else "valores são fases do plano de ação" if suggestion == "phase"
                  else "coluna vazia" if not values else "valores não identificam se é etapa do Kanban ou fase comercial")
        found.append({"header": header, "candidates": list(AMBIGUOUS[plain(header)]), "suggestion": suggestion,
                      "required": suggestion is None, "reason": reason, "examples": list(dict.fromkeys(values))[:5]})
    return found


def suggest_mapping(headers, rows=()):
    mapping, used = {}, set()
    for item in ambiguous_columns(headers, rows):
        used.add(item["header"])
        if item["suggestion"]:
            mapping[item["suggestion"]] = item["header"]
    for header in headers:                        # coluna "#" da planilha = identificador original
        if header.strip() == "#":
            mapping["source_ref"] = header; used.add(header); break
    normalized = {h: plain(h) for h in headers}
    for field, (label, synonyms) in FIELDS.items():
        if field in mapping:
            continue
        for header, value in normalized.items():
            if header in used:
                continue
            if value == plain(label) or value in synonyms:
                mapping[field] = header; used.add(header); break
    return mapping


# ---------------------------------------------------------------------------------------------- execução

def cleanup(db, organization_id):
    """Prévia não confirmada guarda as linhas só por alguns dias."""
    limit = now() - timedelta(days=RUN_RETENTION_DAYS)
    for run in db.scalars(select(SupplierImportRun).where(SupplierImportRun.organization_id == organization_id,
                                                          SupplierImportRun.status == "previewed", SupplierImportRun.created_at < limit)):
        run.data, run.status = {}, "failed"
        run.report = {**(run.report or {}), "expired": True}


def run_scope(db, user, identifier, lock=False):
    query = select(SupplierImportRun).where(SupplierImportRun.id == identifier, SupplierImportRun.organization_id == user.organization_id)
    if user.role not in MANAGERS:
        query = query.where(SupplierImportRun.actor_id == user.id)
    if lock:
        query = query.with_for_update()
    run = db.scalar(query)
    if run is None:
        raise HTTPException(404, "Importação não encontrada.")
    return run


def is_xlsx(file_name, raw):
    return str(file_name or "").lower().endswith(".xlsx") or (raw[:2] == b"PK" and not str(file_name or "").lower().endswith((".csv", ".txt")))


def analyze(db, user, file_name, raw, delimiter=None, sheet=None):
    service.active(user)
    cleanup(db, user.organization_id)
    detection, headers, rows = parse_xlsx(raw, sheet) if is_xlsx(file_name, raw) else parse(raw, delimiter)
    digest = hashlib.sha256(raw).hexdigest()
    previous = db.scalars(select(SupplierImportRun).where(SupplierImportRun.organization_id == user.organization_id,
                                                          SupplierImportRun.file_sha256 == digest,
                                                          SupplierImportRun.status == "completed")
                          .order_by(SupplierImportRun.created_at.desc()).limit(5)).all()
    ambiguous = ambiguous_columns(headers, rows)
    detection = {**detection, "ambiguous": ambiguous}
    run = SupplierImportRun(organization_id=user.organization_id, actor_id=user.id, file_name=(file_name or "fornecedores.csv")[:200],
                            file_sha256=digest, status="previewed", rows_total=len(rows), detection=detection,
                            data={"headers": headers, "rows": rows}, mapping=suggest_mapping(headers, rows), report={})
    db.add(run); db.commit(); db.refresh(run)
    return {"run_id": str(run.id), "file_name": run.file_name, "file_sha256": digest, "rows_total": len(rows),
            "encoding": detection["encoding"], "delimiter": detection["delimiter"], "headers": headers,
            "format": detection.get("format", "csv"), "sheet": detection.get("sheet"), "sheets": detection.get("sheets", []),
            "header_row": detection.get("header_row", 1), "skipped_rows": detection.get("skipped_rows", []),
            "sample": rows[:PREVIEW_ROWS], "mapping": run.mapping, "ambiguous": ambiguous,
            "fields": {k: v[0] for k, v in FIELDS.items()}, "required": ["name"],
            "previous_imports": [{"run_id": str(p.id), "completed_at": p.completed_at.isoformat() if p.completed_at else None,
                                  "created": (p.report or {}).get("summary", {}).get("created", 0)} for p in previous],
            "limits": {"max_rows": MAX_ROWS, "max_bytes": MAX_BYTES, "max_xlsx_bytes": MAX_XLSX_BYTES}}


def _people(db, organization_id):
    users = list(db.scalars(select(User).where(User.organization_id == organization_id, User.active.is_(True))))
    index = {}
    for u in users:
        index[plain(u.name)] = u; index[u.email.casefold()] = u
    return users, index


def _stage(value):
    if not value.strip():
        return None
    key = plain(value).replace(" ", "_")
    if key in service.STAGES:
        return key
    for stage, label in service.STAGES.items():
        if plain(label) == plain(value):
            return stage
    return False


def _date(value):
    value = value.strip()
    if not value:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return False


def row_key(values):
    document = {k: plain(values.get(k, "")) for k in ("name", "cnpj", "company_registration", "website", "email_commercial", "city", "country")}
    return hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()


def _index(db, user):
    """Índices de duplicidade da organização inteira (um passe só), inclusive e-mails de contatos."""
    suppliers = list(db.scalars(select(Supplier).where(Supplier.organization_id == user.organization_id)))
    by = {"cnpj": {}, "registro": {}, "dominio": {}, "nome": {}, "email": {}, "importacao": {}}
    for s in suppliers:
        d = s.data or {}
        add = lambda kind, key: key and by[kind].setdefault(key, set()).add(s.id)
        add("cnpj", service.fiscal_digits(d.get("cnpj")))
        for value in (d.get("company_registration"), d.get("cnpj")):
            add("registro", service.registration_key(value))
        add("dominio", service.site_domain(d.get("website")))
        for value in (s.name, d.get("legal_name"), d.get("trade_name")):
            add("nome", service.normalized_name(value))
        for value in (d.get("email"), d.get("email_commercial")):
            if value: add("email", str(value).strip().casefold())
        add("importacao", ((d.get("import") or {}).get("row_key")))
    for supplier_id, data in db.execute(select(SupplierContact.supplier_id, SupplierContact.data).where(
            SupplierContact.organization_id == user.organization_id)):
        email = str((data or {}).get("email") or "").strip().casefold()
        if email: by["email"].setdefault(email, set()).add(supplier_id)
    return {s.id: s for s in suppliers}, by


def validate(db, user, run, mapping, use_sheet_stage=False, ignored_headers=()):
    """Valida todas as linhas e aponta duplicidades. Não grava fornecedores."""
    headers = run.data.get("headers") or []
    for item in (run.detection or {}).get("ambiguous") or []:
        if item["header"] not in mapping.values() and item["header"] not in ignored_headers:
            raise HTTPException(422, {"code": "ambiguous_column", "header": item["header"],
                                      "message": f"A coluna “{item['header']}” pode ser a etapa do Kanban ou a fase comercial. "
                                                 "Escolha o campo na prévia ou marque para não importar."})
    unknown = {f for f in mapping if f not in FIELDS} | {h for h in mapping.values() if h and h not in headers}
    if unknown:
        raise HTTPException(422, "Mapeamento com campos ou colunas inexistentes: " + ", ".join(sorted(map(str, unknown))[:10]))
    if not mapping.get("name"):
        raise HTTPException(422, "Mapeie a coluna do nome da empresa.")
    if len(set(v for v in mapping.values() if v)) != len([v for v in mapping.values() if v]):
        raise HTTPException(422, "Cada coluna só pode alimentar um campo.")
    if use_sheet_stage and user.role not in MANAGERS:
        raise HTTPException(403, "Somente gestores e desenvolvedores podem usar a etapa informada na planilha.")
    position = {h: i for i, h in enumerate(headers)}
    users, people = _people(db, user.organization_id)
    suppliers, index = _index(db, user)
    owners = {u.id: u.name for u in users}
    seen_in_file = {}
    results, summary = [], {"valid": 0, "errors": 0, "warnings": 0, "duplicates": 0, "strong_duplicates": 0}
    numbers = (run.detection or {}).get("row_numbers") or []
    for position_in_file, row in enumerate(run.data.get("rows") or []):
        number = numbers[position_in_file] if position_in_file < len(numbers) else position_in_file + 2
        values = {field: row[position[header]].strip() for field, header in mapping.items() if header}
        errors, warnings = [], []
        for field, value in values.items():
            if len(value) > MAX_CELL:
                errors.append(f"{FIELDS[field][0]}: acima de {MAX_CELL} caracteres.")
            if value[:1] in ("=", "@") or value[:1] in ("\t", "\r"):
                warnings.append(f"{FIELDS[field][0]}: começa com caractere de fórmula; será gravado como texto e escapado nas exportações.")
        name = values.get("name", "")
        if not name:
            errors.append("Nome da empresa vazio.")
        elif len(name) > 200:
            errors.append("Nome da empresa acima de 200 caracteres.")
        email = values.get("email_commercial", "")
        if email and not EMAIL.match(email):
            errors.append("E-mail comercial inválido.")
        site = values.get("website", "")
        if site and not service.site_domain(site):
            errors.append("Site inválido.")
        uf, country = values.get("uf", ""), plain(values.get("country", ""))
        if uf and len(uf) > 2 and country in ("", "brasil", "brazil"):
            warnings.append("UF com mais de 2 letras: será gravada como estado/província.")
        responsible = user
        if values.get("responsible"):
            person = people.get(plain(values["responsible"])) or people.get(values["responsible"].casefold())
            if person is None:
                errors.append(f"Responsável “{values['responsible'][:80]}” não é usuário ativo da organização. "
                              "Para guardar só o nome, associe a coluna a “Responsável (texto da planilha)”.")
            elif user.role not in MANAGERS and person.id != user.id:
                warnings.append("Você só pode atribuir a si mesmo: o responsável da planilha será ignorado.")
            else:
                responsible = person
        stage = service.ANALYSIS_STAGE
        if values.get("stage"):
            parsed = _stage(values["stage"])
            if parsed is False:
                errors.append(f"Etapa “{values['stage'][:60]}” não existe no Kanban.")
            elif parsed and parsed != stage:
                if use_sheet_stage:
                    stage = parsed
                else:
                    warnings.append("Etapa da planilha ignorada: novos fornecedores entram em Em análise (escolha explícita necessária).")
        due = _date(values.get("next_action_date", ""))
        if due is False:
            errors.append("Prazo da próxima ação inválido (use dd/mm/aaaa).")
        commercial, notes = profile.from_sheet(values)
        warnings.extend(notes)
        key = row_key(values)
        found = {}
        def hit(kind, value):
            for sid in index[kind].get(value, ()) if value else ():
                found.setdefault(sid, set()).add(kind)
        hit("cnpj", service.fiscal_digits(values.get("cnpj")))
        for value in (values.get("company_registration"), values.get("cnpj")):
            hit("registro", service.registration_key(value))
        hit("dominio", service.site_domain(site))
        hit("nome", service.normalized_name(name))
        hit("email", email.casefold())
        hit("importacao", key)
        duplicates = []
        for sid, reasons in found.items():
            s = suppliers[sid]
            visible = user.role in MANAGERS or s.responsible_user_id == user.id
            duplicates.append({"id": str(sid) if visible else None, "name": s.name if visible else "Fornecedor de outro responsável",
                               "stage": service.STAGES.get(s.stage, s.stage) if visible else "", "responsible": owners.get(s.responsible_user_id, "") if visible else "",
                               "reasons": sorted(reasons), "labels": [REASON_LABELS[r] for r in sorted(reasons)],
                               "strong": bool(reasons & set(STRONG_REASONS)), "can_update": visible and not s.archived_at})
        duplicates.sort(key=lambda d: (not d["strong"], d["name"].casefold()))
        file_key = service.normalized_name(name) or None
        domain = service.site_domain(site) or None
        repeated = seen_in_file.get(("d", domain)) or seen_in_file.get(("n", file_key))
        if repeated:
            duplicates.append({"id": None, "name": f"Linha {repeated} desta planilha", "stage": "", "responsible": "", "reasons": ["arquivo"],
                               "labels": [REASON_LABELS["arquivo"]], "strong": True, "can_update": False, "row": repeated})
        if domain: seen_in_file.setdefault(("d", domain), number)
        if file_key: seen_in_file.setdefault(("n", file_key), number)
        strong = any(d["strong"] for d in duplicates)
        suggestion = "create" if not duplicates else "skip"
        results.append({"row": number, "values": values, "errors": errors, "warnings": warnings, "duplicates": duplicates,
                        "commercial": commercial,
                        "stage": stage, "responsible_user_id": str(responsible.id), "responsible": responsible.name,
                        "row_key": key, "suggested_action": suggestion, "needs_decision": bool(duplicates)})
        summary["errors" if errors else "valid"] += 1
        summary["warnings"] += bool(warnings)
        summary["unrecognized"] = summary.get("unrecognized", 0) + bool(commercial.get("original"))
        summary["duplicates"] += bool(duplicates)
        summary["strong_duplicates"] += strong
    run.mapping = mapping
    run.report = {**(run.report or {}), "validated_at": now().isoformat(), "use_sheet_stage": use_sheet_stage, "summary_validation": summary}
    return {"run_id": str(run.id), "rows": results, "summary": summary, "rows_total": len(results),
            "updatable_fields": {k: FIELDS[k][0] for k in UPDATABLE if k in mapping}}


def _commercial(row, user, run, fields=None):
    """Campos comerciais da linha (já normalizados na validação); `fields` limita aos escolhidos na atualização."""
    parsed = dict(row.get("commercial") or {})
    original = parsed.pop("original", {})
    if fields is not None:
        wanted = set(fields)
        if "country" in wanted:
            wanted.add("country_code")
        parsed = {k: v for k, v in parsed.items() if k in wanted}
        original = {k: v for k, v in original.items() if k in wanted}
    meta = {"imported_at": now().isoformat(), "imported_by": str(user.id), "file": run.file_name, "row": row["row"]}
    if (run.detection or {}).get("sheet"):
        meta["sheet"] = run.detection["sheet"]
    if original:
        meta["original"] = original
    return parsed, meta


def _profile(values):
    data = {k: values[k] for k in PROFILE_FIELDS if values.get(k)}
    if data.get("email_commercial"): data.setdefault("email", data["email_commercial"])
    if values.get("uf") and len(values["uf"]) > 2:
        data["province"] = data.pop("uf")
    if "next_action_date" in data:
        data["next_action_date"] = _date(data["next_action_date"]).isoformat()
    if values.get("contact_name"): data["primary_contact"] = values["contact_name"]
    return data


def confirm(db, user, run, mapping, decisions, use_sheet_stage=False, ignored_headers=()):
    """Grava tudo ou nada. Linhas com erro precisam ser ignoradas explicitamente; duplicidades exigem decisão."""
    from app.services import supplier_followups as followups
    if run.status == "completed":
        return {**run.report, "already_imported": True}
    if run.status != "previewed" or not (run.data or {}).get("rows"):
        raise HTTPException(409, "Esta importação não pode mais ser confirmada. Envie o arquivo novamente.")
    checked = validate(db, user, run, mapping, use_sheet_stage, ignored_headers)
    decisions = {int(k): v for k, v in (decisions or {}).items()}
    problems, plan = [], []
    for row in checked["rows"]:
        decision = decisions.get(row["row"]) or {}
        action = decision.get("action") or ("create" if not row["duplicates"] and not row["errors"] else None)
        if action == "skip":
            plan.append((row, "skip", None, [])); continue
        if row["errors"]:
            problems.append({"row": row["row"], "error": "Linha com erro: corrija a planilha ou marque para ignorar.", "details": row["errors"]}); continue
        if row["duplicates"] and action is None:
            problems.append({"row": row["row"], "error": "Possível duplicado: escolha ignorar, atualizar ou criar novo."}); continue
        if action == "create":
            if any(d["strong"] and "arquivo" in d["reasons"] for d in row["duplicates"]) and not decision.get("confirm_distinct"):
                problems.append({"row": row["row"], "error": "Repetida nesta planilha: confirme que é uma empresa distinta."}); continue
            if any(d["strong"] and "arquivo" not in d["reasons"] for d in row["duplicates"]) and not decision.get("confirm_distinct"):
                problems.append({"row": row["row"], "error": "Duplicidade forte (CNPJ/registro/domínio/importação anterior): confirme que é uma empresa distinta."}); continue
            plan.append((row, "create", None, [])); continue
        if action == "update":
            try: target = uuid.UUID(str(decision.get("target_id")))
            except ValueError: target = None
            match = next((d for d in row["duplicates"] if d["id"] == str(target)), None) if target else None
            if not match or not match["can_update"]:
                problems.append({"row": row["row"], "error": "Escolha um fornecedor existente que você pode atualizar."}); continue
            fields = [f for f in decision.get("fields") or [] if f in UPDATABLE and row["values"].get(f)]
            wants_contact = "contact" in (decision.get("fields") or []) and bool(row["values"].get("contact_name") or row["values"].get("email_commercial"))
            if not fields and not wants_contact:
                problems.append({"row": row["row"], "error": "Selecione os campos a atualizar (somente os que têm valor na planilha)."}); continue
            plan.append((row, "update", target, fields)); continue
        problems.append({"row": row["row"], "error": "Ação inválida."})
    if problems:
        raise HTTPException(422, {"code": "import_blocked", "message": f"{len(problems)} linha(s) precisam de ajuste; nada foi importado.",
                                  "problems": problems[:500]})
    stamp = now().isoformat()
    results, summary = [], {"created": 0, "updated": 0, "skipped": 0, "contacts_created": 0}
    try:
        for row, action, target, fields in plan:
            values = row["values"]
            if action == "skip":
                summary["skipped"] += 1; results.append({"row": row["row"], "action": "skipped", "name": values.get("name", "")}); continue
            meta = {"run_id": str(run.id), "file_sha256": run.file_sha256, "row": row["row"], "row_key": row["row_key"],
                    "format": (run.detection or {}).get("format", "csv"),
                    "imported_at": stamp, "imported_by": str(user.id)}
            if action == "create":
                commercial, source = _commercial(row, user, run)
                data = {**_profile(values), "import": meta}
                if commercial or source.get("original"):
                    data["commercial"] = {**commercial, "source": source}
                    if commercial.get("country_code"):
                        data["country"] = profile.country_name(commercial["country_code"])
                supplier = Supplier(organization_id=user.organization_id, responsible_user_id=uuid.UUID(row["responsible_user_id"]),
                                    name=values["name"], stage=row["stage"], score="morno", data=data)
                if supplier.stage == service.ANALYSIS_STAGE:
                    service.mark_analysis_start(supplier, user)
                db.add(supplier); db.flush()
                service.audit(db, supplier, user, "supplier_created", {"name": supplier.name, "stage": supplier.stage})
                service.audit(db, supplier, user, "supplier_imported", {"file": run.file_name, "row": row["row"], "run_id": str(run.id)})
                summary["created"] += 1
            else:
                supplier = service.scope(db, user, target, lock=True)
                card = _profile(values)
                data = dict(supplier.data or {})
                current = dict(data.get("commercial") or {})
                before = {f: (supplier.name if f == "name" else current.get(f) if f in COMMERCIAL_FIELDS else data.get(f, "")) for f in fields}
                for f in fields:
                    if f == "name": supplier.name = values["name"]
                    elif f in card: data[f] = card[f]
                if "email_commercial" in fields and not data.get("email"): data["email"] = card.get("email_commercial", "")
                commercial, source = _commercial(row, user, run, fields)
                if commercial or source.get("original"):
                    current.update(commercial)
                    current["source"] = source
                    data["commercial"] = current
                if "country" in fields:
                    profile.sync_country_text(data, supplier.data or {})
                data["import"] = {**meta, "updated_fields": fields}
                supplier.data = data
                service.audit(db, supplier, user, "supplier_import_updated", {"fields": fields, "before": before, "file": run.file_name, "row": row["row"]})
                service.touch(supplier)
                summary["updated"] += 1
            contact = None
            if values.get("contact_name") or values.get("email_commercial"):
                existing = db.scalars(select(SupplierContact).where(SupplierContact.supplier_id == supplier.id,
                                                                    SupplierContact.organization_id == user.organization_id)).all() if action == "update" else []
                email = values.get("email_commercial", "").casefold()
                same = any((email and str(c.data.get("email", "")).casefold() == email) or
                           (values.get("contact_name") and plain(c.data.get("name", "")) == plain(values["contact_name"])) for c in existing)
                if not same and (action == "create" or "contact" in (decisions.get(row["row"]) or {}).get("fields", [])):
                    contact = SupplierContact(supplier_id=supplier.id, organization_id=user.organization_id, actor_id=user.id,
                                              data={"name": values.get("contact_name") or values.get("email_commercial"), "role": "", "type": "Comercial",
                                                    "email": values.get("email_commercial", ""), "phone": values.get("phone", ""), "whatsapp": "",
                                                    "is_primary": not existing, "notes": "Importado por planilha"})
                    db.add(contact); summary["contacts_created"] += 1
                    service.audit(db, supplier, user, "contact_created", {"name": contact.data["name"], "origin": "importacao"})
            db.flush()
            followups.refresh_supplier(db, supplier)
            results.append({"row": row["row"], "action": "created" if action == "create" else "updated", "supplier_id": str(supplier.id),
                            "name": supplier.name, "stage": service.STAGES.get(supplier.stage, supplier.stage),
                            "contact_created": bool(contact), "fields": fields})
        run.status, run.completed_at = "completed", now()
        run.report = {"summary": summary, "rows": results, "file_name": run.file_name, "file_sha256": run.file_sha256,
                      "completed_at": run.completed_at.isoformat(), "actor": user.name, "use_sheet_stage": use_sheet_stage}
        run.data = {"headers": run.data.get("headers", [])}      # as linhas brutas não ficam guardadas após a importação
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return run.report


TEMPLATE_HEADERS = ["Nome da empresa", "País", "Cidade", "UF / Estado", "Site", "Segmento", "Marcas", "Nome do contato",
                    "E-mail comercial", "Telefone comercial", "Observações", "Responsável", "Etapa do Kanban", "Próxima ação",
                    "Prazo da próxima ação", "CNPJ", "Registro empresarial",
                    "Região", "BU Direcionada", "Classificação", "Grau Imp.", "Giro/Nicho", "Software Y/N", "Potencial de Mercado",
                    "Programação", "Presença BR", "Status Relacionamento", "Fonte / Evento", "Próximas Ações / Comentários",
                    "Score Parceiro", "Fase"]
TEMPLATE_EXAMPLE = ["Exemplo Industrial Ltda", "China", "Shenzhen", "Guangdong", "https://www.exemplo-industrial.example",
                    "Automação", "Marca A; Marca B", "Li Wei", "sales@exemplo-industrial.example", "+86 755 0000-0000",
                    "Linha exemplo (apague esta linha)", "", "Em análise", "Solicitar catálogo e tabela", "15/11/2026", "", "91440300XXXXXXXXXX",
                    "Ásia", "SAG", "P", "3", "N", "N", "Verificar", "", "Não", "Novo", "Feira exemplo", "Enviar e-mail de apresentação",
                    "", "Fase 3 - No semestre (prioridade complementar)"]


def template_csv():
    stream = io.StringIO()
    writer = csv.writer(stream, delimiter=";")
    writer.writerow(TEMPLATE_HEADERS); writer.writerow(TEMPLATE_EXAMPLE)
    return "﻿" + stream.getvalue()
