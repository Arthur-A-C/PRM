"""Varredura de diagnóstico do catálogo completo de um fabricante, pelo MESMO caminho do worker do Radar.

Não grava no banco: roda ``ConfiguredSiteProvider.discover`` (robots.txt, intervalo, SSRF, retry, adaptador do
fabricante) e escreve o resultado em JSON/CSV para conferência de cobertura antes da coleta pelo PRM.
Nunca baixa imagens, PDFs ou arquivos.

Uso:
    python -m scripts.radar_catalog_scan --fabricante sincevision --saida <pasta>
    python -m scripts.radar_catalog_scan --fabricante beasensors-asia --saida <pasta> --intervalo 2
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from app.config import Settings
from app.services.radar_catalogs import ADAPTERS
from app.services.radar_discovery import ConfiguredSiteProvider


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--fabricante", required=True, choices=sorted(ADAPTERS))
    parser.add_argument("--saida", required=True)
    parser.add_argument("--intervalo", type=float, default=2.0, help="segundos entre requisições (mínimo 1)")
    parser.add_argument("--limite", type=int, default=0, help="máximo de produtos (padrão: PRM_RADAR_CATALOG_MAX_PRODUCTS)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    settings = Settings(_env_file=None)
    adapter = ADAPTERS[args.fabricante]
    source = SimpleNamespace(name=adapter.name, base_url=adapter.base_url, rate_limit_seconds=max(1, round(args.intervalo)),
                             config={"catalog_adapter": adapter.code})
    limit = args.limite or settings.radar_catalog_max_products
    started = time.monotonic()
    result = ConfiguredSiteProvider(settings).discover(source, {"full_catalog": True}, limit)
    elapsed = round(time.monotonic() - started, 1)
    out = Path(args.saida) / f"{adapter.code}-{datetime.now():%Y%m%d-%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    summary = {"fabricante": adapter.name, "site": adapter.base_url, "duracao_segundos": elapsed, "paginas": result.pages,
               "produtos": len(result.products), "descartados": result.discarded, "erros": result.errors,
               "limitacoes": result.limitations, "catalogo": result.catalog}
    (out / "resumo.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (out / "produtos.json").write_text(json.dumps(result.products, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    with open(out / "produtos.csv", "w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter=";")
        writer.writerow(["codigo_modelo", "modelo", "nome", "fabricante", "categoria", "subcategoria", "familia_serie", "tipo",
                         "especificacoes", "url"])
        for p in result.products:
            c = p.get("catalog") or {}
            writer.writerow([p["part_number"], p["model"], p["title"], p["manufacturer"], c.get("category"), c.get("subcategory"),
                             c.get("family"), c.get("record_type"), len(p["specifications"]), p["source_url"]])
    print(json.dumps({k: v for k, v in summary.items() if k != "erros"} | {"erros": len(result.errors)}, ensure_ascii=False,
                     indent=2, default=str))
    print("Saída:", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
