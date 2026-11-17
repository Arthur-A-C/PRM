"""Read revised competitor packages as data; never execute bundled scripts.

JSONL is the sole imported representation. Every manifest member is verified in
chunks, including alternative representations, before constructing variants.
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import zipfile
from pathlib import PurePosixPath

from .adapters import LayoutError, Observation, ReadResult, Variant, price_offer
from .text import gtin_status, sha256_file

VERSION = "revised-packages-2.0.0"


def _compact(obj):
    """Cada linha JSONL é lida em separado, então as mesmas chaves (e valores curtos repetidos, como status e método)
    virariam milhões de cópias idênticas. Compartilhar essas strings não muda nenhum valor, só a memória: o pacote
    Dimensional (730 mil observações) passava de 4,5 GB só na leitura."""
    return {sys.intern(k): (sys.intern(v) if isinstance(v, str) and len(v) <= 40 else v) for k, v in obj.items()}


def _rows(archive, member):
    with archive.open(member) as stream:
        for line in io.TextIOWrapper(stream, encoding="utf-8-sig"):
            if line.strip():
                yield json.loads(line, object_hook=_compact)


def inspect_package(archive):
    names = archive.namelist()
    manifests = [n for n in names if PurePosixPath(n).name == "manifesto.json"]
    if len(manifests) != 1 or len(names) != len(set(names)):
        raise LayoutError("Pacote com manifesto ausente/ambíguo ou arquivos duplicados")
    prefix = manifests[0][:-len("manifesto.json")]
    metadata = {name: json.loads(archive.read(prefix + name + ".json"))
                for name in ("manifesto", "contrato", "resumo", "validacao")}
    # Read integration instructions for provenance only, never as executable input.
    archive.read(prefix + "INTEGRACAO_PRM.md").decode("utf-8-sig")
    manifest = metadata["manifesto"]
    if manifest.get("empresa") not in {"eco", "dimensional"}:
        raise LayoutError("Empresa concorrente inválida")
    if metadata["contrato"].get("versao") != manifest.get("versao"):
        raise LayoutError("Versões de contrato e manifesto divergentes")
    checked = set()
    for entry in manifest["arquivos"]:
        name = entry["nome"]
        if PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts or "\\" in name or name in checked:
            raise LayoutError("Caminho inválido/duplicado no manifesto")
        checked.add(name)
        digest, size = hashlib.sha256(), 0
        with archive.open(prefix + name) as stream:
            while block := stream.read(1024 * 1024):
                digest.update(block)
                size += len(block)
        if digest.hexdigest() != entry["sha256"] or size != entry["tamanho_bytes"]:
            raise LayoutError(f"Integridade divergente: {name}")
    required = {"produtos.jsonl", "observacoes.jsonl", "ofertas.jsonl", "pendencias.jsonl", "documentos.jsonl",
                "resumo.json", "contrato.json", "validacao.json", "INTEGRACAO_PRM.md"}
    if not required <= checked:
        raise LayoutError("Manifesto não cobre todos os arquivos obrigatórios")
    return prefix, metadata


class RevisedPackageAdapter:
    kind = "external"

    def detect(self, path):
        if path.suffix.lower() != ".zip":
            return None
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if PurePosixPath(name).name == "manifesto.json":
                    manifest = json.loads(archive.read(name))
                    if manifest.get("versao") == "concorrentes-2.0.0":
                        return manifest.get("empresa") if manifest.get("empresa") in {"eco", "dimensional"} else None
        return None

    def read(self, path):
        with zipfile.ZipFile(path) as archive:
            prefix, meta = inspect_package(archive)
            manifest, summary = meta["manifesto"], meta["resumo"]
            source = manifest["empresa"]
            variants, counts, issues = {}, {}, []
            required = meta["contrato"]["schema_produto"]["required"]
            for line, p in enumerate(_rows(archive, prefix + "produtos.jsonl"), 1):
                key = p.get("produto_id")
                if any(k not in p for k in required) or p.get("empresa") != source or key != f"{source}:{p.get('sku')}":
                    raise LayoutError(f"Contrato de produto inválido: linha {line}")
                if key in variants:
                    raise LayoutError(f"Identidade duplicada: {key}")
                flags = {"revised_package": True, "status_dados": p["status_dados"],
                         "conflitos_atributos": p.get("conflitos_atributos", []),
                         "fora_comercial": not p.get("elegivel_catalogo_comercial", True),
                         "teste": source == "eco" and p["sku"] == "4574",
                         "especificacoes_vazias": p.get("especificacoes_vazias_origem"),
                         "sem_especificacao": p.get("especificacoes_vazias_origem"),
                         "snapshot_sha256": p["snapshot_sha256"], "jsonl_line": line}
                variants[key] = Variant(local_key=key, logical_line=p.get("registro_origem"), title=p["nome"],
                    brand=p.get("fabricante") or "", manufacturer=p.get("fabricante") or "",
                    manufacturer_status="declarado" if p.get("fabricante") else "nao_confirmado",
                    model_candidates=p.get("modelos_busca") or [], ean=p.get("ean") or "",
                    ean_status=gtin_status(p.get("ean") or ""),
                    family="" if p["familia"] == "nao_classificado" else p["familia"],
                    subtype=p.get("subtipo") or "", role=p.get("papel_comercial") or "",
                    classification_rule=p.get("regra_classificacao") or "", category=p.get("categoria_original") or "",
                    url=p.get("url") or "", flags=flags, description=p.get("texto_sem_institucional") or "", raw=p)
            counts["produtos"] = len(variants)
            for table in ("observacoes", "ofertas", "pendencias", "documentos"):
                count = 0
                for row in _rows(archive, prefix + table + ".jsonl"):
                    count += 1
                    variant = variants.get(row.get("produto_id"))
                    if variant is None:
                        raise LayoutError(f"{table}: referência a produto inexistente")
                    if table == "observacoes":
                        value = row.get("valor_normalizado") or {}
                        variant.observations.append(Observation(raw_name=row.get("rotulo_original") or row["atributo"],
                            raw_value=str(row.get("valor_original") or ""), attribute=row["atributo"],
                            normalized=json.dumps(value, ensure_ascii=False), unit=value.get("unidade") or "",
                            state="observado" if row.get("ativo_canonico") else row.get("status") or "pendente",
                            rule=row.get("metodo") or "", evidence={**row, "arquivo": table + ".jsonl"}))
                    elif table == "ofertas":
                        offer = price_offer(row["condicao_pagamento"], row.get("preco"),
                                            blocks=row.get("bloqueios") or [], currency=row.get("moeda") or "")
                        offer.price_status = row.get("preco_status") or offer.price_status
                        offer.availability = variant.raw.get("disponibilidade_declarada") or ""
                        offer.sale_unit = row.get("unidade_venda") or ""
                        if row.get("tipo_preco") != "vigente_declarado":
                            offer.blocks.append("preco_referencia_nao_comparavel")
                        variant.offers.append(offer)
                    elif table == "pendencias":
                        issues.append({"key": variant.local_key, "code": row["codigo"], "field": row.get("campo") or "",
                            "severity": row.get("prioridade") or "media", "detail": json.dumps(row.get("detalhe"), ensure_ascii=False),
                            "action": "Conferir evidência e requisitos antes de concluir", "evidence": row})
                    else:
                        variant.raw.setdefault("documentos", []).append(row)
                counts[table] = count
                if count != summary["tabelas"].get(table, 0):
                    raise LayoutError(f"Contagem divergente em {table}: {count}")
            if counts["produtos"] != summary["metricas"]["produtos"] or counts["produtos"] != meta["validacao"]["registros_verificados"]:
                raise LayoutError("Reconciliação de produtos divergente")
        return ReadResult(source, self.kind, path.name, sha256_file(path), VERSION,
            list(variants.values()), [], counts["produtos"],
            diagnostics={"manifesto": manifest, "resumo": summary, "validacao": meta["validacao"],
                         "contagens_reconciliadas": counts, "representacao": "JSONL", "versao": manifest["versao"]}, issues=issues)
