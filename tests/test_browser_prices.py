import json
import sqlite3
import tempfile
import time
import unittest
import urllib.request
import urllib.error
from pathlib import Path
from datetime import date, datetime
from unittest.mock import patch

from ozon_app import browser_prices as prices
from ozon_app.competitor_prices_ui import competitor_groups
from ozon_app.browser_bridge import Bridge, pair
from ozon_app.database import Database
from ozon_app.demand_schedule import Plan, bind, write_json
from ozon_app.demand_worker import refresh_manual, tick
from ozon_app.seller_prices import SellerCredentials
from ozon_app.seller_sync import OzonSyncResult
from ozon_app.service import AppService
from ozon_app.windows_schedule import command_id
from ozon_app.models import Product

URL='https://www.ozon.ru/product/fixture-307873918/'
CLIENT='c'*32
RUN='12345678-1234-1234-1234-123456789abc'


def report(job, *, region='Москва', number=True, value=442, product_id='307873918', url=URL, title=''):
    start='2026-12-12T10:09:49.558Z'; checked='2026-12-12T10:09:58.977Z'; end='2026-12-12T10:10:29.567Z'
    return dict(schema_version=1,source='ozon-price-monitor',extension_version='0.7.0',marketplace='ozon',requested_region='Москва',run_id=RUN,oa_job_id=job,trigger='oa',started_at=start,finished_at=end,completed=True,processed_count=1,expected_count=1,rows=[dict(product_id=product_id,url=url,requested_url=url,title=title,read_at=checked,pickup_confirmed_at=checked,region=region,requested_region='Москва',region_status='pickup_confirmed',region_evidence='exact_pickup_address_and_number',region_probe={'point_number_verified':number},price_card=value,price_regular=491,price_status='verified_labels',status='ok',currency='RUB',usable_for_moscow_comparison=True,usable_card_price=True,usable_regular_price=True)])


class BrowserPricesTests(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory();self.addCleanup(d.cleanup)
        self.home=Path(d.name)/'timer';self.root=Path(d.name)/'store';self.service=AppService(self.root);self.db=self.service.db
        self.db.save_products([Product(article='SKU',name='Горшок'),Product(article='SECOND',name='Горшок 2')], source='test')
        prices.save_card(self.db,'SKU',URL,'competitor','Конкурент',2)
    def test_queue_and_idempotent_exact_price_import(self):
        prices.save_card(self.db,'SECOND',URL,'competitor','Та же карточка',1)
        first=prices.queue_job(self.db,'Ручная проверка');self.assertEqual(first,prices.queue_job(self.db,'По расписанию'))
        task=prices.claim(self.db,CLIENT);self.assertEqual(len(task['items']),1);self.assertEqual(len(task['items'][0]['mappings']),2)
        self.assertIsNone(prices.claim(self.db,'d'*32));self.assertEqual(task,prices.claim(self.db,CLIENT))
        self.assertTrue(prices.finish_job(self.db,first,CLIENT,report(first))['accepted']);self.assertEqual(prices.latest_job(self.db)['state'],'done')
        self.assertTrue(prices.finish_job(self.db,first,CLIENT,report(first))['accepted']);self.assertEqual(len(prices.history(self.db,'307873918')),1)
        self.assertEqual([r['card_kopecks'] for r in prices.cards(self.db)],[44200,44200]);self.assertFalse(self.db.list_runs())
    def test_collected_prices_keep_product_title_after_unlink(self):
        data=report('manual')
        data['rows'][0]['title']='  Горшок   конкурента · Ozon  '
        prices.import_manual(self.db,data)
        entries=prices.collected_prices(self.db)
        self.assertEqual(len(entries),1)
        self.assertEqual(entries[0]['title'],'Горшок конкурента · Ozon')
        self.assertEqual(entries[0]['article'],'SKU')
        prices.delete_card(self.db,'SKU','307873918')
        entries=prices.collected_prices(self.db)
        self.assertEqual(len(entries),1)
        self.assertEqual(entries[0]['title'],'Горшок конкурента · Ozon')
        self.assertIsNone(entries[0]['article'])
    def test_manual_import_includes_card_without_article_mapping(self):
        prices.delete_card(self.db,'SKU','307873918')
        data=report('manual')
        data['rows'][0]['title']='Горшок Ozon'
        self.assertIn('1 из 1',prices.import_manual(self.db,data))
        entry=prices.collected_prices(self.db)[0]
        self.assertEqual(entry['title'],'Горшок Ozon')
        self.assertIsNone(entry['article'])
    def test_existing_price_database_gains_title_column(self):
        path=self.root/'old-price.sqlite3'
        con=sqlite3.connect(path)
        try:
            con.execute('''CREATE TABLE browser_price_observations (
                run_id TEXT NOT NULL, product_id TEXT NOT NULL, checked_at TEXT NOT NULL,
                card_kopecks INTEGER NOT NULL, regular_kopecks INTEGER NOT NULL,
                PRIMARY KEY(run_id,product_id))''')
            con.commit()
        finally:
            con.close()
        db=Database(path)
        with db.read() as con:
            columns={row[1] for row in con.execute('PRAGMA table_info(browser_price_observations)')}
        self.assertIn('title',columns)
    def test_wrong_pickup_does_not_overwrite_last_valid_price(self):
        prices.import_manual(self.db,report('manual'))
        job=prices.queue_job(self.db,'Проверка');prices.claim(self.db,CLIENT)
        bad=report(job,region='Бердск',value=272);bad['run_id']='a'*32
        prices.finish_job(self.db,job,CLIENT,bad);self.assertEqual(prices.latest_job(self.db)['state'],'failed')
        self.assertEqual(prices.cards(self.db)[0]['card_kopecks'],44200)
        self.assertEqual(len(prices.history(self.db,'307873918')),1)
    def test_partial_denial_saves_confirmed_prices_and_delays_claim_for_remaining_cards(self):
        from ozon_app.browser_autostart import launch_pending_chrome

        other_id = '444444444'
        other_url = f'https://www.ozon.ru/product/fixture-{other_id}/'
        prices.save_card(self.db, 'SECOND', other_url, 'competitor', 'Другая карточка', 1)
        earlier = report('manual', product_id=other_id, url=other_url, value=321)
        earlier['run_id'] = 'e' * 32
        prices.import_manual(self.db, earlier)
        original = tuple(prices.history(self.db, other_id)[0])
        job = prices.queue_job(self.db, 'Проверка', now=100)
        prices.claim(self.db, CLIENT, now=110)
        data = report(job)
        data.update(completed=False, stop_reason='http_denied', expected_count=2, processed_count=2)
        data['rows'].append(dict(product_id=other_id, status='http_denied:403'))
        result = prices.finish_job(self.db, job, CLIENT, data, now=120)
        self.assertIn(other_id, result['message'])
        self.assertIsNone(result['notification'])
        self.assertEqual(prices.latest_job(self.db)['state'], 'partial')
        self.assertEqual(tuple(prices.history(self.db, other_id)[0]), original)
        self.assertEqual(len(prices.history(self.db, '307873918')), 1)
        self.assertEqual(prices.unchecked_cards(self.db), [other_id])
        followup = prices.queue_job(self.db, 'Продолжить', product_ids=prices.unchecked_cards(self.db), now=125)
        with patch('ozon_app.browser_autostart.open_monitoring_in_chrome') as launcher:
            self.assertEqual(launch_pending_chrome(self.db, now=126), 'paused')
            launcher.assert_not_called()
        self.assertIsNone(prices.claim(self.db, CLIENT, now=127))
        # A manual click during backoff joins the existing deferred retry.
        self.assertEqual(followup, job)
        due = 120 + prices.ACCESS_PAUSE_SECONDS
        retry = prices.queue_access_retry(self.db, now=due)
        self.assertTrue(retry)
        self.assertNotEqual(retry, job)
        task = prices.claim(self.db, CLIENT, now=due)
        self.assertEqual(task['job_id'], retry)
        self.assertEqual([item['product_id'] for item in task['items']], [other_id])
    def deny_access(self, job, now):
        data = report(job)
        data.update(run_id=job, completed=False, stop_reason="http_denied",
                    rows=[dict(product_id="307873918", status="http_denied:403")])
        prices.finish_job(self.db, job, CLIENT, data, now=now)

    def test_probe_repeats_at_30_minutes_then_resumes(self):
        from ozon_app.browser_autostart import launch_pending_chrome
        calls = []
        first = prices.queue_job(self.db, "По расписанию", now=100)
        prices.claim(self.db, CLIENT, now=101)
        self.deny_access(first, 120)
        def tick_at(at):
            return launch_pending_chrome(self.db, now=at, launcher=calls.append, chrome_probe=set)
        self.assertEqual(tick_at(1919), "paused")
        self.assertEqual(calls, [])
        self.assertEqual(tick_at(1920), "started")
        self.assertEqual(tick_at(1921), "already_started")
        self.assertEqual(len(calls), 1)
        job = prices.claim(self.db, CLIENT, now=1922, probe=True)
        self.assertTrue(job["access_probe"])
        self.deny_access(job["job_id"], 1930)
        self.assertEqual(tick_at(5529), "paused")
        self.assertEqual(tick_at(5530), "started")
        self.assertEqual(len(calls), 2)
        retry = prices.claim(self.db, CLIENT, now=5531, probe=True)["job_id"]
        prices.finish_job(self.db, retry, CLIENT, report(retry), now=5540)
        self.assertEqual(prices.latest_job(self.db)["state"], "done")
        self.assertFalse(self.db.get_setting(prices.RETRY_JOB))
        self.assertEqual(tick_at(6000), "none")
        with self.db.read() as con:
            events = con.execute("SELECT status FROM marketplace_events WHERE operation=? ORDER BY id", (prices.ACCESS_CHECK,))
            self.assertEqual([r[0] for r in events], ["failed","started","failed","started","success"])

    def test_stop_during_403_wait_prevents_retry(self):
        job = prices.queue_job(self.db, "По расписанию", now=100)
        prices.claim(self.db, CLIENT, now=101)
        self.deny_access(job, 120)
        self.assertTrue(self.db.get_setting(prices.RETRY_JOB))
        self.assertEqual(prices.request_stop(self.db), "cancelled")
        self.assertIsNone(prices.queue_access_retry(self.db, now=99999))

    def test_invalid_url_or_number_not_accepted(self):
        with self.assertRaises(ValueError):prices.save_card(self.db,'SKU','https://ozon.ru.evil.invalid/product/307873918/','own','test',1)
        prices.import_manual(self.db, report('manual',number=False))
        self.assertFalse(prices.history(self.db,'307873918'))
    def test_uses_existing_schedule_and_starts_chrome_only_after_prices_success(self):
        now=datetime(2026,12,12,8).timestamp();creds=SellerCredentials('101','test')
        profile=bind(Plan(background=False,minutes=180),'101',self.root,command_id(),now=now)
        write_json(self.home/'schedule.json',profile)
        calls=[]
        succeed=[False]
        def refresh(*args,**kw):
            calls.append(1)
            return OzonSyncResult(our_prices_at=now) if succeed[0] else OzonSyncResult(errors=['API error'])
        def step(t):return tick(self.home,background=False,credentials=creds,service=self.service,clock=lambda:t,session='today',refresh=refresh)
        self.db.set_setting(prices.ENABLED,'1')
        step(now)
        # Ошибка получения наших цен: Chrome ещё не ставился.
        self.assertIsNone(prices.latest_job(self.db))
        with self.db.read() as con:
            first=con.execute('SELECT job_id,own_prices_at,finished_at FROM price_sync_cycles ORDER BY id DESC LIMIT 1').fetchone()
        self.assertIsNone(first['job_id']);self.assertIsNone(first['own_prices_at']);self.assertIsNotNone(first['finished_at'])
        # Повтор после ошибки: сначала успешно получены наши цены, затем Chrome.
        succeed[0]=True
        step(now+300)
        job=prices.latest_job(self.db)
        self.assertIsNotNone(job);self.assertEqual(job['state'],'pending')
        with self.db.read() as con:
            second=con.execute('SELECT job_id,own_prices_at FROM price_sync_cycles ORDER BY id DESC LIMIT 1').fetchone()
        self.assertEqual(second['job_id'],job['id']);self.assertIsNotNone(second['own_prices_at'])
        self.assertEqual(job['state'],'pending');self.assertGreaterEqual(len(calls),2)
    def test_failed_browser_job_is_requeued_only_after_next_successful_prices(self):
        now=datetime(2026,12,12,8).timestamp();creds=SellerCredentials('101','test')
        profile=bind(Plan(background=False,minutes=180),'101',self.root,command_id(),now=now)
        write_json(self.home/'schedule.json',profile)
        def refresh(*args,**kw):return OzonSyncResult(our_prices_at=now)
        def step(t):return tick(self.home,background=False,credentials=creds,service=self.service,clock=lambda:t,session='today',refresh=refresh)
        self.db.set_setting(prices.ENABLED,'1')
        step(now)
        first=prices.latest_job(self.db)
        self.assertEqual(first['state'],'pending')
        # Расширение не смогло выполнить уже поставленное после успешных цен задание.
        prices.cancel_pending(self.db)
        self.assertEqual(prices.latest_job(self.db)['state'],'failed')
        with patch('ozon_app.seller_sync.refresh_prices_and_orders',return_value=OzonSyncResult(our_prices_at=now+400)):
            refresh_manual(self.home,self.service,creds,date(2026,12,12),lambda _:None,cancelled=lambda:False,prices_ready=lambda _:None)
        second=prices.latest_job(self.db)
        self.assertEqual(second['state'],'pending')
        self.assertNotEqual(second['id'],first['id'])
    def test_authenticated_local_transport_against_real_http_server(self):
        notifier = patch('ozon_app.price_update_notifications.notify_windows', return_value=True)
        notify = notifier.start(); self.addCleanup(notifier.stop)
        token=pair(self.home,self.root);bridge=Bridge(self.home,lambda:self.root,port=0);bridge.ensure();self.addCleanup(bridge.close)
        port=bridge.server.server_port; job=prices.queue_job(self.db,'Проверка')
        def post(path, data, key=token):
            req=urllib.request.Request(f'http://127.0.0.1:{port}/v1/{path}',data=json.dumps(dict(client=CLIENT,**data)).encode(),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
            with urllib.request.urlopen(req,timeout=3) as resp:return json.load(resp)
        with self.assertRaises(urllib.error.HTTPError) as ex:post('claim',{},'wrong')
        self.assertEqual(ex.exception.code,401);self.assertEqual(prices.latest_job(self.db)['state'],'pending')
        self.assertTrue(post('ping',{})['ok'])
        job_info = post('claim',dict(version="0.7.7",ready=False,access_probe=True))["job"]
        self.assertTrue(job_info["progress_enabled"])
        self.assertEqual(job_info['job_id'],job)
        row = report(job)["rows"][0]
        from datetime import datetime, timezone
        row["pickup_confirmed_at"] = row["read_at"] = datetime.now(timezone.utc).isoformat()
        self.assertFalse(post("status",dict(job_id=job,card=row))["stop"])
        with self.db.read() as con:
            self.assertEqual(con.execute("SELECT price FROM monitor_checks WHERE job=?", (job,)).fetchone()[0],44200)
        self.assertTrue(post('finish',{'job_id':job,'report':report(job)})['accepted']);self.assertEqual(prices.latest_job(self.db)['state'],'done')
        notify.assert_not_called()
        self.assertIsNone(post('claim',{})['job'])
    def test_competitor_overview_uses_only_active_products(self):
        groups=competitor_groups(self.db)
        self.assertEqual([(p.article,[c['product_id'] for c in cards]) for p,cards in groups],[('SECOND',[]),('SKU',['307873918'])])
        self.db.save_product(Product(article='SKU',name='Горшок',active=False),source='test')
        groups=competitor_groups(self.db)
        self.assertEqual([p.article for p,_ in groups],['SECOND'])
    def test_real_millisecond_confirmation_offset_is_accepted(self):
        data=report('manual')
        data['rows'][0]['pickup_confirmed_at']='2026-12-12T10:09:58.976Z'
        prices.import_manual(self.db,data)
        self.assertEqual(len(prices.history(self.db,'307873918')),1)
    def test_targeted_job_checks_only_new_card_and_full_run_is_not_swallowed(self):
        new_url='https://www.ozon.ru/product/new-competitor-555555555/'
        prices.save_card(self.db,'SECOND',new_url,'competitor','Ozon 555555555',1)
        job=prices.queue_job(self.db,'Ручная проверка',product_ids={'555555555'},now=100)
        self.assertIsNotNone(job)
        card=next(r for r in prices.cards(self.db) if r['product_id']=='555555555')
        self.assertEqual(card['check_state'],'pending')
        self.assertIsNone(next(r for r in prices.cards(self.db) if r['product_id']=='307873918')['check_state'])
        task=prices.claim(self.db,CLIENT,now=101)
        self.assertEqual(task['job_id'],job)
        self.assertEqual([i['product_id'] for i in task['items']],['555555555'])
        self.assertEqual(next(r for r in prices.cards(self.db) if r['product_id']=='555555555')['check_state'],'running')
        full=prices.queue_job(self.db,'Ручная проверка',now=102)
        self.assertNotEqual(full,job)
        with self.db.read() as con:
            pending=json.loads(con.execute('SELECT items FROM browser_price_jobs WHERE id=?',(full,)).fetchone()[0])
        self.assertEqual({i['product_id'] for i in pending},{'307873918','555555555'})
        done=report(job,product_id='555555555',url=new_url,value=199,title='Настоящее название нового конкурента')
        self.assertTrue(prices.finish_job(self.db,job,CLIENT,done,now=103)['accepted'])
        card=next(r for r in prices.cards(self.db) if r['product_id']=='555555555')
        self.assertEqual((card['check_state'],card['card_kopecks'],card['name']),('done',19900,'Настоящее название нового конкурента'))
    def test_error_status_keeps_last_confirmed_price(self):
        placeholder='Ozon 307873918'
        prices.save_card(self.db,'SKU',URL,'competitor',placeholder,1)
        job=prices.queue_job(self.db,'Ручная проверка',product_ids={'307873918'},now=200)
        prices.claim(self.db,CLIENT,now=201)
        good=report(job,title='Подтверждённое название');good['run_id']='b'*32
        prices.finish_job(self.db,job,CLIENT,good,now=202)
        card=next(r for r in prices.cards(self.db) if r['product_id']=='307873918')
        self.assertEqual((card['check_state'],card['name'],card['card_kopecks']),('done','Подтверждённое название',44200))
        retry=prices.queue_job(self.db,'Ручная проверка',product_ids={'307873918'},now=300)
        self.assertNotEqual(retry,job)
        self.assertEqual(next(r for r in prices.cards(self.db) if r['product_id']=='307873918')['check_state'],'pending')
        prices.claim(self.db,CLIENT,now=301)
        bad=report(retry);bad['run_id']='c'*32;bad['rows'][0]['status']='wrong_product'
        self.assertTrue(prices.finish_job(self.db,retry,CLIENT,bad,now=302)['accepted'])
        card=next(r for r in prices.cards(self.db) if r['product_id']=='307873918')
        self.assertEqual(card['check_state'],'error')
        self.assertIn('другой товар',card['check_message'])
        self.assertEqual(card['card_kopecks'],44200)
        self.assertEqual(card['name'],'Подтверждённое название')
    def test_delete_last_mapping_clears_check_state_but_keeps_history(self):
        prices.import_manual(self.db,report('manual'))
        job=prices.queue_job(self.db,'Проверка',now=400);prices.claim(self.db,CLIENT,now=401)
        self.assertEqual(next(r for r in prices.cards(self.db) if r['product_id']=='307873918')['check_state'],'running')
        prices.finish_job(self.db,job,CLIENT,report(job),now=402)
        prices.delete_card(self.db,'SKU','307873918')
        self.assertFalse(prices.cards(self.db))
        self.assertEqual(len(prices.history(self.db,'307873918')),1)
        with self.db.read() as con:self.assertFalse(con.execute('SELECT 1 FROM browser_price_card_checks').fetchall())
    def test_transport_error_marks_running_card_as_error_with_reason(self):
        job=prices.queue_job(self.db,'Проверка',product_ids={'307873918'},now=500)
        prices.claim(self.db,CLIENT,now=501)
        prices.finish_job(self.db,job,CLIENT,error='Нет связи с Chrome',now=502)
        card=next(r for r in prices.cards(self.db) if r['product_id']=='307873918')
        self.assertEqual(card['check_state'],'error')
        self.assertIn('Нет связи с Chrome',card['check_message'])
        self.assertIsNone(card['card_kopecks'])
