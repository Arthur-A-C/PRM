"""Read-only audit of normalized catalogue records; bounded-memory local report.

The SQLite artifact is an audit, never the source catalogue. Build explicitly,
then open read-only; no external URL requests or product updates are performed.
"""
import csv
import io
import json
import re
import sqlite3
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

WEIGHTS = {'name': 10, 'manufacturer': 15, 'code': 15, 'category': 10,
           'description': 15, 'specifications': 15, 'images': 10, 'source_url': 10}
LABELS = {'name': 'Sem nome', 'manufacturer': 'Sem fabricante', 'code': 'Sem modelo ou código',
          'category': 'Sem categoria', 'description': 'Sem descrição',
          'specifications': 'Sem especificações', 'images': 'Sem imagens registradas',
          'source_url': 'Sem fonte', 'sku': 'Sem SKU', 'datasheets': 'Sem datasheet registrado',
          'duplicate': 'Possível duplicado', 'similar_name': 'Nome semelhante: revisar',
          'invalid_link': 'Link inválido já identificado', 'manufacturer_code': 'Sem código do fabricante'}


def text(value):
    return '' if value is None else str(value).strip()


def norm(value):
    return re.sub(r'\s+', ' ', re.sub(r'[^\w]+', ' ', text(value))).strip().casefold()


def url(value):
    try:
        p = urlsplit(text(value))
        if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
            return ''
        return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip('/'), p.query, ''))
    except ValueError:
        return ''


def audit(record, weights=None):
    weights = WEIGHTS if weights is None else weights
    if set(weights) != set(WEIGHTS) or any(type(w) is not int or w <= 0 for w in weights.values()):
        raise ValueError('Pesos devem ser inteiros positivos para todos os critérios')
    present = {k: bool(record.get(k)) for k in weights}
    for k in ('name', 'manufacturer', 'category', 'description'):
        present[k] = bool(text(record.get(k)))
    present['code'] = bool(text(record.get('manufacturer_code')) or text(record.get('model')))
    present['source_url'] = bool(url(record.get('source_url')))
    missing = [k for k, ok in present.items() if not ok]
    for k in ('sku', 'manufacturer_code', 'datasheets'):
        if not record.get(k): missing.append(k)
    if record.get('invalid_link_recorded') is True:
        missing.append('invalid_link')
    return round(100 * sum(weights[k] for k, ok in present.items() if ok) / sum(weights.values()), 2), missing


def build(path, records, weights=None):
    """Consume an iterator once, bounded batches, indexed duplicate groups in SQL."""
    path = Path(path)
    if path.exists(): raise ValueError('Relatório existente: utilize outro caminho')
    path.parent.mkdir(parents=True, exist_ok=True)
    weights = dict(WEIGHTS if weights is None else weights)
    audit({}, weights)
    db = sqlite3.connect(path)
    count = 0
    try:
        db.executescript('''
        CREATE TABLE products(org TEXT NOT NULL,id TEXT NOT NULL,catalog TEXT,name TEXT,manufacturer TEXT,
          code TEXT,sku TEXT,category TEXT,score REAL,source_url TEXT,problems TEXT,record TEXT,
          maker_key TEXT,part_key TEXT,url_key TEXT,name_key TEXT,catalog_key TEXT,PRIMARY KEY(org,id));
        CREATE INDEX quality_filters ON products(org,catalog,score,id);
        CREATE INDEX quality_parts ON products(org,catalog_key,maker_key,part_key);
        CREATE INDEX quality_urls ON products(org,catalog_key,url_key);
        CREATE INDEX quality_names ON products(org,catalog_key,maker_key,name_key);
        CREATE INDEX quality_skus ON products(org,catalog_key,sku);
        CREATE TABLE metadata(value TEXT NOT NULL);
        ''')
        batch = []
        for r in records:
            if not text(r.get('org')) or not text(r.get('id')) or not text(r.get('catalog')):
                raise ValueError('Organização, produto e catálogo obrigatórios')
            if r.get('sku') is not None and not isinstance(r['sku'], str):
                raise ValueError('SKU deve ser textual para preservar zeros')
            score, missing = audit(r, weights)
            batch.append((r['org'],r['id'],r['catalog'],text(r.get('name')),text(r.get('manufacturer')),
                text(r.get('manufacturer_code') or r.get('model')),text(r.get('sku')),text(r.get('category')),
                score,url(r.get('source_url')),json.dumps(missing),json.dumps(r,ensure_ascii=False),
                norm(r.get('manufacturer')),norm(r.get('manufacturer_code')),url(r.get('source_url')),norm(r.get('name')),text(r.get('catalog_id') or r['catalog'])))
            count += 1
            if len(batch) == 500:
                db.executemany('INSERT INTO products VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',batch);batch.clear()
        db.executemany('INSERT INTO products VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',batch)
        # Never merge records: duplicate evidence is scoped to one organization/catalogue.
        db.executescript('''
        CREATE TABLE duplicates AS
        SELECT org,id,'manufacturer_part' reason FROM products p WHERE maker_key<>'' AND part_key<>'' AND EXISTS
          (SELECT 1 FROM products q WHERE q.org=p.org AND q.catalog_key=p.catalog_key AND q.maker_key=p.maker_key AND q.part_key=p.part_key AND q.id<>p.id)
        UNION ALL
        SELECT org,id,'canonical_url' FROM products p WHERE url_key<>'' AND EXISTS
          (SELECT 1 FROM products q WHERE q.org=p.org AND q.catalog_key=p.catalog_key AND q.url_key=p.url_key AND q.id<>p.id)
        UNION ALL
        SELECT org,id,'sku' FROM products p WHERE sku<>'' AND EXISTS
          (SELECT 1 FROM products q WHERE q.org=p.org AND q.catalog_key=p.catalog_key AND q.sku=p.sku AND q.id<>p.id);
        CREATE INDEX duplicate_lookup ON duplicates(org,id);
        CREATE TABLE similar_names AS
        SELECT org,id FROM products p WHERE maker_key<>'' AND name_key<>'' AND EXISTS
          (SELECT 1 FROM products q WHERE q.org=p.org AND q.catalog_key=p.catalog_key AND q.maker_key=p.maker_key AND q.name_key=p.name_key AND q.id<>p.id);
        CREATE INDEX similar_lookup ON similar_names(org,id);
        ''')
        db.execute('INSERT INTO metadata VALUES (?)',(json.dumps({'weights':weights,'products':count,
            'created_at':datetime.now(timezone.utc).isoformat(),'method':'catalog-quality-1',
            'completeness_is_not_equivalence':True}),))
        db.commit()
    except Exception:
        db.close()
        path.unlink(missing_ok=True)  # Only the new artifact created by this invocation.
        raise
    finally:
        db.close()
    return count


@contextmanager
def connect(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        yield db
    finally:
        db.close()


def criteria(org, filters):
    where, args = ['p.org=?'], [str(org)]
    for key in ('catalog','manufacturer','category'):
        if filters.get(key): where.append(f'p.{key}=?');args.append(filters[key])
    for key, op in [('minimum','>='),('maximum','<=')]:
        if filters.get(key) is not None: where.append('p.score'+op+'?');args.append(filters[key])
    if filters.get('q'):
        needle = '%' + filters['q'].replace('\\','\\\\').replace('%','\\%').replace('_','\\_') + '%'
        where.append("(p.name LIKE ? ESCAPE '\\' OR p.sku LIKE ? ESCAPE '\\' OR p.code LIKE ? ESCAPE '\\')")
        args.extend([needle]*3)
    problem = filters.get('problem')
    if problem == 'duplicate':
        where.append('EXISTS(SELECT 1 FROM duplicates d WHERE d.org=p.org AND d.id=p.id)')
    elif problem == 'similar_name':
        where.append('EXISTS(SELECT 1 FROM similar_names d WHERE d.org=p.org AND d.id=p.id)')
    elif problem:
        if problem not in LABELS: raise ValueError('Tipo de problema inválido')
        where.append('EXISTS(SELECT 1 FROM json_each(p.problems) WHERE value=?)');args.append(problem)
    return ' AND '.join(where),args


def listing(path, org, filters=None, page=1, size=50):
    if page < 1 or size < 1 or size > 100: raise ValueError('Paginação inválida')
    where,args = criteria(org,filters or {})
    with connect(path) as db:
        total = db.execute('SELECT count(*) FROM products p WHERE '+where,args).fetchone()[0]
        rows = db.execute('SELECT p.*, EXISTS(SELECT 1 FROM duplicates d WHERE d.org=p.org AND d.id=p.id) duplicated, EXISTS(SELECT 1 FROM similar_names n WHERE n.org=p.org AND n.id=p.id) similar FROM products p WHERE '+where+' ORDER BY p.score,p.id LIMIT ? OFFSET ?',args+[size,(page-1)*size]).fetchall()
        items=[]
        for row in rows:
            item={k:row[k] for k in ('id','catalog','name','manufacturer','code','sku','category','score','source_url')}
            item['problems']=json.loads(row['problems'])+(['duplicate'] if row['duplicated'] else [])+(['similar_name'] if row['similar'] else [])
            items.append(item)
        return dict(total=total,page=page,size=size,items=items)


def summary(path, org):
    with connect(path) as db:
        row=db.execute('SELECT count(*),coalesce(sum(score=100),0) FROM products WHERE org=?',(str(org),)).fetchone()
        counts=dict(db.execute('SELECT value,count(*) FROM products,json_each(products.problems) WHERE org=? GROUP BY value',(str(org),)).fetchall())
        counts['duplicate']=db.execute('SELECT count(DISTINCT id) FROM duplicates WHERE org=?',(str(org),)).fetchone()[0]
        counts['similar_name']=db.execute('SELECT count(*) FROM similar_names WHERE org=?',(str(org),)).fetchone()[0]
        return dict(total=row[0],complete=row[1],incomplete=row[0]-row[1],problems=counts,
                    methodology=json.loads(db.execute('SELECT value FROM metadata').fetchone()[0]) | {'products':row[0]})


def safe_cell(value):
    value=text(value)
    return "'"+value if value.lstrip().startswith(('=','+','-','@')) or (value.isdigit() and value.startswith('0')) else value


def export_csv(path,org,filters=None):
    yield '\ufeff'
    buf=io.StringIO();writer=csv.writer(buf,delimiter=';')
    writer.writerow(['ID','SKU (texto)','Fonte','Problema','Critério','Pontuação','Campo para revisão'])
    yield buf.getvalue();buf.seek(0);buf.truncate(0)
    where,args=criteria(org,filters or {})
    with connect(path) as db:
        cursor=db.execute('SELECT p.*, EXISTS(SELECT 1 FROM duplicates d WHERE d.org=p.org AND d.id=p.id) duplicated, EXISTS(SELECT 1 FROM similar_names n WHERE n.org=p.org AND n.id=p.id) similar FROM products p WHERE '+where+' ORDER BY p.score,p.id',args)
        while rows:=cursor.fetchmany(200):
            for row in rows:
                problems=json.loads(row['problems'])+(['duplicate'] if row['duplicated'] else [])+(['similar_name'] if row['similar'] else [])
                for problem in problems:
                    writer.writerow([safe_cell(v) for v in (row['id'],row['sku'],row['catalog'],LABELS[problem],
                        'catalog-quality-1: presença registrada; não homologa equivalência',row['score'],problem)])
            yield buf.getvalue();buf.seek(0);buf.truncate(0)
