"""Gerador explícito da auditoria de Qualidade dos Catálogos. Lê o catálogo em lotes; nunca altera o banco de origem.

Versão em lotes (11/11/2026), substitui a consulta única que juntava TODAS as ofertas com uma subconsulta de janela sobre
TODAS as linhas de importação (com a linha bruta de cada uma). Em produção (84 mil ofertas, 100 mil linhas, 144 MB de
JSON bruto, work_mem 4 MB) aquela junção mantinha o PostgreSQL a ~100% de CPU por mais de uma hora.

Agora, para cada lote de ~500 ofertas (paginação por id, índice da chave primária):
1. ofertas + empresa + fabricante + categoria + enriquecimento (junções 1:1, limitadas ao lote);
2. a última linha de importação publicada de CADA oferta do lote: mesma regra de antes — janela
   `row_number() OVER (PARTITION BY offer_id ORDER BY catalog_imports.published_at DESC, import_rows.id)` —, mas só sobre
   as linhas dos ids do lote (índice `ix_import_rows_offer_id`) e SEM carregar a linha bruta;
3. a linha bruta apenas das linhas escolhidas (uma por oferta, pela chave primária);
4. existência de atributos revisados (`offer_attributes`) só para os ids do lote.
O registro produzido por oferta é exatamente o mesmo da versão anterior (mesmas regras de pontuação e duplicidade, que
ficam em app/services/catalog_quality.py e não mudaram).

Publicação segura: o relatório é gerado num arquivo temporário no mesmo diretório, verificado (integridade SQLite,
tabelas, metadados e contagem) e só então publicado no caminho definitivo com substituição atômica (os.replace).
Falha ou interrupção (inclusive SIGTERM/`docker stop`) remove o temporário, preserva o relatório anterior válido e
registra o motivo em `geracao.log` (JSON por linha) no mesmo diretório.
"""
import argparse
import json
import os
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import and_, func, or_, select

from app.models import Brand, Category, Company, ImportRow, Offer, OfferAttribute, OfferEnrichment
from app.services.catalog_quality import build

BATCH = 500
IMAGE_KEYS = ('images', 'Imagens', 'Imagem', 'image_url', 'URL da imagem')
DATASHEET_KEYS = ('datasheet', 'Datasheet', 'datasheet_url')


def _offers(db, org, after, size):
    """Um lote de ofertas ativas da organização, em ordem de id (paginação por chave, sem OFFSET)."""
    stmt = (select(Offer, OfferEnrichment.attributes, OfferEnrichment.model_reference, Company.name, Brand.canonical_name, Category.name)
            .join(Company, and_(Company.id == Offer.company_id, Company.organization_id == org))
            .outerjoin(OfferEnrichment, OfferEnrichment.offer_id == Offer.id)
            .outerjoin(Brand, and_(Brand.id == Offer.brand_id, Brand.organization_id == org))
            .outerjoin(Category, and_(Category.id == Offer.category_id, Category.organization_id == org))
            .where(Offer.organization_id == org, Offer.active.is_(True)))
    if after is not None:
        stmt = stmt.where(Offer.id > after)
    return db.execute(stmt.order_by(Offer.id).limit(size)).all()


def _latest_raw(db, org, ids):
    """{offer_id: raw_row} da última linha de importação publicada de cada oferta (mesma regra da versão anterior)."""
    from app.models import CatalogImport
    ranked = (select(ImportRow.id.label('row_id'), ImportRow.offer_id.label('offer_id'),
                     func.row_number().over(partition_by=ImportRow.offer_id,
                                            order_by=(CatalogImport.published_at.desc(), ImportRow.id)).label('rn'))
              .join(CatalogImport, CatalogImport.id == ImportRow.catalog_import_id)
              .where(ImportRow.offer_id.in_(ids), CatalogImport.organization_id == org, CatalogImport.status == 'published',
                     ImportRow.published.is_(True))
              .subquery())
    chosen = dict(db.execute(select(ranked.c.row_id, ranked.c.offer_id).where(ranked.c.rn == 1)).all())
    if not chosen:
        return {}
    return {chosen[row_id]: raw for row_id, raw in db.execute(select(ImportRow.id, ImportRow.raw_row).where(ImportRow.id.in_(list(chosen))))}


def _with_attributes(db, ids):
    return set(db.scalars(select(OfferAttribute.offer_id).where(
        OfferAttribute.offer_id.in_(ids), OfferAttribute.review_status != 'rejeitado',
        or_(OfferAttribute.value_text.is_not(None), OfferAttribute.value_numeric.is_not(None), OfferAttribute.value_boolean.is_not(None)))
        .distinct()))


def record(org, o, attrs, model, catalog, maker, category, raw, has_attributes):
    """Registro normalizado de uma oferta (idêntico ao da versão anterior)."""
    raw = raw or {}
    # Explicit known import columns only; absence means no evidence in this source.
    image = next((raw[k] for k in IMAGE_KEYS if raw.get(k)), None)
    datasheet = next((raw[k] for k in DATASHEET_KEYS if raw.get(k)), None)
    # Mesmo padrão lido pelo snapshot de Catálogos (catalog_publication.build_snapshot): pares "Nome/Valores do
    # atributo N" (ex.: produtos de fabricante publicados pelo Radar) e colunas ATR_*. Só presença; sem homologação.
    if not attrs and not has_attributes:
        pairs = {str(v): raw.get('Valores do atributo ' + k[len('Nome do atributo '):]) for k, v in raw.items()
                 if k.startswith('Nome do atributo ') and v and raw.get('Valores do atributo ' + k[len('Nome do atributo '):])}
        pairs.update({k: v for k, v in raw.items() if k.startswith('ATR_') and v not in (None, '')})
        if pairs: attrs = {'import_attributes': len(pairs)}
    return dict(org=str(org), id=str(o.id), catalog=catalog, catalog_id=str(o.company_id), name=o.name_raw, manufacturer=maker or o.brand_raw,
                manufacturer_code=o.manufacturer_code, model=model or o.reference, sku=o.external_code, category=category or o.category_raw,
                description=o.description_display or o.description_raw,
                specifications=attrs or ({'attributes_registered': True} if has_attributes else {}), images=image, datasheets=datasheet,
                source_url=o.source_url, invalid_link_recorded=raw.get('link_status') in ('invalid', '404', '410'),
                provenance='offers/latest_published_import')


def records(db, org, batch=BATCH, progress=None):
    """Gera os registros lote a lote. Memória limitada a um lote; cada consulta toca só os ids do lote."""
    after = None
    while True:
        started = time.perf_counter()
        rows = _offers(db, org, after, batch)
        if not rows:
            return
        ids = [r[0].id for r in rows]
        raws = _latest_raw(db, org, ids)
        attributed = _with_attributes(db, ids)
        for o, attrs, model, catalog, maker, category in rows:
            yield record(org, o, attrs, model, catalog, maker, category, raws.get(o.id), o.id in attributed)
        after = ids[-1]
        db.expunge_all()   # não acumular objetos do ORM entre lotes (memória limitada a um lote)
        if progress:
            progress(len(rows), time.perf_counter() - started)


# --------------------------------------------------------------------------------------------- publicação segura

class Interrupted(Exception):
    pass


def _on_signal(signum, _frame):
    raise Interrupted(f'interrompido pelo sinal {signal.Signals(signum).name}')


def log_event(output, **event):
    entry = {'at': datetime.now(timezone.utc).isoformat(), 'report': Path(output).name, **event}
    try:
        with open(Path(output).with_name('geracao.log'), 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except OSError:
        pass


def verify(path, expected):
    """O relatório só é publicado se estiver íntegro e completo."""
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    try:
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('integridade SQLite falhou')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'products', 'duplicates', 'similar_names', 'metadata'} <= tables:
            raise ValueError(f'tabelas ausentes: {sorted({"products", "duplicates", "similar_names", "metadata"} - tables)}')
        count = db.execute('SELECT count(*) FROM products').fetchone()[0]
        meta = json.loads(db.execute('SELECT value FROM metadata').fetchone()[0])
        if count != expected or meta.get('products') != expected:
            raise ValueError(f'contagem divergente: gerados {expected}, gravados {count}, metadados {meta.get("products")}')
    finally:
        db.close()


def generate(output, source, weights=None, replace=False, details=None):
    """Gera em temporário, verifica e publica atomicamente. Devolve a quantidade de produtos."""
    output = Path(output)
    if output.exists() and not replace:
        raise ValueError('Relatório existente: use --replace para substituí-lo atomicamente ou informe outro caminho')
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_name(f'.{output.name}.parcial-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{os.getpid()}')
    # Sinais só podem ser tratados na thread principal (linha de comando); em outra thread a limpeza do finally basta.
    main_thread = threading.current_thread() is threading.main_thread()
    previous = {signum: signal.signal(signum, _on_signal) for signum in (signal.SIGTERM, signal.SIGINT)} if main_thread else {}
    started = time.perf_counter()
    log_event(output, status='iniciado', temporary=temp.name, **(details or {}))
    try:
        count = build(temp, source, weights)
        verify(temp, count)
        os.replace(temp, output)          # leitores veem o relatório anterior ou o novo, nunca um parcial
        log_event(output, status='publicado', products=count, seconds=round(time.perf_counter() - started, 1))
        return count
    except BaseException as exc:
        reason = str(exc) or type(exc).__name__
        log_event(output, status='falhou', reason=reason[:500], seconds=round(time.perf_counter() - started, 1),
                  previous_report_kept=output.exists())
        raise
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        for leftover in (temp, temp.with_name(temp.name + '-journal')):
            leftover.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--jsonl', type=Path, help='Normalized fictitious fixtures or reviewed offline input')
    parser.add_argument('--organization', help='Required for database audit')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--weights', type=Path, help='JSON com os oito pesos de completude')
    parser.add_argument('--replace', action='store_true', help='substitui atomicamente um relatório existente após verificar o novo')
    parser.add_argument('--batch', type=int, default=BATCH, help='ofertas por lote (padrão 500)')
    parser.add_argument('--progress', action='store_true', help='imprime o tempo de cada lote')
    args = parser.parse_args()
    if not 50 <= args.batch <= 5000: parser.error('--batch deve ficar entre 50 e 5000')
    weights = json.loads(args.weights.read_text(encoding='utf-8')) if args.weights else None
    if args.jsonl:
        with args.jsonl.open(encoding='utf-8') as f:
            print(generate(args.output, (json.loads(line) for line in f if line.strip()), weights, args.replace, {'source': 'jsonl'}))
        return
    if not args.organization: parser.error('--organization obrigatório')
    import uuid
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from app.db import get_engine
    done = {'offers': 0, 'batches': 0}

    def progress(n, seconds):
        done['offers'] += n; done['batches'] += 1
        if args.progress:
            print(f'lote={done["batches"]} ofertas={done["offers"]} tempo_lote={seconds:.3f}s', file=sys.stderr, flush=True)

    with Session(get_engine()) as db:
        if db.bind.dialect.name == 'postgresql':
            db.execute(text('SET TRANSACTION READ ONLY'))
        org = uuid.UUID(args.organization)
        print(generate(args.output, records(db, org, args.batch, progress), weights, args.replace,
                       {'source': 'database', 'organization': str(org), 'batch': args.batch}))


if __name__ == '__main__': main()
