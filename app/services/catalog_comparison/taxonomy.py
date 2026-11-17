"""Classificação das variantes externas no vocabulário de famílias dos pacotes próprios.

Ordem: regras externas de título (config/catalog_comparison/taxonomia_externa.json) → regras de título do pacote
(regras.json, prm-catalogos-1.0.0) → mapa de categorias Dimensional → pendente. Nunca força uma família para obter
um par; a regra aplicada fica registrada na variante.
"""
from __future__ import annotations

import json
import re
import zipfile
from functools import lru_cache
from pathlib import Path

from app.services.catalog_comparison.text import plain, plain_keep

ROOT = Path(__file__).resolve().parents[3]
EXTERNAL = ROOT / "config/catalog_comparison/taxonomia_externa.json"


MANUFACTURERS = ROOT / "config/catalog_comparison/categorias_fabricantes.json"


@lru_cache(maxsize=1)
def external_taxonomy():
    return json.loads(EXTERNAL.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def manufacturer_taxonomy():
    return json.loads(MANUFACTURERS.read_text(encoding="utf-8"))


def package_rules(package_path: Path):
    """Regras de título/categoria exportadas pelo pacote (dados, não código; o normalizar.py nunca é executado)."""
    with zipfile.ZipFile(package_path) as archive:
        member = next(n for n in archive.namelist() if n.endswith("regras.json"))
        return json.loads(archive.read(member))


class Classifier:
    def __init__(self, package_rules_doc: dict | None):
        tax = external_taxonomy()
        makers = manufacturer_taxonomy()
        self.version = tax["versao"] + "+" + ((package_rules_doc or {}).get("versao") or "sem-regras-do-pacote")
        self.manufacturer_version = makers["versao"]      # registrada em versoes["categorias_fabricantes"]
        self.manufacturers = {source: [(re.compile(p), d, f, s, r) for p, d, f, s, r in rules]
                              for source, rules in makers["fontes"].items()}
        self.external = [(re.compile(p), d, f, s, r) for p, d, f, s, r in tax["regras_titulo"]]
        rules = package_rules_doc or {}
        self.package_title = [(re.compile(p), d, f, s, r) for p, d, f, s, r in rules.get("regras_titulo", [])]
        self.package_category = [(plain_keep(p), d, f, s, r) for p, d, f, s, r in rules.get("regras_categoria", [])]
        self.categories = sorted(((plain_keep(k), v) for k, v in tax["categorias_dimensional"].items()), key=lambda kv: -len(kv[0]))
        self.units = tax.get("unidades_comerciais", {})

    def classify(self, title: str, category: str = "", source: str = ""):
        """(domínio, família, subtipo, papel, regra) ou família vazia quando nenhuma regra se aplica.

        Catálogo oficial de fabricante (``source`` em categorias_fabricantes.json): a árvore de categorias publicada
        pelo fabricante vem antes das regras de título em português, que não se aplicam a esses nomes comerciais."""
        if source in self.manufacturers:
            subject = f"{plain_keep(category)} | {plain_keep(title)}"
            for pattern, domain, family, subtype, role in self.manufacturers[source]:
                if pattern.search(subject):
                    return domain, family, subtype, role, f"fabricante:{source}:{pattern.pattern}"
        text = plain_keep(title)
        for pattern, domain, family, subtype, role in self.external:
            if pattern.search(text):
                return domain, family, subtype, role, f"externa:titulo:{pattern.pattern}"
        for pattern, domain, family, subtype, role in self.package_title:
            if pattern.search(text):
                return domain, family, subtype, role, f"pacote:titulo:{pattern.pattern}"
        path = plain_keep(category)
        for needle, domain, family, subtype, role in self.package_category:
            if needle and needle in path:
                return domain, family, subtype, role, f"pacote:categoria:{needle}"
        for prefix, (domain, family, subtype, role) in self.categories:
            if path.startswith(prefix):
                return domain, family, subtype, role, f"externa:categoria:{prefix}"
        return "", "", "", "", "pendente:nenhuma_regra"


SUBTYPE_HINTS = (
    ("computador_industrial", r"\b(painel|panel) pc\b", "panel_pc"), ("computador_industrial", r"\btablet\b", "tablet"),
    ("computador_industrial", r"\brack\b", "rack"), ("computador_industrial", r"\b(box|edge|mini) ?pc\b|\bfanless\b", "box_pc"),
    ("transformador_corrente", r"\bbipartid|split|nucleo (aberto|dividido)", "bipartido"),
    ("transformador_corrente", r"\bjanela\b|nucleo fechado|toroidal", "janela"),
    ("transformador_corrente", r"\brogowski\b|flexivel", "rogowski"),
)


def refine_subtype(family: str, subtype: str, title: str) -> str:
    text = plain(title)
    for fam, pattern, value in SUBTYPE_HINTS:
        if fam == family and re.search(pattern, text):
            return value
    return subtype
