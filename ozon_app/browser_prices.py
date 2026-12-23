"""Public Moscow card prices. Independent of Seller API prices and financial reports."""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from .marketplace_journal import OZON_CHROME, outcome, record_in, rub

PRICE_CHECK = "Проверка цен карточек"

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
CREATE TABLE IF NOT EXISTS browser_price_card_checks (
    product_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    updated REAL NOT NULL,
    job_id TEXT
);
CREATE TABLE IF NOT EXISTS browser_price_notifications (
    job_id TEXT PRIMARY KEY REFERENCES browser_price_jobs(id),
    notified_at REAL NOT NULL,
    delivered INTEGER NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS price_sync_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    started_at REAL NOT NULL,
    job_id TEXT,
    own_prices_at REAL,
    finished_at REAL,
    cancelled INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_price_sync_cycles_account ON price_sync_cycles(client_id,id DESC);
CREATE TABLE IF NOT EXISTS browser_price_launches (
    job_id TEXT PRIMARY KEY REFERENCES browser_price_jobs(id),
    attempted_at REAL NOT NULL,
    outcome TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    owner_pid INTEGER,
    closed_at REAL,
    close_detail TEXT NOT NULL DEFAULT ''
);
"""
ENABLED = 'browser_prices_with_demand'
LAST_SEEN = 'browser_prices_last_connection'
ACCESS_PAUSE = 'browser_prices_access_pause_until'
ACCESS_PAUSE_SECONDS = 30 * 60
NAVIGATION_PAUSE_SECONDS = 10 * 60
TERMINAL = ('done', 'partial', 'failed')


def access_pause_until(con, now):
    row = con.execute('SELECT value FROM settings WHERE key=?', (ACCESS_PAUSE,)).fetchone()
    try:
        until = float(row['value']) if row else 0
    except (TypeError, ValueError):
        return 0
    return until if now < until <= now + ACCESS_PAUSE_SECONDS else 0


def finished_launches(db):
    with db.read() as con:
        return [row[0] for row in con.execute("""SELECT j.id FROM browser_price_jobs j
            JOIN browser_price_launches l ON l.job_id=j.id
            WHERE j.state IN ('done','partial','failed') AND l.outcome='started'
            ORDER BY j.updated DESC LIMIT 50""")]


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
        if not con.execute('SELECT 1 FROM browser_price_cards WHERE product_id=? LIMIT 1', (product_id,)).fetchone():
            con.execute('DELETE FROM browser_price_card_checks WHERE product_id=?', (product_id,))


def cards(db):
    with db.read() as con:
        return con.execute('''SELECT c.*, p.active, o.card_kopecks,o.regular_kopecks,o.checked_at,
            s.state AS check_state,s.message AS check_message,s.updated AS check_updated
            FROM browser_price_cards c LEFT JOIN products p ON p.article=c.article
            LEFT JOIN browser_price_card_checks s ON s.product_id=c.product_id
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


def _set_check_states(con, product_ids, state, message, now, job_id=None):
    ids = sorted(set(str(pid) for pid in product_ids))
    if not ids:
        return
    con.executemany('''INSERT INTO browser_price_card_checks(product_id,state,message,updated,job_id)
        VALUES(?,?,?,?,?) ON CONFLICT(product_id) DO UPDATE SET state=excluded.state,
        message=excluded.message,updated=excluded.updated,job_id=excluded.job_id''',
                    ((pid, state, str(message)[:500], now, job_id) for pid in ids))


def _expire(con, now):
    # At 250 cards a single run normally takes tens of minutes. No automatic repeat of a lost job.
    expired = con.execute("SELECT id,items FROM browser_price_jobs WHERE state='running' AND updated<?", (now-7200,)).fetchall()
    con.execute("UPDATE browser_price_jobs SET state='failed',updated=?,message='Браузер не завершил проверку за 2 часа.' WHERE state='running' AND updated<?", (now, now-7200))
    for row in expired:
        try:
            ids = [item['product_id'] for item in json.loads(row['items']) if isinstance(item, dict)]
        except (TypeError, ValueError, KeyError):
            ids = []
        _set_check_states(con, ids, 'error', 'Проверка не завершилась за 2 часа. Нажмите «Проверить цены сейчас».', now, row['id'])
        record_in(con, OZON_CHROME, PRICE_CHECK, "failed", "Chrome не завершил проверку за 2 часа.",
                  (f"Ozon {pid}: цена не подтверждена." for pid in ids), reference=row["id"], now=now)


def queue_job(db, reason, *, automatic=False, now=None, product_ids=None, prices_at=None):
    from .competitor_checks import ozon_enabled
    if not ozon_enabled(db):
        return None
    now = time.time() if now is None else now
    with db.transaction() as con:
        con.execute('UPDATE browser_price_jobs SET state=state WHERE 0')
        if automatic and not con.execute('SELECT 1 FROM settings WHERE key=? AND value=\'1\'', (ENABLED,)).fetchone():
            return None
        _expire(con, now)
        all_items = _items(con)
        if product_ids is None:
            items = all_items
        else:
            wanted = {str(pid) for pid in product_ids}
            items = [item for item in all_items if item['product_id'] in wanted]
            if len(items) != len(wanted):
                raise ValueError('Карточка не найдена среди наших и конкурентных карточек активных товаров.')
        if not items:
            return None
        requested_ids = {item['product_id'] for item in items}
        # A pending/running job that already contains all requested cards covers
        # this request. A targeted single-card job does NOT swallow the full
        # scheduled run for all remaining cards: sets are compared explicitly.
        for existing in con.execute("SELECT id,items FROM browser_price_jobs WHERE state IN ('pending','running') ORDER BY created"):
            try:
                existing_ids = {item['product_id'] for item in json.loads(existing['items']) if isinstance(item, dict)}
            except (TypeError, ValueError, KeyError):
                continue
            if requested_ids <= existing_ids:
                return existing['id']
        # Автоматический повтор после ошибок заказов не должен заново открывать
        # Chrome и присылать второй тост, если те же карточки уже успешно
        # проверены в пределах допустимого расхождения (по умолчанию час).
        if automatic and prices_at is not None:
            from .price_freshness import MAX_DIFFERENCE_SECONDS
            for existing in con.execute("SELECT id,items,updated FROM browser_price_jobs WHERE state='done' ORDER BY updated DESC"):
                if abs(float(existing['updated']) - float(prices_at)) > MAX_DIFFERENCE_SECONDS:
                    continue
                try:
                    existing_ids = {item['product_id'] for item in json.loads(existing['items']) if isinstance(item, dict)}
                except (TypeError, ValueError, KeyError):
                    continue
                if requested_ids <= existing_ids:
                    return existing['id']
        job = uuid.uuid4().hex
        con.execute('INSERT INTO browser_price_jobs(id,created,updated,state,reason,items) VALUES(?,?,?,?,?,?)',
                    (job,now,now,'pending',reason,json.dumps(items,ensure_ascii=False)))
        _set_check_states(con, requested_ids, 'pending', 'Ожидает проверки в Chrome.', now, job)
        record_in(con, OZON_CHROME, PRICE_CHECK, "started", f"В очереди: {len(items)} карточек. {reason}",
                  reference=job, now=now)
        return job


def cancel_pending(db):
    now = time.time()
    with db.transaction() as con:
        con.execute('UPDATE browser_price_jobs SET state=state WHERE 0')
        rows = con.execute("SELECT id,items FROM browser_price_jobs WHERE state='pending'").fetchall()
        con.execute("UPDATE browser_price_jobs SET state='failed',updated=?,message='Задание отменено до запуска.' WHERE state='pending'", (now,))
        for row in rows:
            try:
                ids = [item['product_id'] for item in json.loads(row['items']) if isinstance(item, dict)]
            except (TypeError, ValueError, KeyError):
                ids = []
            _set_check_states(con, ids, 'error', 'Проверка отменена до запуска.', now, row['id'])
            record_in(con, OZON_CHROME, PRICE_CHECK, "cancelled", f"Отменено до запуска: {len(ids)} карточек.",
                      (f"Ozon {pid}: не проверена." for pid in ids), reference=row["id"], now=now)


def unchecked_cards(db):
    """Current, active links missing a confirmation in the last interrupted run."""
    with db.read() as con:
        job = con.execute('SELECT * FROM browser_price_jobs ORDER BY created DESC LIMIT 1').fetchone()
        if not job or job['state'] not in ('partial', 'failed') or not job['run_id']:
            return []
        active = {item['product_id'] for item in _items(con)}
        done = {row[0] for row in con.execute(
            'SELECT product_id FROM browser_price_observations WHERE run_id=?', (job['run_id'],))}
        return [item['product_id'] for item in json.loads(job['items'])
                if item['product_id'] in active - done]


def claim(db, client, now=None):
    now = time.time() if now is None else now
    with db.transaction() as con:
        con.execute('UPDATE browser_price_jobs SET state=state WHERE 0')
        _expire(con, now)
        row = con.execute("SELECT * FROM browser_price_jobs WHERE state='running' LIMIT 1").fetchone()
        if row and row['client'] != client:
            return None
        if row is None:
            if access_pause_until(con, now):
                return None
            row = con.execute("SELECT * FROM browser_price_jobs WHERE state='pending' ORDER BY created LIMIT 1").fetchone()
            if row is None:
                return None
            con.execute("UPDATE browser_price_jobs SET state='running',client=?,updated=? WHERE id=?", (client,now,row['id']))
            record_in(con, OZON_CHROME, PRICE_CHECK, "started", "Расширение начало проверку карточек.",
                      reference=row["id"], now=now)
        try:
            ids = [item['product_id'] for item in json.loads(row['items']) if isinstance(item, dict)]
        except (TypeError, ValueError, KeyError):
            ids = []
        _set_check_states(con, ids, 'running', 'Расширение проверяет карточку в Chrome.', now, row['id'])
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
            confirmed=_stamp(row['pickup_confirmed_at'])
            # Ozon pickup confirmation and the price read are captured a few
            # milliseconds apart. Require the same confirmation moment within
            # a small tolerance instead of rejecting real reports for 1 ms.
            if (not started<=checked<=finished or
                    abs(datetime.fromisoformat(confirmed)-datetime.fromisoformat(checked))>timedelta(seconds=2)):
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
        last = rows[-1] if rows else None
        if isinstance(last, dict):
            pid, status = last.get('product_id'), last.get('status')
            if (isinstance(pid, str) and pid in allowed and isinstance(status, str)
                    and re.fullmatch(r'[a-z0-9_:]{1,50}', status) and status != 'ok'):
                msg += f' Карточка Ozon {pid}, статус {status}.'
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
        run, count, message = _import(con, report, items, time.time())
        if count is not None:
            record_in(con, OZON_CHROME, "Импорт отчёта о ценах", outcome(count, len(items)), message,
                      reference=run)
        return message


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
        run=None; count=0
        try:
            items=json.loads(row['items'])
            if not isinstance(items,list):items=[]
        except (TypeError,ValueError,KeyError):
            items=[]
        if error:
            state,msg='failed',str(error)[:500]
        else:
            try:
                if report.get('oa_job_id')!=job_id or report.get('trigger')!='oa':
                    raise ValueError('Отчёт не соответствует заданию ОА.')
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
        stop_reason = report.get('stop_reason') if isinstance(report, dict) else ''
        if run and state != 'done':
            pause = (ACCESS_PAUSE_SECONDS if stop_reason in ('http_denied', 'access_challenge')
                     else NAVIGATION_PAUSE_SECONDS if stop_reason in ('navigation_changed', 'network_error') else 0)
            if pause:
                until = max(now + pause, access_pause_until(con, now))
                con.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                            (ACCESS_PAUSE, str(until)))
        con.execute('UPDATE browser_price_jobs SET state=?,updated=?,message=?,run_id=? WHERE id=?',(state,now,msg,run,job_id))
        # Persist a per-card outcome for the new editable competitor table.
        accepted = set()
        report_rows = {}
        if run and isinstance(report, dict) and isinstance(report.get('rows'), list):
            accepted = {r[0] for r in con.execute(
                'SELECT product_id FROM browser_price_observations WHERE run_id=?', (run,))}
            for report_row in report['rows']:
                if isinstance(report_row, dict) and isinstance(report_row.get('product_id'), str):
                    report_rows.setdefault(report_row['product_id'], report_row)
        error_names = {
            'wrong_product': 'Ozon вернул другой товар. Проверьте ссылку.',
            'navigation_changed': 'Ozon перенаправил страницу.',
            'http_denied': 'Ozon ограничил доступ.',
            'access_challenge': 'Ozon требует проверки в браузере.',
            'not_found': 'Товар не найден на Ozon. Проверьте ссылку.',
        }
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get('product_id'), str):
                continue
            pid = item['product_id']
            if pid in accepted:
                _set_check_states(con, [pid], 'done', 'Цена подтверждена.', now, job_id)
                title = con.execute('SELECT title FROM browser_price_observations WHERE run_id=? AND product_id=?',
                                    (run, pid)).fetchone()
                if title and title[0]:
                    # An automatically added card starts as "Ozon <id>".
                    # Replace only that placeholder; never overwrite a user's name.
                    con.execute('UPDATE browser_price_cards SET name=? WHERE product_id=? AND name=?',
                                (str(title[0])[:200], pid, f'Ozon {pid}'))
            elif pid in report_rows:
                status_code = str(report_rows[pid].get('status') or 'unknown')
                message = (error_names.get(status_code)
                           or ('Цена не подтверждена: нужен подтверждённый московский ПВЗ и корректные подписи цены.'
                               if status_code == 'ok' else f'Цена не подтверждена (статус: {status_code}).'))
                navigation = report_rows[pid].get('navigation')
                if status_code == 'wrong_product' and isinstance(navigation, dict):
                    actual_id = navigation.get('product_id')
                    if (navigation.get('destination') == 'another_product' and isinstance(actual_id, str)
                            and re.fullmatch(r'[0-9]{5,20}', actual_id)):
                        message = f'Ozon открыл другую карточку ({actual_id}). Проверьте ссылку.'
                    else:
                        message = 'Адрес проверки изменился. Цена этой карточки не подтверждена.'
                _set_check_states(con, [pid], 'error', message, now, job_id)
            elif run and isinstance(report, dict) and report.get('completed') is not True:
                reason = error_names.get(str(stop_reason), str(stop_reason or 'неизвестно'))
                _set_check_states(con, [pid], 'error',
                                  f'Проверка прервана: {reason} Цена осталась на дату последней успешной проверки.', now, job_id)
            else:
                _set_check_states(con, [pid], 'error', str(msg) or 'Цена не подтверждена.', now, job_id)
        prices = {p["product_id"]: p for p in con.execute(
            """SELECT product_id, title, card_kopecks, regular_kopecks
               FROM browser_price_observations WHERE run_id=?""", (run,))}
        checks = {c["product_id"]: c["message"] for c in con.execute(
            "SELECT product_id,message FROM browser_price_card_checks WHERE job_id=?", (job_id,))}
        details = []
        for item in items:
            pid = item["product_id"]
            price = prices.get(pid)
            if price is None:
                details.append(f"Ozon {pid}: {checks.get(pid, 'Цена не подтверждена.')}")
            else:
                details.append(f"Ozon {pid} · {price['title']}: с банками {rub(price['card_kopecks'])}; "
                               f"с другими банками {rub(price['regular_kopecks'])}.")
        status = "success" if state == "done" else "partial" if count else "failed"
        record_in(con, OZON_CHROME, PRICE_CHECK, status, msg, details, reference=job_id, now=now)
        notification = None
        if state == 'done' and count == expected and expected > 0:
            from .price_update_notifications import success_notification
            notification = success_notification(items, count)
        return dict(accepted=True,message=msg, notification=notification)
