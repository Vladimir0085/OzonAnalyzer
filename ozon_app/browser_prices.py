"""Public Moscow card prices. Independent of Seller API prices and financial reports."""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

SCHEMA = """
CREATE TABLE IF NOT EXISTS browser_price_cards (
    article TEXT NOT NULL, product_id TEXT NOT NULL, url TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('own','competitor')), name TEXT NOT NULL,
    pack_qty INTEGER NOT NULL CHECK(pack_qty BETWEEN 1 AND 10000),
    PRIMARY KEY(article,product_id)
);
CREATE TABLE IF NOT EXISTS browser_price_jobs (
    id TEXT PRIMARY KEY, created REAL NOT NULL, updated REAL NOT NULL,
    state TEXT NOT NULL, reason TEXT NOT NULL, client TEXT, items TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '', run_id TEXT
);
CREATE TABLE IF NOT EXISTS browser_price_runs (
    run_id TEXT PRIMARY KEY, started TEXT NOT NULL, finished TEXT NOT NULL,
    received REAL NOT NULL, expected INTEGER NOT NULL, accepted INTEGER NOT NULL,
    message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS browser_price_observations (
    run_id TEXT NOT NULL REFERENCES browser_price_runs(run_id), product_id TEXT NOT NULL,
    checked_at TEXT NOT NULL, card_kopecks INTEGER NOT NULL, regular_kopecks INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(run_id,product_id)
);
CREATE INDEX IF NOT EXISTS ix_browser_price_product ON browser_price_observations(product_id,checked_at DESC);
"""
ENABLED = 'browser_prices_with_demand'
LAST_SEEN = 'browser_prices_last_connection'
TERMINAL = ('done', 'partial', 'failed')


def card_url(value):
    try:
        u = urlsplit(str(value).strip())
        match = re.search(r'(?:-|/)(\d{5,})/?$', u.path, re.ASCII)
        if (u.scheme != 'https' or u.netloc not in ('ozon.ru', 'www.ozon.ru') or
                not u.path.startswith('/product/') or not match):
            raise ValueError
        return match[1], 'https://www.ozon.ru' + u.path.rstrip('/') + '/'
    except (ValueError, TypeError):
        raise ValueError('Нужна полная ссылка на карточку Ozon с номером товара.') from None


def save_card(db, article, url, role, name, pack_qty):
    article, name = str(article).strip(), str(name).strip()
    product_id, url = card_url(url)
    if not article or not name or len(article) > 200 or len(name) > 200 or role not in ('own', 'competitor'):
        raise ValueError('Укажите свой артикул, название и тип карточки.')
    if type(pack_qty) is not int or not 1 <= pack_qty <= 10000:
        raise ValueError('Количество в упаковке: от 1 до 10000.')
    with db.transaction() as con:
        if not con.execute('SELECT 1 FROM products WHERE article=? AND active=1', (article,)).fetchone():
            raise ValueError('Выберите активный артикул из справочника товаров.')
        count = con.execute('SELECT COUNT(DISTINCT product_id) FROM browser_price_cards WHERE product_id<>?', (product_id,)).fetchone()[0]
        if count >= 250:
            raise ValueError('Не более 250 различных карточек для одной проверки.')
        con.execute('INSERT INTO browser_price_cards VALUES(?,?,?,?,?,?) ON CONFLICT(article,product_id) DO UPDATE SET url=excluded.url, role=excluded.role,name=excluded.name,pack_qty=excluded.pack_qty',
                    (article, product_id, url, role, name, pack_qty))


def delete_card(db, article, product_id):
    with db.transaction() as con:
        con.execute('DELETE FROM browser_price_cards WHERE article=? AND product_id=?', (article, product_id))


def cards(db):
    with db.read() as con:
        return con.execute('''SELECT c.*, p.active, o.card_kopecks,o.regular_kopecks,o.checked_at
            FROM browser_price_cards c LEFT JOIN products p ON p.article=c.article
            LEFT JOIN browser_price_observations o ON o.product_id=c.product_id AND o.run_id=(
                SELECT run_id FROM browser_price_observations WHERE product_id=c.product_id ORDER BY checked_at DESC,run_id DESC LIMIT 1)
            ORDER BY c.article,c.role DESC,c.name,c.product_id''').fetchall()


def history(db, product_id):
    with db.read() as con:
        return con.execute('SELECT checked_at,card_kopecks,regular_kopecks FROM browser_price_observations WHERE product_id=? ORDER BY checked_at DESC LIMIT 500', (product_id,)).fetchall()


def collected_prices(db):
    """All confirmed browser prices, including cards whose current link was removed."""
    with db.read() as con:
        return con.execute('''SELECT o.run_id,o.product_id,o.checked_at,o.card_kopecks,
            o.regular_kopecks,o.title,c.article,c.role,c.name,c.pack_qty,
            p.name AS our_product_name
            FROM browser_price_observations AS o
            LEFT JOIN browser_price_cards AS c ON c.product_id=o.product_id
            LEFT JOIN products AS p ON p.article=c.article
            ORDER BY o.checked_at DESC,o.run_id DESC,o.product_id,c.article''').fetchall()


def _items(con):
    items = {}
    for r in con.execute('SELECT c.* FROM browser_price_cards c JOIN products p ON p.article=c.article AND p.active=1 ORDER BY c.product_id,c.article'):
        item = items.setdefault(r['product_id'], dict(product_id=r['product_id'], url=r['url'], mappings=[]))
        item['mappings'].append(dict(seller_sku=r['article'], name=r['name'], role=r['role'], pack_qty=r['pack_qty']))
    return list(items.values())


def _expire(con, now):
    # At 250 cards a single run normally takes tens of minutes. No automatic repeat of a lost job.
    con.execute("UPDATE browser_price_jobs SET state='failed',updated=?,message='Браузер не завершил проверку за 2 часа.' WHERE state='running' AND updated<?", (now, now-7200))


def queue_job(db, reason, *, automatic=False, now=None):
    now = time.time() if now is None else now
    with db.transaction() as con:
        con.execute('UPDATE browser_price_jobs SET state=state WHERE 0')
        if automatic and not con.execute('SELECT 1 FROM settings WHERE key=? AND value=\'1\'', (ENABLED,)).fetchone():
            return None
        _expire(con, now)
        existing = con.execute("SELECT id FROM browser_price_jobs WHERE state IN ('pending','running') LIMIT 1").fetchone()
        if existing:
            return existing['id']
        items = _items(con)
        if not items:
            return None
        job = uuid.uuid4().hex
        con.execute('INSERT INTO browser_price_jobs(id,created,updated,state,reason,items) VALUES(?,?,?,?,?,?)',
                    (job,now,now,'pending',reason,json.dumps(items,ensure_ascii=False)))
        return job


def cancel_pending(db):
    with db.transaction() as con:
        con.execute("UPDATE browser_price_jobs SET state='failed',updated=?,message='Задание отменено до запуска.' WHERE state='pending'", (time.time(),))


def claim(db, client, now=None):
    now = time.time() if now is None else now
    with db.transaction() as con:
        _expire(con, now)
        row = con.execute("SELECT * FROM browser_price_jobs WHERE state='running' LIMIT 1").fetchone()
        if row and row['client'] != client:
            return None
        if row is None:
            row = con.execute("SELECT * FROM browser_price_jobs WHERE state='pending' ORDER BY created LIMIT 1").fetchone()
            if row is None:
                return None
            con.execute("UPDATE browser_price_jobs SET state='running',client=?,updated=? WHERE id=?", (client,now,row['id']))
        return dict(job_id=row['id'], items=json.loads(row['items']), region='Москва')


def latest_job(db):
    with db.read() as con:
        return con.execute('SELECT id,state,created,updated,reason,message FROM browser_price_jobs ORDER BY created DESC LIMIT 1').fetchone()


def _stamp(value):
    d = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if d.tzinfo is None:
        raise ValueError('Время без часового пояса.')
    return d.astimezone(timezone.utc).isoformat(timespec='milliseconds')


def _kopecks(price):
    if type(price) not in (int,float):
        raise ValueError('Некорректная цена.')
    try:
        value = Decimal(str(price))*100
        if not value.is_finite() or not 0 < value <= 10**10 or value != value.to_integral_value():
            raise ValueError('Некорректная цена.')
        return int(value)
    except InvalidOperation:
        raise ValueError('Некорректная цена.') from None


def _import(con, report, items, now):
    if not isinstance(report, dict) or report.get('schema_version')!=1 or report.get('source')!='ozon-price-monitor' or report.get('marketplace')!='ozon' or report.get('requested_region')!='Москва':
        raise ValueError('Нужен JSON Ozon Price Monitor для Москвы.')
    run = str(report.get('run_id',''))
    if not re.fullmatch(r'[0-9a-fA-F-]{32,36}',run):
        raise ValueError('Некорректный идентификатор проверки.')
    started, finished = _stamp(report['started_at']), _stamp(report['finished_at'])
    rows = report.get('rows')
    if not isinstance(rows,list) or len(rows)>250 or report.get('processed_count')!=len(rows) or started>finished:
        raise ValueError('Некорректный состав проверки.')
    if con.execute('SELECT 1 FROM browser_price_runs WHERE run_id=?',(run,)).fetchone():
        return run, None, 'Эта проверка уже импортирована.'
    allowed={i['product_id'] for i in items}; accepted={}
    for row in rows:
        if not isinstance(row,dict):
            continue
        pid = row.get('product_id')
        if not isinstance(pid,str) or pid not in allowed or pid in accepted:
            continue
        if not (row.get('region')=='Москва' and row.get('requested_region')=='Москва' and
                row.get('region_status')=='pickup_confirmed' and row.get('region_evidence')=='exact_pickup_address_and_number' and
                isinstance(row.get('region_probe'),dict) and row['region_probe'].get('point_number_verified') is True and
                row.get('usable_for_moscow_comparison') is True and row.get('usable_card_price') is True and
                row.get('usable_regular_price') is True and row.get('price_status')=='verified_labels' and row.get('currency')=='RUB' and row.get('status')=='ok'):
            continue
        try:
            if card_url(row['requested_url'])[0]!=pid or card_url(row['url'])[0]!=pid:
                continue
            checked=_stamp(row['read_at'])
            if not started<=checked<=finished or _stamp(row['pickup_confirmed_at'])!=checked:
                continue
            title=row.get('title','')
            if not isinstance(title,str):
                title=''
            title=' '.join(title.split())[:300]
            accepted[pid]=(checked,_kopecks(row['price_card']),_kopecks(row['price_regular']),title)
        except (ValueError,KeyError,TypeError,AttributeError):
            continue
    count=len(accepted); expected=len(allowed)
    msg=f'Подтверждённых московских цен: {count} из {expected}.'
    if report.get('completed') is not True:
        msg += ' Проверка прервана: '+str(report.get('stop_reason','неизвестно'))[:80]+'.'
    con.execute('INSERT INTO browser_price_runs VALUES(?,?,?,?,?,?,?)',(run,started,finished,now,expected,count,msg))
    con.executemany('''INSERT INTO browser_price_observations
        (run_id,product_id,checked_at,card_kopecks,regular_kopecks,title)
        VALUES(?,?,?,?,?,?)''',((run,pid,*values) for pid,values in accepted.items()))
    return run,count,msg


def import_manual(db, report):
    with db.transaction() as con:
        con.execute('UPDATE browser_price_jobs SET state=state WHERE 0')
        rows = report.get('rows') if isinstance(report,dict) else None
        if not isinstance(rows,list):
            raise ValueError('В файле нет списка карточек.')
        ids = {row.get('product_id') for row in rows if isinstance(row,dict) and isinstance(row.get('product_id'),str)}
        items = [dict(product_id=pid) for pid in sorted(ids)]
        if not items:
            raise ValueError('В файле нет карточек Ozon.')
        return _import(con,report,items,time.time())[2]


def finish_job(db, job_id, client, report=None, error=None, now=None):
    now=time.time() if now is None else now
    with db.transaction() as con:
        con.execute('UPDATE browser_price_jobs SET state=state WHERE 0')
        row=con.execute('SELECT * FROM browser_price_jobs WHERE id=?',(job_id,)).fetchone()
        if not row or row['client']!=client:
            return dict(accepted=False,message='Задание уже не принадлежит этому браузеру.')
        if row['state'] in TERMINAL:
            return dict(accepted=True,message=row['message'])
        if row['state']!='running':
            return dict(accepted=False,message='Задание не запущено.')
        run=None
        if error:
            state,msg='failed',str(error)[:500]
        else:
            try:
                if report.get('oa_job_id')!=job_id or report.get('trigger')!='oa':
                    raise ValueError('Отчёт не соответствует заданию ОА.')
                items=json.loads(row['items'])
                expected=len(items)
                if report.get('expected_count') != expected or not isinstance(report.get('rows'),list) or len(report['rows'])>expected:
                    raise ValueError('Состав отчёта отличается от задания ОА.')
                if report.get('completed') is True and len(report['rows'])!=expected:
                    raise ValueError('Неполный отчёт отмечен завершённым.')
                run,count,msg=_import(con,report,items,now)
                if count is None:
                    count=con.execute('SELECT accepted FROM browser_price_runs WHERE run_id=?',(run,)).fetchone()[0]
                state='done' if count==expected and report.get('completed') is True else 'partial' if count else 'failed'
            except (ValueError,KeyError,TypeError,AttributeError):
                state,msg='failed','Отчёт не прошёл проверку формата или региона.'
        con.execute('UPDATE browser_price_jobs SET state=?,updated=?,message=?,run_id=? WHERE id=?',(state,now,msg,run,job_id))
        return dict(accepted=True,message=msg)
