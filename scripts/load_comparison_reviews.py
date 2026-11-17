"""Grava em lote revisões humanas do Comparador de catálogos (cmp_reviews) a partir de um JSON revisado.

Entrada: lista de objetos {"k": chave externa, "decisao": mesmo_item|alternativa_validada|sem_equivalente,
"own_key": chave própria (vazia em sem_equivalente), "justificativa": texto, "fonte": URL}. Itens "duvida" são ignorados.

As revisões ficam presas às evidências da execução PUBLICADA (hash de cada importação e versões das regras), exatamente
como as feitas pela tela: só valem na próxima análise com as mesmas entradas e regras. "sem_equivalente" vira uma
revisão do item inteiro (own_key "*", decisão "rejeitado"). Sem --gravar, apenas valida e mostra o que faria.

    python -m scripts.load_comparison_reviews --arquivo revisoes.json --autor email@empresa --origem "revisao-eco-20261112" [--gravar]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db import get_engine
from app.models import User
from app.models.catalog_comparison import CmpCoverage, CmpReview
from app.services.catalog_comparison import matching, store

DECISIONS = {"mesmo_item": "mesmo_item", "alternativa_validada": "alternativa_validada", "sem_equivalente": "rejeitado"}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--arquivo", required=True)
    parser.add_argument("--autor", required=True, help="e-mail do usuário gestor registrado como autor")
    parser.add_argument("--origem", required=True)
    parser.add_argument("--gravar", action="store_true")
    args = parser.parse_args(argv)
    rows = json.load(open(args.arquivo, encoding="utf-8"))
    with Session(get_engine()) as db:
        author = db.scalar(select(User).where(User.email == args.autor))
        if author is None:
            sys.exit(f"autor {args.autor} não encontrado")
        run = store.latest_run(db, author.organization_id)
        if run is None:
            sys.exit("nenhuma execução publicada")
        versions = (run.counts or {}).get("versoes")
        snapshots = {code: info["sha256"] for code, info in (run.imports or {}).items()}
        ext_keys = set(db.scalars(select(CmpCoverage.local_key).where(CmpCoverage.run_id == run.id, CmpCoverage.direction == "externo")))
        own_keys = set(db.scalars(select(CmpCoverage.local_key).where(CmpCoverage.run_id == run.id, CmpCoverage.direction == "proprio")))
        problems, records, skipped = [], [], Counter()
        seen = set()
        for row in rows:
            decision = row.get("decisao")
            if decision not in DECISIONS:
                skipped[decision or "vazia"] += 1
                continue
            ext, own = row["k"], (row.get("own_key") or "").strip()
            if decision == "sem_equivalente":
                own = matching.NO_EQUIVALENT
            elif own not in own_keys:
                problems.append(f"{ext}: own_key inexistente na execução publicada: {own!r}")
                continue
            if ext not in ext_keys:
                problems.append(f"{ext}: chave externa inexistente na execução publicada")
                continue
            if ext in seen:
                problems.append(f"{ext}: decisão repetida")
                continue
            seen.add(ext)
            text = " ".join(str(row.get("justificativa") or "").split())
            if len(text) < 10:
                problems.append(f"{ext}: justificativa vazia ou curta")
                continue
            source = (row.get("fonte") or "").strip()
            justification = f"{text}{' Fonte: ' + source if source else ''} [{args.origem}]"[:2000]
            records.append((ext, own, DECISIONS[decision], justification, source, decision))
        print(f"execução publicada: {run.id} · versões: {versions}")
        print(f"decisões válidas: {Counter(r[5] for r in records)} · ignoradas: {dict(skipped)} · problemas: {len(problems)}")
        for line in problems[:50]:
            print("  PROBLEMA", line)
        if problems:
            sys.exit("corrija os problemas antes de gravar")
        if not args.gravar:
            print("simulação: nada gravado (use --gravar)")
            return
        for ext, own, decision, justification, source, _ in records:
            db.execute(update(CmpReview).where(CmpReview.organization_id == author.organization_id, CmpReview.external_key == ext,
                                               CmpReview.own_key == own, CmpReview.superseded.is_(False))
                       .values(superseded=True))
            db.add(CmpReview(organization_id=author.organization_id, external_key=ext, own_key=own, decision=decision,
                             justification=justification, author_id=author.id, run_id=run.id, superseded=False,
                             pair_snapshot={"origem": args.origem, "fonte": source, "snapshots": snapshots, "versions": versions,
                                            "nivel": "item" if own == matching.NO_EQUIVALENT else "par"}))
        db.commit()
        print(f"gravadas {len(records)} revisões")


if __name__ == "__main__":
    main()
