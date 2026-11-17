"""Comparador de catálogos — importação e análise integral, sem API de IA.

Uso (dentro do contêiner da API ou com o venv do projeto):

    python -m scripts.catalog_comparison analisar --entrada /dados/entrada --saida /dados/saida [--gravar-banco]

* Detecta as quatro fontes pela estrutura (Base_Portwell/Base_Choice .zip, Eco .xlsx, Dimensional .csv).
* Lê TODOS os registros e TODAS as famílias, nos dois sentidos; nenhuma amostra, nenhuma categoria excluída por nome.
* ``--gravar-banco``: importa em staging (idempotente por hash do arquivo + versão das regras), reconcilia e grava a
  execução (pares e cobertura) nas tabelas cmp_*. Revisões humanas já registradas prevalecem sobre as regras.
* Relatório Markdown + CSV/JSON em ``--saida/<carimbo>``. Preços ocultos saem como "oculto" (``--incluir-precos-ocultos``
  só para uso interno de gestores).
* Fonte ausente: a análise segue com as fontes presentes e o relatório lista exatamente o que faltou.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

from app.services.catalog_comparison import pipeline, report, validation


def _organization_id(db, name):
    from sqlalchemy import select
    from app.config import get_settings
    from app.models import Organization
    target = name or get_settings().organization_name
    org = db.scalar(select(Organization).where(Organization.name == target))
    if org is None:
        names = db.scalars(select(Organization.name)).all()
        if len(names) == 1 and not name:
            org = db.scalar(select(Organization).where(Organization.name == names[0]))
        else:
            raise SystemExit(f"Organização '{target}' não encontrada. Disponíveis: {names}")
    return org.id


def analisar(args):
    started = time.perf_counter()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.saida) / f"comparador-{stamp}"
    reproduction = " ".join(["python -m scripts.catalog_comparison analisar", f"--entrada {args.entrada}", f"--saida {args.saida}"]
                            + (["--gravar-banco"] if args.gravar_banco else []))
    db = engine = organization_id = None
    reviews = {}
    if args.gravar_banco:
        from sqlalchemy.orm import Session
        from app.db import get_engine
        from app.services.catalog_comparison import store
        engine = get_engine()
        print(f"[banco] {engine.url.render_as_string(hide_password=True)}")
        db = Session(engine)
        organization_id = _organization_id(db, args.organizacao)
        reviews = store.load_reviews(db, organization_id)
        print(f"[banco] revisões humanas vigentes: {len(reviews)}")
    analysis = pipeline.analyze(args.entrada, reviews=reviews, log=lambda m: print(m, flush=True))
    if not analysis.results:
        print("Nenhuma fonte reconhecida em", args.entrada, "— arquivos não reconhecidos:", analysis.unknown_files)
        return 2
    if analysis.missing_sources:
        print("[aviso] fontes ausentes:", ", ".join(analysis.missing_sources))
    checks = validation.check(analysis) if not analysis.missing_sources else []
    if args.publicar and (analysis.missing_sources or not checks or any(not c["confere"] for c in checks)):
        raise RuntimeError("Publicação bloqueada: fontes incompletas ou verificações divergentes")
    run_id = None
    if db is not None:
        from app.services.catalog_comparison import store
        try:
            imports, key_ids = {}, {}
            for code, result in sorted(analysis.results.items()):
                record, created, ids = store.import_result(db, organization_id, result, analysis.versions["classificacao"])
                imports[code] = (record, created)
                key_ids.update(ids)
            missing_ids = [k for k in analysis.items if k not in key_ids]
            if missing_ids:
                raise RuntimeError(f"{len(missing_ids)} variantes sem id no banco (ex.: {missing_ids[:3]})")
            run = store.save_run(db, organization_id, analysis, imports, key_ids, report_path=str(out_dir),
                                 duration=time.perf_counter() - started)
            if args.publicar:
                run.status = "running"  # old operational readers must not see this until reports validate
            db.commit()
            run_id = run.id
            print(f"[banco] execução {run.id} gravada: pares={len(analysis.pairs)} cobertura={len(analysis.coverage)}")
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    analysis.timings["total_com_gravacao"] = round(time.perf_counter() - started, 2)
    files = report.write(analysis, checks, out_dir, include_hidden_prices=args.incluir_precos_ocultos, run_id=run_id,
                         reproduction=reproduction)
    if run_id is not None:
        from sqlalchemy.orm import Session
        from app.models.catalog_comparison import CmpRun
        with Session(engine) as session:
            run = session.get(CmpRun, run_id)
            run.report_path = str(files["relatorio"])
            run.counts = {**run.counts, "tempos": analysis.timings, "verificacoes": checks}
            if args.publicar:
                from app.services.catalog_comparison.publication import publish
                run.status = "completed"
                publish(session, organization_id, run)
            session.commit()
    print(f"[relatório] {files['relatorio']}")
    for c in checks:
        print(f"[seção 7] {'OK ' if c['confere'] else 'DIVERGE'} {c['caso']}: medido={str(c['medido'])[:200]}")
    print(f"[tempo] {analysis.timings['total_com_gravacao']} s")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m scripts.catalog_comparison", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("analisar", help="importa e analisa as quatro fontes por completo")
    run.add_argument("--entrada", required=True, help="pasta com os quatro arquivos de entrada")
    run.add_argument("--saida", required=True, help="pasta onde o relatório será criado (fora do Git)")
    run.add_argument("--gravar-banco", action="store_true", help="importa e grava a execução nas tabelas cmp_*")
    run.add_argument("--publicar", action="store_true", help="publica atomicamente após todas as verificações; exige --gravar-banco")
    run.add_argument("--organizacao", default="", help="nome da organização (padrão: PRM_ORGANIZATION_NAME)")
    run.add_argument("--incluir-precos-ocultos", action="store_true", help="exporta preços ocultos (uso interno de gestores)")
    run.add_argument("--sem-ia", action="store_true", help="explícito: a análise nunca usa IA (padrão)")
    args = parser.parse_args(argv)
    if args.publicar and not args.gravar_banco:
        parser.error("--publicar exige --gravar-banco")
    if args.command == "analisar":
        return analisar(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
