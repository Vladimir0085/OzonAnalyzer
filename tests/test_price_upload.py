import tempfile
import unittest
from pathlib import Path

from ozon_app import browser_prices as bp
from ozon_app.models import Product
from ozon_app.price_ladder import load_overrides, save_override, clear_overrides, clear_uploaded_overrides
from ozon_app.price_upload import build_upload_plan, payload_for, send_price_changes, format_price
from ozon_app.seller_prices import SellerPriceError
from ozon_app.service import AppService


class PriceUploadTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.db=AppService(Path(tmp.name)/'s').db
        self.db.save_product(Product('A','Товар A'),source='t')
        self.db.save_product(Product('B','Товар B'),source='t')
        self.db.ceiling_price_history=lambda **kw:[dict(article='A',automatic_price=100.,manual_price=None),dict(article='B',automatic_price=110.,manual_price=None)]
        bp.save_card(self.db,'A','https://www.ozon.ru/product/test-101010101/','own','Наша A',1)

    def test_plan_only_changed_project_prices_and_warns_about_ladder_without_blocking(self):
        save_override(self.db,'A',90)
        save_override(self.db,'B',85)  # B ломает лестницу, но его карточка Ozon не привязана
        plan=build_upload_plan(self.db,None)
        self.assertEqual([(c.article,c.old_price,c.new_price) for c in plan.changes],[('A',100.,90.)])
        self.assertEqual(plan.changes[0].own_product_ids,('101010101',))
        self.assertEqual([a for a,_ in plan.skipped],['B'])
        self.assertTrue(plan.warnings)
        save_override(self.db,'A',100)
        self.assertEqual(build_upload_plan(self.db,None).changes,[])

    def test_payload_only_changes_price_keeps_old_min_actions_untouched(self):
        save_override(self.db,'A',123.456)
        change=build_upload_plan(self.db,None).changes[0]
        payload=payload_for([change])
        self.assertEqual(payload,{'prices':[{'offer_id':'A','price':'123.46','currency_code':'RUB'}]})
        self.assertEqual(set(payload['prices'][0]),{'offer_id','price','currency_code'})
        with self.assertRaises(ValueError): format_price(0)
        with self.assertRaises(ValueError): format_price(float('nan'))

    def test_send_reports_updated_failed_and_unreported_articles(self):
        save_override(self.db,'A',90)
        changes=build_upload_plan(self.db,None).changes
        class Client:
            def _post(self,path,payload):
                self.path=path; self.payload=payload
                return {'result':[{'offer_id':'A','updated':False,'errors':[{'code':'bad','message':'Недопустимая цена'}]}]}
        c=Client(); result=send_price_changes(c,changes)
        self.assertEqual(c.path,'/v1/product/import/prices')
        self.assertEqual(result.updated,[]); self.assertEqual(result.failed,[('A','Недопустимая цена')])
        class Good:
            def _post(self,path,payload): return {'result':[{'offer_id':'A','updated':True,'errors':[]}]}
        self.assertEqual(send_price_changes(Good(),changes).updated,['A'])
        class Denied:
            def _post(self,path,payload): raise SellerPriceError('Ozon отказал в доступе. Проверьте Client ID, ключ и права на чтение.')
        with self.assertRaises(SellerPriceError) as ctx: send_price_changes(Denied(),changes)
        self.assertIn('изменять цены',str(ctx.exception))

    def test_only_accepted_uploaded_price_is_cleared(self):
        save_override(self.db, 'A', 90)
        save_override(self.db, 'B', 85)
        cleared = clear_uploaded_overrides(self.db, {'A': 90.0})
        self.assertEqual(cleared, ['A'])
        self.assertEqual(load_overrides(self.db), {'B': 85.0})
        # A newer manual value must not be erased by an older accepted upload.
        save_override(self.db, 'B', 99)
        self.assertEqual(clear_uploaded_overrides(self.db, {'B': 85.0}), [])
        self.assertEqual(load_overrides(self.db), {'B': 99.0})
