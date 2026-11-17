"""Adaptadores substituíveis por fonte: reconhecer formato, ler registros, extrair identidade, atributos e ofertas.

Cada adaptador devolve um ``ReadResult`` no modelo comum (variantes + observações + ofertas + rejeições). Um novo
concorrente exige um novo adaptador e testes, sem mudar o comparador. Cabeçalho obrigatório ausente interrompe a carga
com diagnóstico legível (``LayoutError``). Nenhum script contido nos arquivos é executado.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from app.services.catalog_comparison.text import (SCIENTIFIC, clean_text, decimal_or_none, fix_mojibake, gtin_status,
                                                  plain, sha256_file)
from app.services.dimensional_csv import DimensionalCsvAdapter, DimensionalLayoutError, specification_pairs

RULE_VERSION = "adaptadores-1.1.0"


class LayoutError(ValueError):
    """Estrutura incompatível (cabeçalho, manifesto ou contrato): a carga daquela fonte é interrompida."""


@dataclass(slots=True)
class Observation:
    raw_name: str
    raw_value: str
    attribute: str = ""
    normalized: str = ""
    unit: str = ""
    scope: str = "nao_declarado"
    state: str = "observado"
    rule: str = ""
    evidence: dict = field(default_factory=dict)


@dataclass(slots=True)
class Offer:
    condition: str
    price: Decimal | None
    price_raw: str = ""
    price_status: str = "ausente"
    currency: str = ""
    availability: str = ""
    availability_raw: str = ""
    stock_raw: str = ""
    stock_reliable: bool = False
    sale_unit: str = ""
    hidden: bool = False
    blocks: list = field(default_factory=list)


@dataclass
class Variant:
    local_key: str
    logical_line: int | None
    title: str
    brand: str = ""
    manufacturer: str = ""
    manufacturer_status: str = "nao_confirmado"
    model_candidates: list = field(default_factory=list)
    ean: str = ""
    ean_status: str = "ausente"
    family: str = ""
    subtype: str = ""
    role: str = ""
    domain: str = ""
    classification_rule: str = ""
    category: str = ""
    url: str = ""
    flags: dict = field(default_factory=dict)
    description: str = ""
    raw: dict = field(default_factory=dict)
    observations: list = field(default_factory=list)
    offers: list = field(default_factory=list)


@dataclass
class ReadResult:
    source_code: str
    kind: str
    file_name: str
    sha256: str
    rule_version: str
    variants: list
    rejections: list                     # (linha lógica, motivo, dados brutos)
    read: int
    diagnostics: dict = field(default_factory=dict)
    issues: list = field(default_factory=list)          # pendências declaradas pela própria fonte (pendencias.csv do pacote)


def price_offer(condition, raw, *, hidden=False, blocks=(), currency=""):
    text = "" if raw is None else str(raw).strip()
    value = decimal_or_none(text)
    if not text:
        status, value = "ausente", None
    elif value is None:
        status = "invalido"
    elif value == 0:
        status, value = "zero_na_origem", None          # zero não representa preço gratuito
    elif value < 0:
        status, value = "negativo_na_origem", None
    else:
        status = "positivo"
    return Offer(condition=condition, price=value, price_raw=text, price_status=status, hidden=hidden,
                 blocks=list(blocks), currency=currency)


# ---------------------------------------------------------------------------------------------------------- próprios
OWN_REQUIRED = ("produto_id", "empresa", "id_origem", "sku", "nome", "familia", "subtipo", "atributos_canonicos",
                "preco", "preco_status", "comparacao_preco_conclusiva", "snapshot_sha256", "linha_logica")
OWN_ID = re.compile(r"^(portwell|choice):[0-9]+$")
STOCK_STATUS = {"em_estoque": "em_estoque", "instock": "em_estoque", "fora_de_estoque": "indisponivel",
                "outofstock": "indisponivel", "sob_encomenda": "sob_encomenda", "onbackorder": "sob_encomenda"}


class OwnPackageAdapter:
    """Pacote tratado ``Base_<Empresa>_PRM_Completa.zip``: lê UMA representação lógica (produtos.jsonl + observacoes.jsonl).

    SQLite, CSV e XLSX do pacote são visões alternativas dos mesmos registros e não são importados como base adicional.
    O manifesto (SHA-256 de cada arquivo) e o contrato são validados antes de qualquer leitura."""
    kind = "own"

    def detect(self, path: Path) -> str | None:
        if path.suffix.lower() != ".zip":
            return None
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            manifest = next((n for n in names if n.endswith("/manifesto.json") or n == "manifesto.json"), None)
            if not manifest:
                return None
            empresa = json.loads(archive.read(manifest)).get("empresa")
        return empresa if empresa in {"portwell", "choice"} else None

    def read(self, path: Path) -> ReadResult:
        digest = sha256_file(path)
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            prefix = next(n[: -len("manifesto.json")] for n in names if n.endswith("manifesto.json"))
            manifest = json.loads(archive.read(prefix + "manifesto.json"))
            checked = []
            for entry in manifest.get("arquivos", []):          # integridade do pacote
                member = prefix + entry["nome"]
                if member not in names:
                    raise LayoutError(f"Pacote {path.name}: arquivo do manifesto ausente: {entry['nome']}")
                data_hash = hashlib.sha256(archive.read(member)).hexdigest()
                if data_hash != entry["sha256"]:
                    raise LayoutError(f"Pacote {path.name}: SHA-256 divergente em {entry['nome']}")
                checked.append(entry["nome"])
            contract = json.loads(archive.read(prefix + "contrato.json"))
            required = tuple(contract.get("required") or OWN_REQUIRED)
            observations = {}
            for number, line in enumerate(io.TextIOWrapper(archive.open(prefix + "observacoes.jsonl"), encoding="utf-8"), 1):
                if not line.strip():
                    continue
                item = json.loads(line)
                observations.setdefault(item["produto_id"], []).append((number, item))
            variants, rejections, read = [], [], 0
            for number, line in enumerate(io.TextIOWrapper(archive.open(prefix + "produtos.jsonl"), encoding="utf-8"), 1):
                if not line.strip():
                    continue
                read += 1
                product = json.loads(line)
                missing = [key for key in required if key not in product]
                if missing or not OWN_ID.match(str(product.get("produto_id") or "")) or product.get("empresa") != manifest["empresa"]:
                    rejections.append((product.get("linha_logica"), "contrato: campos ausentes ou identidade inválida "
                                       + ",".join(missing), {"produto_id": product.get("produto_id")}))
                    continue
                variants.append(self._variant(product, observations.get(product["produto_id"], []), number))
            issues = []
            if prefix + "pendencias.csv" in names:       # dado tabular conferido pelo manifesto; nunca código
                reader = csv.DictReader(io.TextIOWrapper(archive.open(prefix + "pendencias.csv"), encoding="utf-8-sig"))
                for number, row in enumerate(reader, 2):
                    if (row.get("status") or "aberta").strip().lower() not in {"aberta", "pendente", ""}:
                        continue
                    issues.append({"key": row.get("produto_id", ""), "code": row.get("codigo", ""), "field": row.get("campo", ""),
                                   "severity": row.get("severidade", ""), "detail": row.get("detalhe", ""),
                                   "action": row.get("acao_recomendada", ""),
                                   "evidence": {"arquivo": "pendencias.csv", "linha": number, "pendencia_id": row.get("pendencia_id")}})
        empresa = manifest["empresa"]
        orphan = set(observations) - {v.local_key for v in variants}
        return ReadResult(source_code=empresa, kind="own", file_name=path.name, sha256=digest,
                          rule_version=f"{manifest.get('versao')}+{RULE_VERSION}", variants=variants, rejections=rejections,
                          read=read, diagnostics={"manifesto": manifest.get("versao"), "arquivos_verificados": len(checked),
                                                  "observacoes_orfas": len(orphan), "contrato": contract.get("$id"),
                                                  "representacao": "produtos.jsonl + observacoes.jsonl",
                                                  "pendencias_abertas": len(issues)}, issues=issues)

    def _variant(self, p, observations, jsonl_line):
        title = p.get("nome") or p.get("nome_original") or ""
        hidden = (p.get("ocultar_preco") or "").lower() == "yes"
        blocks = list(p.get("bloqueios_preco") or [])
        offers = [price_offer("regular", p.get("preco"), hidden=hidden, blocks=blocks, currency=p.get("moeda") or "")]
        if p.get("preco_promocional") is not None:
            offers.append(price_offer("promocional", p.get("preco_promocional"), hidden=hidden, blocks=blocks,
                                      currency=p.get("moeda") or ""))
        for offer in offers:
            offer.availability = STOCK_STATUS.get(plain(p.get("estoque_status") or "").replace(" ", "_"), p.get("estoque_status") or "")
            offer.availability_raw = p.get("estoque_status") or ""
            offer.stock_raw = "" if p.get("estoque_quantidade") is None else str(p.get("estoque_quantidade"))
            offer.sale_unit = p.get("unidade_venda") or ""
            if offer.price_status == "zero_na_origem":
                offer.price_status = "zero_na_origem"
        obs = []
        for number, o in observations:
            obs.append(Observation(
                raw_name=o.get("nome_original") or "", raw_value="" if o.get("valor_original") is None else str(o.get("valor_original")),
                attribute=o.get("atributo") or "", normalized="" if o.get("valor_normalizado") is None else str(o.get("valor_normalizado")),
                unit=o.get("unidade") or "", scope=o.get("escopo") or "nao_declarado",
                state="ativo" if o.get("ativo_canonico") else ("conflito" if "conflit" in (o.get("status") or "") else "inativo"),
                rule=f"{o.get('origem')}:{o.get('base_valor')}",
                evidence={"arquivo": "observacoes.jsonl", "linha_jsonl": number, "linha_logica": o.get("linha_logica"),
                          "referencia": o.get("referencia"), "observacao_id": o.get("observacao_id"), "status": o.get("status"),
                          "usavel_filtro": o.get("usavel_filtro")}))
        raw = {k: v for k, v in p.items() if k not in {"atributos_canonicos", "descricao_texto"}}
        raw["atributos_canonicos"] = {k: {"texto": v.get("texto"), "status": v.get("status"), "escopo": v.get("escopo"),
                                          "observacao_id": v.get("observacao_id"), "base_valor": v.get("base_valor")}
                                      for k, v in (p.get("atributos_canonicos") or {}).items()}
        flags = {"elegivel_catalogo_comercial": bool(p.get("elegivel_catalogo_comercial")), "visibilidade": p.get("visibilidade"),
                 "publicado": p.get("publicado"), "pendencias_altas": p.get("pendencias_altas") or 0,
                 "status_comparacao_tecnica": p.get("status_comparacao_tecnica"), "sku": p.get("sku"),
                 "sku_valido": p.get("sku_valido"), "gtin_candidato": p.get("gtin_candidato"),
                 "bloqueios_preco": blocks, "bloqueios_tecnicos": p.get("bloqueios_tecnicos") or [],
                 "jsonl_line": jsonl_line}
        if not p.get("elegivel_catalogo_comercial"):
            flags["fora_comercial"] = True
        if plain(title).startswith("teste") or plain(title) == "produto teste":
            flags["teste"] = True
        models = [p["modelo_candidato"]] if p.get("modelo_candidato") else []
        return Variant(local_key=p["produto_id"], logical_line=p.get("linha_logica"), title=title, brand=p.get("fabricante") or "",
                       manufacturer=p.get("fabricante") or "", manufacturer_status=p.get("fabricante_status") or "nao_confirmado",
                       model_candidates=models, ean=p.get("gtin") or "", ean_status=gtin_status(p.get("gtin") or ""),
                       family=p.get("familia") or "", subtype=p.get("subtipo") or "", role=p.get("papel_comercial") or "",
                       domain=p.get("dominio") or "", classification_rule="pacote:" + (p.get("regra_classificacao") or ""),
                       category=" | ".join(p.get("categorias") or []), url="", flags=flags,
                       description=clean_text(p.get("descricao_texto") or ""), raw=raw, observations=obs, offers=offers)


# --------------------------------------------------------------------------------------------------------------- Eco
ECO_HEADERS = ("Codigo", "Nome", "link", "Marca", "Preco_pix", "Preco_cartao", "Estoque", "Descricao")
ECO_AVAILABILITY = {"em estoque": "em_estoque", "fora de estoque": "indisponivel", "https://schema.org/backorder": "sob_encomenda",
                    "https://schema.org/instock": "em_estoque", "https://schema.org/outofstock": "indisponivel",
                    "sob encomenda": "sob_encomenda"}
SPEC_START = re.compile(r"Especifica[çc][õo]es t[ée]cnicas de\s+(\S+)\s+Caracter[íi]stica\s+Detalhes\s+", re.I)
SENTENCE_START = re.compile(r"\s(?:O|A|Os|As|Este|Esta|Estes|Estas|Com|Desenvolvid[oa]|Projetad[oa]|Ideal|Indicad[oa]|Fabricad[oa]|"
                            r"Apresentamos|Conheça|Descubra|Explore|Garanta|Otimize|Aproveite|Confira|Eleve|Transforme)\s+[A-Za-zÀ-ú]")
MAX_VALUE_WORDS = 30
BASE_LABELS = (
    "Marca", "Modelo", "Tensão", "Tensão Nominal", "Tensão de alimentação", "Tensão de Alimentação", "Tensão Operacional",
    "Tensão operacional", "Tensão de Entrada", "Tensão de Saída", "Tensão nominal de controle", "Tensão de comando",
    "Tensão da Bobina", "Corrente", "Corrente Nominal", "Corrente de Saída", "Corrente de saída", "Corrente Máxima",
    "Potência", "Potência Nominal", "Frequência", "Frequência da Linha", "Número de Fases", "Quantidade de Polos",
    "Número de Polos", "Curva", "Capacidade de Interrupção", "Capacidade de sobrecarga", "Faixa de ajuste",
    "Faixa de Ajuste", "Proteção (Grau IP)", "Grau de Proteção", "Grau de proteção", "Proteção", "Cor", "Material",
    "Diâmetro", "Diâmetro de Furação", "Diâmetro de furação", "Furação", "Contato", "Contatos", "Contato Auxiliar",
    "Contatos Auxiliares", "Função", "Tipo", "Tipo de Contato", "Acionamento", "Operação", "Posições", "Número de Posições",
    "Conexão", "Tipo de Conexão", "Fixação", "Montagem", "Temperatura", "Temperatura de Operação", "Dimensões", "Peso",
    "Comprimento", "Largura", "Altura", "Bitola", "Seção", "Quantidade de Vias", "Formação", "Processador", "Memória",
    "Armazenamento", "Sistema Operacional", "USB", "Ethernet", "LAN", "COM", "Display", "Tela", "Tamanho da Tela",
    "Resolução", "Touch", "Tipo de Touch", "GPU", "SOM", "Portas", "Portas ethernet", "Número de Portas", "Velocidade",
    "Protocolo", "Protocolos", "Comunicação", "Interface", "Entradas Digitais", "Saídas Digitais", "Entradas", "Saídas",
    "Entradas analógicas", "Saídas analógicas", "Alimentação", "Torque", "Rotação", "Flange", "Eixo", "Diâmetro do Eixo",
    "Resolução (PPR)", "Saída", "Tipo de Saída", "Distância Sensora", "Sensor", "Nível de Segurança", "Categoria",
    "Saída Teste", "Classe", "Classe de Exatidão", "Classe de Precisão", "Relação", "Primário", "Secundário", "Janela",
    "Abertura", "Bloqueável", "Tamanho", "Linhas de exibição", "Caracteres por linha", "Cores de fundo",
    "Software de configuração", "Certificação", "Garantia", "Aplicação", "Compatibilidade", "Referência",
)


def _mine_eco_labels(blocks, brands=()):
    """Rótulos recorrentes nas fichas Eco: n-grama capitalizado seguido de valor numérico na maior parte das vezes.

    Descarta n-gramas que contêm marca ("Marca Eaton Diâmetro") ou que começam por palavra que costuma ser VALOR
    ("3 Polos Faixa…"), além de palavras minúsculas soltas ("em", "com")."""
    brand_words = {plain(b).split()[0] for b in brands if plain(b)}
    counts, numeric, after_digit, seen_word = Counter(), Counter(), Counter(), Counter()
    for block in blocks:
        tokens = block.split()
        for i, token in enumerate(tokens):
            seen_word[plain(token)] += 1
            if i and tokens[i - 1][:1].isdigit():
                after_digit[plain(token)] += 1
        for i, token in enumerate(tokens):
            if not token[:1].isupper() or token[:1].isdigit():
                continue
            for size in (1, 2, 3, 4):
                gram = tokens[i:i + size]
                if len(gram) < size or any(w[:1].isdigit() for w in gram):
                    break
                label = " ".join(gram)
                nxt = tokens[i + size] if i + size < len(tokens) else ""
                counts[label] += 1
                if nxt[:1].isdigit() or re.match(r"IP\d|±|\(", nxt):
                    numeric[label] += 1
    base_starts = {plain(l).split()[0] for l in BASE_LABELS}
    mined = set()
    for label, n in counts.items():
        if len(label.split()) < 2 or any(any(ch.isdigit() for ch in w) for w in label.split()):
            continue                                   # rótulos de uma palavra vêm só do vocabulário-base
        words = [plain(w) for w in label.split()]
        if any(w in base_starts for w in words[1:]):
            continue                                   # "Cor Preto Tamanho": contém valor + outro rótulo
        first = words[0] if words else ""
        if not first or first in brand_words or any(w in brand_words for w in words[1:]):
            continue
        if seen_word[first] and after_digit[first] / seen_word[first] >= 0.3:
            continue                                   # palavra típica de valor ("Polos", "Fases")
        if n >= 40 and numeric[label] / n >= 0.6 and (len(words) > 1 or n >= 200):
            mined.add(label)
    return mined


def split_labeled(block: str, labels, require_capital=True) -> tuple[list[tuple[str, str]], str]:
    """Separa "Rótulo valor Rótulo valor" pelo vocabulário (rótulo mais longo primeiro). Devolve pares e resíduo."""
    index = {}
    for label in labels:
        key = plain(label)
        if key:
            index.setdefault(key.split()[0], set()).add(key)
    tokens = block.split()
    plain_tokens = [plain(t) for t in tokens]
    pairs, current, value, residual = [], None, [], []
    i = 0
    while i < len(tokens):
        first = plain_tokens[i]
        match = None
        capital_ok = not require_capital or tokens[i][:1].isupper()
        for candidate in (sorted(index.get(first.split()[0] if first else "", ()), key=lambda c: -len(c.split())) if capital_ok else ()):
            size = len(candidate.split())
            if " ".join(p for p in plain_tokens[i:i + size] if p) == candidate:
                match = (candidate, size)
                break
        if match and (current is None or value):
            if current is not None:
                pairs.append((current, " ".join(value)))
            current, value = " ".join(tokens[i:i + match[1]]), []
            i += match[1]
            continue
        (value if current is not None else residual).append(tokens[i])
        i += 1
    if current is not None:
        pairs.append((current, " ".join(value)))
    return pairs, " ".join(residual)


class EcoXlsxAdapter:
    kind = "external"
    source_code = "eco"

    def detect(self, path: Path) -> str | None:
        if path.suffix.lower() not in {".xlsx", ".xlsm"}:
            return None
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=True)
        try:
            if "Produtos" not in book.sheetnames:
                return None
            header = next(book["Produtos"].iter_rows(max_row=1, values_only=True))
            return "eco" if set(ECO_HEADERS) <= {str(h) for h in header if h} else None
        finally:
            book.close()

    def read(self, path: Path, extra_labels=()) -> ReadResult:
        from openpyxl import load_workbook
        digest = sha256_file(path)
        book = load_workbook(path, read_only=True)
        try:
            sheet = book["Produtos"]
            rows = sheet.iter_rows(values_only=True)
            header = [str(h) if h is not None else "" for h in next(rows)]
            missing = [h for h in ECO_HEADERS if h not in header]
            if missing:
                raise LayoutError(f"Eco: colunas obrigatórias ausentes {missing}; carga interrompida.")
            position = {name: header.index(name) for name in ECO_HEADERS}
            records = [(number, row) for number, row in enumerate(rows, 2)]
        finally:
            book.close()
        texts = {}
        for number, row in records:
            description, repaired = fix_mojibake(clean_text(row[position["Descricao"]]))
            texts[number] = (description, repaired)
        blocks = []
        for description, _ in texts.values():
            match = SPEC_START.search(description)
            if match:
                blocks.append(description[match.end():match.end() + 1500])
        labels = set(BASE_LABELS) | set(extra_labels) | _mine_eco_labels(blocks, {clean_text(r[position["Marca"]]) for _, r in records})
        variants, rejections, seen = [], [], set()
        for number, row in records:
            code = "" if row[position["Codigo"]] is None else str(row[position["Codigo"]]).strip()
            if not code:
                rejections.append((number, "codigo_vazio", {k: str(row[i])[:200] for k, i in position.items() if row[i] is not None}))
                continue
            if code in seen:
                rejections.append((number, "codigo_duplicado", {"Codigo": code}))
                continue
            seen.add(code)
            variants.append(self._variant(number, row, position, code, texts[number], labels))
        return ReadResult(source_code="eco", kind="external", file_name=path.name, sha256=digest, rule_version=RULE_VERSION,
                          variants=variants, rejections=rejections, read=len(records),
                          diagnostics={"aba": "Produtos", "colunas": header, "rotulos_vocabulario": len(labels)})

    def _variant(self, number, row, position, code, text, labels):
        description, repaired = text
        title = clean_text(row[position["Nome"]])
        brand = clean_text(row[position["Marca"]])
        availability_raw = clean_text(row[position["Estoque"]])
        availability = ECO_AVAILABILITY.get(availability_raw.lower(), "nao_mapeada")
        offers = []
        for condition, column in (("pix", "Preco_pix"), ("cartao", "Preco_cartao")):
            offer = price_offer(condition, row[position[column]], blocks=["moeda_nao_confirmada", "data_observacao_ausente",
                                                                         "unidade_venda_ausente", "tributos_frete_nao_confirmados"])
            offer.availability, offer.availability_raw = availability, availability_raw
            offers.append(offer)
        observations, flags = [], {}
        if repaired:
            flags["codificacao_reparada"] = True
        match = SPEC_START.search(description)
        if match:
            tail = description[match.end():]
            end = SENTENCE_START.search(tail)
            block, institutional = (tail[:end.start()], tail[end.start():]) if end else (tail, "")
            pairs, residual = split_labeled(block, labels)
            for label, value in pairs:
                words = value.split()
                if len(words) > MAX_VALUE_WORDS:          # texto corrido depois do último rótulo: institucional, não valor
                    institutional = " ".join(words[MAX_VALUE_WORDS:]) + " " + institutional
                    value = " ".join(words[:MAX_VALUE_WORDS])
                observations.append(Observation(raw_name=label, raw_value=value.strip(" ,;"), rule="eco:rotulo_vocabulario",
                                                evidence={"arquivo": "Produtos", "linha": number, "coluna": "Descricao",
                                                          "trecho": f"{label} {value}"[:300]}))
            if residual:
                observations.append(Observation(raw_name="", raw_value=residual[:2000], state="residual", rule="eco:residuo",
                                                evidence={"arquivo": "Produtos", "linha": number, "coluna": "Descricao"}))
            flags["texto_institucional_separado"] = bool(institutional)
        else:
            flags["sem_especificacao"] = True
        if code == "4574" or plain(title) == "produto teste":
            flags.update(teste=True, fora_comercial=True)
        return Variant(local_key=f"eco:{code}", logical_line=number, title=title, brand=brand, url=clean_text(row[position["link"]]),
                       description=description, flags=flags, observations=observations, offers=offers,
                       raw={"Codigo": code, "Nome": row[position["Nome"]], "Marca": row[position["Marca"]],
                            "Preco_pix": row[position["Preco_pix"]], "Preco_cartao": row[position["Preco_cartao"]],
                            "Estoque": row[position["Estoque"]], "link": row[position["link"]]})


# ------------------------------------------------------------------------------------------------------- Dimensional
DIM_AVAILABILITY = {"em estoque": "em_estoque", "indisponivel": "indisponivel", "sob encomenda": "sob_encomenda",
                    "esgotado": "indisponivel"}
MEDIA_LABELS = {"imagem 360", "relatorio de sustentabilidade", "prefixo 360"}


class DimensionalCsvSource:
    kind = "external"
    source_code = "dimensional"

    def detect(self, path: Path) -> str | None:
        if path.suffix.lower() != ".csv":
            return None
        with open(path, encoding="utf-8-sig", newline="") as stream:
            header = next(csv.reader(stream))
        return "dimensional" if {"product_id", "sku", "especificacoes", "preco_de"} <= set(header) else None

    def read(self, path: Path) -> ReadResult:
        digest = sha256_file(path)
        adapter = DimensionalCsvAdapter()
        with open(path, encoding="utf-8-sig", newline="") as stream:
            try:
                layout = adapter.validate_layout(next(csv.reader(stream)))
            except (DimensionalLayoutError, StopIteration) as exc:
                raise LayoutError(f"Dimensional: {exc}; carga interrompida.") from exc
        variants, rejections, read, seen = [], [], 0, set()
        try:
            for record in adapter.iter_source_records(path):     # valida as 20 colunas; multilinha e aspas pelo csv padrão
                read += 1
                raw = record.raw
                sku = raw["sku"].strip()
                if not sku:
                    rejections.append((record.number, "sku_vazio", {"product_id": raw.get("product_id")}))
                    continue
                if sku in seen:
                    rejections.append((record.number, "sku_duplicado", {"sku": sku}))
                    continue
                seen.add(sku)
                variants.append(self._variant(record, raw, sku))
        except DimensionalLayoutError as exc:
            raise LayoutError(f"Dimensional: {exc}; carga interrompida.") from exc
        groups = Counter(v.raw.get("product_id") for v in variants)
        for v in variants:
            if groups[v.raw.get("product_id")] > 1:
                v.flags["pagina_com_varias_variantes"] = groups[v.raw.get("product_id")]
        return ReadResult(source_code="dimensional", kind="external", file_name=path.name, sha256=digest, rule_version=RULE_VERSION,
                          variants=variants, rejections=rejections, read=read,
                          diagnostics={"colunas_extras": layout.get("extra", []), "colunas": 20 + len(layout.get("extra", [])),
                                       "paginas_com_varias_variantes": sum(1 for c in groups.values() if c > 1)})

    def _variant(self, record, raw, sku):
        flags, observations = {}, []
        evidence = lambda column, text="": {"arquivo": "csv", "registro": record.number, "linhas_fisicas":
                                            [record.first_physical_line, record.last_physical_line], "coluna": column,
                                            **({"trecho": text[:300]} if text else {})}
        reference = raw["referencia"].strip()
        if SCIENTIFIC.fullmatch(reference):
            flags["referencia_notacao_cientifica"] = True        # nunca "recuperada" via float
        ncm = raw["ncm"].strip()
        if ncm.startswith(("http://", "https://")):
            flags["ncm_com_url"] = True                          # erro de tipo: não vira NCM nem ficha técnica
            observations.append(Observation(raw_name="ncm", raw_value=ncm, state="erro_tipo", rule="dimensional:ncm_url",
                                            evidence=evidence("ncm")))
        elif ncm and not re.fullmatch(r"\d{8}", ncm):
            flags["ncm_invalido"] = True
        specs = raw["especificacoes"].strip()
        if not specs:
            flags["sem_especificacao"] = True
        else:
            pairs = specification_pairs(specs)
            labels = [plain(k) for k, _ in pairs]
            if pairs and all(label in MEDIA_LABELS for label in labels):
                flags["especificacao_somente_midia"] = True
            for key, value in pairs:
                if plain(key) in MEDIA_LABELS:
                    continue
                observations.append(Observation(raw_name=key, raw_value=value, rule="dimensional:par_rotulo_valor",
                                                evidence=evidence("especificacoes", f"{key}: {value}")))
            residual = [s.strip() for s in specs.split(" | ") if ":" not in s and s.strip()]
            if residual:
                observations.append(Observation(raw_name="", raw_value=" | ".join(residual)[:2000], state="residual",
                                                rule="dimensional:residuo", evidence=evidence("especificacoes")))
            if "_xlfn." in specs:
                flags["formula_textual_invalida"] = True
        blocks = ["moeda_nao_confirmada", "data_observacao_ausente", "unidade_venda_ausente", "tributos_frete_nao_confirmados"]
        availability = DIM_AVAILABILITY.get(plain(raw["disponibilidade"]), "nao_mapeada")
        offers = []
        for condition, column in (("atual", "preco"), ("lista", "preco_de")):
            offer = price_offer(condition, raw[column], blocks=blocks)
            offer.availability, offer.availability_raw = availability, raw["disponibilidade"]
            offer.stock_raw = raw["estoque"]
            offer.stock_reliable = False                            # 99999 e demais quantidades não verificadas
            offers.append(offer)
        if raw["estoque"].strip() == "99999":
            flags["estoque_sentinela"] = True
        ean = raw["ean"].strip()
        description = " ".join(x for x in (clean_text(raw["descricao_curta"]), clean_text(raw["descricao_completa"])) if x)
        models = [reference] if reference and not flags.get("referencia_notacao_cientifica") else []
        return Variant(local_key=f"dimensional:{sku}", logical_line=record.number, title=clean_text(raw["nome"]),
                       brand=clean_text(raw["marca"]), model_candidates=models, ean=ean, ean_status=gtin_status(ean),
                       category=clean_text(raw["categoria"]), url=raw["url"].strip(), flags=flags, description=description,
                       observations=observations, offers=offers,
                       raw={k: raw[k] for k in ("product_id", "sku", "referencia", "ean", "ncm", "marca", "categoria", "preco",
                                                "preco_de", "estoque", "disponibilidade", "datasheet", "url")})


# ------------------------------------------------------------------------------------------- catálogo de fabricante
MANUFACTURER_FORMAT = "prm-catalogo-fabricante-1"
MANUFACTURER_RULES = "fabricante-1.1.0"
# Fabricantes coletados pelo Radar (catálogo completo). O arquivo é gerado pelo PRM a partir do que foi observado no site
# oficial (Radar -> "Arquivo para o Comparador"); sem preço publicado, portanto sem oferta comparável.
MANUFACTURER_SOURCES = {"sincevision": "SinceVision", "beasensors-asia": "BEA Sensors Asia"}
MANUFACTURER_HEADERS = ("formato", "fabricante_codigo", "fabricante", "codigo", "modelo", "nome", "marca", "categoria",
                        "tipo_registro", "descricao", "url", "coletado_em", "especificacoes")


def _unquote_cell(value):
    """Desfaz a neutralização de fórmula do comparator_file (apóstrofo antes de = + - @), preservando o dado coletado."""
    if value.startswith("'") and value[1:].lstrip(" \t").startswith(("=", "+", "-", "@", "\t", "\r")):
        return value[1:]
    return value


class ManufacturerCatalogAdapter:
    """CSV prm-catalogo-fabricante-1: um registro por produto do catálogo oficial do fabricante.

    Código = part number publicado pelo fabricante. Sem part number publicado (famílias, versões e acessórios da BEA), o
    registro entra identificado pelo nome do modelo (chave ``fonte:modelo:NOME``, sinalizado ``codigo_nao_publicado``),
    porque continua sendo um produto do catálogo oficial; sem código nem modelo/nome é rejeitado (codigo_vazio).
    Especificações vêm do JSON coletado (rótulo -> valor); cada uma vira uma observação com evidência da linha."""
    kind = "external"

    def detect(self, path: Path) -> str | None:
        if path.suffix.lower() != ".csv":
            return None
        with open(path, encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, delimiter=";")
            header = next(reader)
            if tuple(header) != MANUFACTURER_HEADERS:
                return None
            first = next(reader, None)
        if not first or first[0] != MANUFACTURER_FORMAT or first[1] not in MANUFACTURER_SOURCES:
            return None
        return first[1]

    def read(self, path: Path) -> ReadResult:
        digest = sha256_file(path)
        with open(path, encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, delimiter=";")
            header = next(reader)
            if tuple(header) != MANUFACTURER_HEADERS:
                raise LayoutError("Catálogo de fabricante: cabeçalho diferente do formato prm-catalogo-fabricante-1.")
            records = [(n, dict(zip(header, [_unquote_cell(c) for c in row]))) for n, row in enumerate(reader, 2)
                       if any(c.strip() for c in row)]
        codes = {r["fabricante_codigo"] for _, r in records}
        if len(codes) != 1 or not codes <= set(MANUFACTURER_SOURCES) or any(r["formato"] != MANUFACTURER_FORMAT for _, r in records):
            raise LayoutError("Catálogo de fabricante: o arquivo deve conter um único fabricante conhecido no formato esperado.")
        source = codes.pop()
        variants, rejections, seen = [], [], set()
        for number, raw in records:
            code = raw["codigo"].strip()
            model_name = clean_text(raw["modelo"]) or clean_text(raw["nome"])
            if not code and not model_name:
                rejections.append((number, "codigo_vazio", {k: raw[k][:200] for k in ("nome", "modelo", "tipo_registro", "url")}))
                continue
            identity = code or f"modelo:{model_name.upper()}"
            if identity in seen:
                rejections.append((number, "codigo_duplicado", {"codigo": code or model_name}))
                continue
            seen.add(identity)
            try:
                specs = json.loads(raw["especificacoes"] or "{}")
            except json.JSONDecodeError:
                specs = {}
            observations = [Observation(raw_name=str(k), raw_value=str(v), rule="fabricante:especificacao",
                                        evidence={"arquivo": path.name, "linha": number, "coluna": "especificacoes", "trecho": f"{k}: {v}"[:300]})
                            for k, v in specs.items() if str(v).strip()]
            brand = clean_text(raw["marca"]) or MANUFACTURER_SOURCES[source]
            models = ([code] + ([raw["modelo"]] if raw["modelo"] and raw["modelo"] != code else [])) if code else []
            flags = {"fabricante": True, "sem_preco_publicado": True}
            if not code:
                flags["codigo_nao_publicado"] = True
            if not observations:
                flags["sem_especificacao"] = True
            variants.append(Variant(local_key=f"{source}:{identity}"[:120], logical_line=number, title=clean_text(raw["nome"]), brand=brand,
                                    manufacturer=brand, manufacturer_status="declarado", model_candidates=models,
                                    category=clean_text(raw["categoria"]), url=clean_text(raw["url"]), description=clean_text(raw["descricao"]),
                                    flags=flags, observations=observations, offers=[],
                                    raw={k: raw[k] for k in ("codigo", "modelo", "nome", "marca", "categoria", "tipo_registro", "url", "coletado_em")}))
        return ReadResult(source_code=source, kind="external", file_name=path.name, sha256=digest, rule_version=MANUFACTURER_RULES,
                          variants=variants, rejections=rejections, read=len(records),
                          diagnostics={"formato": MANUFACTURER_FORMAT, "fabricante": MANUFACTURER_SOURCES[source]})


ADAPTERS = (OwnPackageAdapter(), EcoXlsxAdapter(), DimensionalCsvSource(), ManufacturerCatalogAdapter())


def discover_inputs(directory: Path):
    """Identifica cada arquivo pela estrutura (não pelo nome). Arquivos desconhecidos são listados, nunca lidos à força."""
    from .revised_packages import RevisedPackageAdapter
    adapters = (RevisedPackageAdapter(), *ADAPTERS)
    found, unknown = {}, []
    for path in sorted(Path(directory).iterdir()):
        if not path.is_file() or path.suffix.lower() not in {".zip", ".xlsx", ".xlsm", ".csv"}:
            continue
        code = None
        for adapter in adapters:
            try:
                code = adapter.detect(path)
            except (zipfile.BadZipFile, OSError, StopIteration, KeyError, ValueError):
                code = None
            if code:
                if code in found:
                    raise LayoutError(f"Mais de um arquivo reconhecido para a fonte {code}: {found[code][0].name} e {path.name}")
                found[code] = (path, adapter)
                break
        if not code:
            unknown.append(path.name)
    return found, unknown
