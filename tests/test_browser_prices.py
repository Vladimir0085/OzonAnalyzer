import json
import sqlite3
import tempfile
import unittest
import urllib.request
import urllib.error
from pathlib import Path
from datetime import datetime

from ozon_app import browser_prices as prices
from ozon_app.browser_bridge import Bridge, pair
from ozon_app.database import Database
from ozon_app.demand_schedule import Plan, bind, write_json
from ozon_app.demand_worker import tick
from ozon_app.seller_prices import SellerCredentials
from ozon_app.seller_sync import OzonSyncResult
from ozon_app.service import AppService
from ozon_app.windows_schedule import command_id
from ozon_app.models import Product

URL='https://www.ozon.ru/product/fixture-307873918/'
CLIENT='c'*32
RUN='12345678-1234-1234-1234-123456789abc'


def report(job, *, region='Москва', number=True, value=442):
    start='2026-12-12T10:09:49.558Z'; checked='2026-12-12T10:09:58.977Z'; end='2026-12-12T10:10:29.567Z'
    return dict(schema_version=1,source='ozon-price-monitor',extension_version='0.7.0',marketplace='ozon',requested_region='Москва',run_id=RUN,oa_job_id=job,trigger='oa',started_at=start,finished_at=end,completed=True,processed_count=1,expected_count=1,rows=[dict(product_id='307873918',url=URL,requested_url=URL,read_at=checked,pickup_confirmed_at=checked,region=region,requested_region='Москва',region_status='pickup_confirmed',region_evidence='exact_pickup_address_and_number',region_probe={'point_number_verified':number},price_card=value,price_regular=491,price_status='verified_labels',status='ok',currency='RUB',usable_for_moscow_comparison=True,usable_card_price=True,usable_regular_price=True)])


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
    def test_invalid_url_or_number_not_accepted(self):
        with self.assertRaises(ValueError):prices.save_card(self.db,'SKU','https://ozon.ru.evil.invalid/product/307873918/','own','test',1)
        prices.import_manual(self.db, report('manual',number=False))
        self.assertFalse(prices.history(self.db,'307873918'))
    def test_uses_existing_schedule_and_not_api_retry(self):
        now=datetime(2026,12,12,8).timestamp();creds=SellerCredentials('101','test')
        profile=bind(Plan(background=False,minutes=180),'101',self.root,command_id(),now=now)
        write_json(self.home/'schedule.json',profile)
        calls=[]
        def refresh(*args,**kw):calls.append(1);return OzonSyncResult(errors=['API error'])
        def step(t):return tick(self.home,background=False,credentials=creds,service=self.service,clock=lambda:t,session='today',refresh=refresh)
        self.db.set_setting(prices.ENABLED,'1');step(now);job=prices.latest_job(self.db)
        self.assertIsNotNone(job);self.assertEqual(job['state'],'pending');prices.cancel_pending(self.db)
        step(now+300);self.assertEqual(prices.latest_job(self.db)['id'],job['id'])
        step(now+600);self.assertEqual(prices.latest_job(self.db)['id'],job['id']);self.assertGreaterEqual(len(calls),2)
    def test_authenticated_local_transport_against_real_http_server(self):
        token=pair(self.home,self.root);bridge=Bridge(self.home,lambda:self.root,port=0);bridge.ensure();self.addCleanup(bridge.close)
        port=bridge.server.server_port; job=prices.queue_job(self.db,'Проверка')
        def post(path, data, key=token):
            req=urllib.request.Request(f'http://127.0.0.1:{port}/v1/{path}',data=json.dumps(dict(client=CLIENT,**data)).encode(),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
            with urllib.request.urlopen(req,timeout=3) as resp:return json.load(resp)
        with self.assertRaises(urllib.error.HTTPError) as ex:post('claim',{},'wrong')
        self.assertEqual(ex.exception.code,401);self.assertEqual(prices.latest_job(self.db)['state'],'pending')
        self.assertTrue(post('ping',{})['ok']);self.assertEqual(post('claim',{})['job']['job_id'],job)
        self.assertTrue(post('finish',{'job_id':job,'report':report(job)})['accepted']);self.assertEqual(prices.latest_job(self.db)['state'],'done')
        self.assertIsNone(post('claim',{})['job'])
