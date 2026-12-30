import tempfile
import tkinter as tk
import unittest
import json
from pathlib import Path
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import patch

from ozon_app import browser_prices as prices
from ozon_app import wb_prices as wb
from ozon_app import competitor_prices_ui as competitor_ui
from ozon_app.competitor_prices_ui import (
    ALL_CATEGORIES,
    COMPETITOR_CATEGORY_SETTING,
    COMPETITOR_COLUMN_SPECS,
    COMPETITOR_COLUMNS_SETTING,
    CompetitorCardDialog,
    CompetitorPricesTab,
)
from ozon_app.overview_column_settings import default_column_preferences, normalize_column_preferences
from ozon_app.chrome_links import ChromeLinkError
from ozon_app.database import Database
from ozon_app.models import Product
from ozon_app.wb_prices_ui import WbPricesTab
from tests.test_browser_prices import CLIENT, report


class FakeBrowserPricesTab:
    def __init__(self, db):
        self.db = db
        self.requests = []

    def request(self, product_ids=None):
        job = prices.queue_job(self.db, 'Ручная проверка', product_ids=product_ids)
        self.requests.append((product_ids, job))
        return job


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


class CompetitorPricesUiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / 'store' / 'ozpriceanalyzer.sqlite3')
        self.db.save_products([Product(article='SKU', name='Горшок'), Product(article='SECOND', name='Горшок 2')], source='test')
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self._close_root)
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack()
        self.cost_catalog_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.cost_catalog_tab, text='Справочник цен')
        self.notebook.select(self.cost_catalog_tab)
        self.inner = ttk.Notebook(self.cost_catalog_tab)
        self.inner.pack()
        self.browser_prices_tab = FakeBrowserPricesTab(self.db)
        self.app = SimpleNamespace(db=self.db, notebook=self.notebook,
                                   cost_catalog_tab=self.cost_catalog_tab,
                                   browser_prices_tab=self.browser_prices_tab,
                                   colors={'negative': '#F1707B'})
        self.tab = CompetitorPricesTab(self.app, self.inner)
        self.inner.add(self.tab, text='Цены конкурентов')
        self.inner.select(self.tab)
        self.root.update_idletasks()
        self.tab.refresh(force=True)

    def _close_root(self):
        try:
            if hasattr(self, 'tab'):
                self.tab.destroy()
        except tk.TclError:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _select(self, iid):
        self.tab.tree.selection_set(iid)
        self.tab.tree.focus(iid)
        self.root.update()
        self.tab._sync_actions()

    def _open_add(self):
        self._select('own:SKU')
        self.assertEqual(str(self.tab.add_button['state']), 'normal')
        self.tab.add_button.invoke()
        self.assertIsInstance(self.tab._dialog, CompetitorCardDialog)
        return self.tab._dialog

    def test_ozon_action_panel_has_same_context_controls_as_wb(self):
        prices.save_card(self.db, 'SKU', 'https://www.ozon.ru/product/direct-666666666/', 'competitor', 'Прямой Ozon', 1)
        self.tab.platform.set('Ozon')
        self.tab.refresh(force=True)
        self._select('own:SKU')
        self.assertEqual(self.tab.ozon_actions.winfo_manager(), 'pack')
        self.assertEqual(self.tab.ozon_history_button.winfo_manager(), 'pack')
        self.assertEqual(str(self.tab.ozon_history_button['text']), 'История…')
        self.assertEqual(str(self.tab.ozon_selected_button['text']), 'Обновить выбранного конкурента')
        self.assertEqual(str(self.tab.ozon_selected_button['state']), 'disabled')
        self.assertEqual(str(self.tab.ozon_all_button['state']), 'normal')
        self._select('card:SKU:666666666')
        self.assertEqual(str(self.tab.ozon_selected_button['state']), 'normal')
        self.assertEqual(str(self.tab.ozon_history_button['state']), 'normal')
        self.tab.ozon_selected_button.invoke()
        self.assertEqual(self.browser_prices_tab.requests[-1][0], {'666666666'})
        self.assertIsNotNone(self.browser_prices_tab.requests[-1][1])
        self.assertEqual(str(self.tab.ozon_all_button["state"]), "disabled")
        self.assertEqual(str(self.tab.stop_button["state"]), "normal")
        self.tab.stop_button.invoke()
        self.assertEqual(prices.latest_job(self.db)["state"], "cancelled")
        self.tab.ozon_all_button.invoke()
        self.assertIsNone(self.browser_prices_tab.requests[-1][0])
        self.tab.platform.set('WB')
        self.tab.refresh(force=True)
        self.assertEqual(self.tab.ozon_actions.winfo_manager(), '')

    def test_one_competitor_button_uses_ozon_form_and_detects_wb_by_url(self):
        wb_url = 'https://www.wildberries.ru/catalog/385380960/detail.aspx'
        self.wb_helper = WbPricesTab(
            self.app, self.tab, selected_callback=self.tab._selected_wb,
            on_refresh=lambda: self.tab.refresh(force=True),
        )
        self.tab.attach_wb(self.wb_helper)
        self.root.update()
        self.assertFalse(hasattr(self.tab, 'add_wb_button'))
        self._select('own:SKU')
        for platform in ('Все конкуренты', 'Ozon', 'WB'):
            self.tab.platform.set(platform)
            self.tab.refresh(force=True)
            self._select('own:SKU')
            self.assertEqual(str(self.tab.add_button['text']), 'Добавить конкурента к выбранному товару')
            self.assertEqual(len([b for b in self.tab.add_button.master.winfo_children()
                                  if isinstance(b, ttk.Button) and 'Добавить' in str(b['text'])
                                  and 'конкурента' in str(b['text'])]), 1)

        # The same Ozon competitor dialog accepts a Wildberries URL.
        self.tab.platform.set('WB')
        self.tab.refresh(force=True)
        self._select('own:SKU')
        self.tab.add_button.invoke()
        dialog = self.tab._dialog
        self.assertIsInstance(dialog, CompetitorCardDialog)
        self.assertEqual(dialog.title(), 'Добавить конкурента')
        self.assertEqual(str(dialog.role_var.get()), 'Конкурент')
        dialog.link_var.set(wb_url)
        dialog.pack_var.set('3')
        with patch.object(self.wb_helper, '_start_check') as wb_start:
            dialog.submit_button.invoke()
        self.root.update()
        self.assertFalse(dialog.winfo_exists())
        saved = wb.cards(self.db)
        self.assertEqual(len(saved), 1)
        self.assertEqual(tuple(saved[0][key] for key in ('article', 'nm_id', 'url', 'name', 'pack_qty')),
                         ('SKU', '385380960', wb_url, 'WB 385380960', 3))
        self.assertFalse(prices.cards(self.db))
        self.assertFalse(self.browser_prices_tab.requests)
        wb_start.assert_called_once()
        self.assertEqual([row['nm_id'] for row in wb_start.call_args.args[0]], ['385380960'])
        wb_iid = 'wb:SKU:385380960'
        self.assertTrue(self.tab.tree.exists(wb_iid))
        self.assertEqual(self.tab.tree.parent(wb_iid), 'own:SKU')
        self.assertEqual(self.tab.tree.set(wb_iid, 'role'), 'WB')

        # The same button under the Ozon filter also adds Ozon exactly as before.
        self.tab.platform.set('Ozon')
        self.tab.refresh(force=True)
        self._select('own:SKU')
        self.tab.add_button.invoke()
        ozon_dialog = self.tab._dialog
        self.assertIsInstance(ozon_dialog, CompetitorCardDialog)
        ozon_dialog.link_var.set('https://www.ozon.ru/product/detected-ozon-555555555/')
        ozon_dialog.name_var.set('Ozon по ссылке')
        ozon_dialog.submit_button.invoke()
        self.root.update()
        self.assertFalse(ozon_dialog.winfo_exists())
        self.assertEqual(len(prices.cards(self.db)), 1)
        self.assertEqual(self.browser_prices_tab.requests[-1][0], {'555555555'})

    def test_wb_add_and_check_starts_check_but_manual_add_does_not(self):
        self.wb_helper = WbPricesTab(
            self.app, self.tab, selected_callback=self.tab._selected_wb,
            on_refresh=lambda: self.tab.refresh(force=True),
        )
        self.tab.attach_wb(self.wb_helper)
        self.root.update()
        with patch.object(self.wb_helper, '_start_check') as wb_start:
            dialog = self._open_add()
            dialog.link_var.set('https://www.wildberries.ru/catalog/383485854/detail.aspx')
            dialog.name_var.set('Новый WB-конкурент')
            dialog.submit_button.invoke()
            self.root.update()
            wb_start.assert_called_once()
            rows = wb_start.call_args.args[0]
            self.assertEqual([(row['article'], str(row['nm_id']), row['name']) for row in rows],
                             [('SKU', '383485854', 'Новый WB-конкурент')])
            self.assertEqual(self.tab.tree.selection(), ('wb:SKU:383485854',))
            self.assertFalse(self.browser_prices_tab.requests)

            self._select('own:SKU')
            manual = self._open_add()
            manual.link_var.set('https://www.wildberries.ru/catalog/383485999/detail.aspx')
            manual.manual_button.invoke()
            self.root.update()
            wb_start.assert_called_once()  # добавление без проверки не запускает сбор
            self.assertEqual(len(wb.cards(self.db)), 2)

    def test_wb_observed_name_fills_only_placeholder_not_custom_name(self):
        wb.save_card(self.db, 'SKU', 'https://www.wildberries.ru/catalog/383485854/detail.aspx', '', 1)
        self.assertEqual(wb.cards(self.db)[0]['name'], 'WB 383485854')
        self.assertEqual(wb.fill_placeholder_name(self.db, '383485854', 'GrowerGreen · горшок 15 л'), 1)
        self.assertEqual(wb.cards(self.db)[0]['name'], 'GrowerGreen · горшок 15 л')
        # Ручное/пользовательское имя не перезаписывается результатом проверки.
        self.assertEqual(wb.fill_placeholder_name(self.db, '383485854', 'Другое название'), 0)
        self.assertEqual(wb.cards(self.db)[0]['name'], 'GrowerGreen · горшок 15 л')

    def test_wb_multipacks_are_collapsed_when_single_exists_and_checkbox_includes_them(self):
        from datetime import datetime
        wb.save_card(self.db, 'SKU', 'https://www.wildberries.ru/catalog/111111119/detail.aspx', 'Одиночный WB', 1)
        wb.save_card(self.db, 'SKU', 'https://www.wildberries.ru/catalog/222222229/detail.aspx', 'Набор WB', 2)
        now = datetime.now().astimezone().isoformat(timespec='seconds')
        wb.record_price(self.db, '111111119', 30000, checked_at=now)
        wb.record_price(self.db, '222222229', 45000, checked_at=now)
        self.wb_helper = WbPricesTab(
            self.app, self.tab, selected_callback=self.tab._selected_wb,
            on_refresh=lambda: self.tab.refresh(force=True),
        )
        self.tab.attach_wb(self.wb_helper)
        self.tab.platform.set('WB')
        self.tab.refresh(force=True)
        self.root.update()
        hidden = 'wb:SKU:222222229'
        visible = 'wb:SKU:111111119'
        self.assertEqual(self.tab.tree.parent(hidden), 'hidden:wb:SKU')
        self.assertEqual(self.tab.tree.parent(visible), 'own:SKU')
        self.assertEqual(self.tab.tree.item('hidden:wb:SKU', 'text'), 'WB · скрытые наборы — 1')
        self.assertEqual(self.tab.tree.set(hidden, 'report'), '☐')
        self.assertEqual(self.tab.tree.set(visible, 'report'), '☑')
        self.assertEqual(self.tab.tree.set('own:SKU', 'state'), 'WB-конкурентов: 1 · скрыто наборов: 1')
        self.assertTrue(self.tab._toggle_report(hidden))
        self.root.update()
        self.assertEqual(self.tab.tree.parent(hidden), 'own:SKU')
        self.assertEqual(self.tab.tree.set(hidden, 'report'), '☑')
        self.assertIn('в отчёт вручную', self.tab.tree.set(hidden, 'state'))
        self.assertIn('manual_report', self.tab.tree.item(hidden, 'tags'))
        self.assertEqual(self.tab.tree.set('own:SKU', 'state'), 'WB-конкурентов: 2')
        self.assertTrue(self.tab._toggle_report(hidden))
        self.root.update()
        self.assertEqual(self.tab.tree.parent(hidden), 'hidden:wb:SKU')
        self.assertEqual(self.tab.tree.set(hidden, 'report'), '☐')
        self.assertEqual(self.tab.tree.set('own:SKU', 'state'), 'WB-конкурентов: 1 · скрыто наборов: 1')

    def test_stop_enabled_after_ozon_in_background_wb_and_during_handoff(self):
        import time
        import json
        from unittest.mock import patch
        from ozon_app.competitor_stop import ACTIVE_WB, MARK, stopped_through
        prices.save_card(self.db, 'SKU', 'https://www.ozon.ru/product/direct-666666666/', 'competitor', 'Ozon', 1)
        job = prices.queue_job(self.db, "По расписанию")
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET state='done', updated=? WHERE id=?", (time.time(),job))
        self.tab.refresh(force=True)
        self.assertEqual(str(self.tab.stop_button["state"]), "normal")
        self.db.set_setting(ACTIVE_WB,job)
        stage = dict(job_id=job, state="running", saved=7, total=86, heartbeat=time.time())
        self.db.set_setting(MARK+job,json.dumps(stage))
        self.tab.refresh()
        self.assertEqual(str(self.tab.stop_button["state"]), "normal")
        self.assertIn("7 из 86",self.tab.status.get())
        with patch("threading.Thread"):
            self.tab.stop_button.invoke()
        with self.db.read() as con:
            self.assertGreaterEqual(stopped_through(con), prices.latest_job(self.db)["created"])
        self.assertEqual(str(self.tab.stop_button["state"]), "disabled")
        self.db.set_setting(ACTIVE_WB,"")
        self.tab.refresh()
        self.assertEqual(str(self.tab.check_button["state"]), "normal")
        self.assertEqual(str(self.tab.stop_button["state"]), "disabled")

    def test_platform_filter_keeps_ozon_and_shows_wb_in_the_same_tree(self):
        from datetime import datetime

        own_url = 'https://www.ozon.ru/product/our-gorshok-111111111/'
        ozon_url = 'https://www.ozon.ru/product/analog-123456789/'
        wb_url = 'https://www.wildberries.ru/catalog/987654321/detail.aspx'
        prices.save_card(self.db, 'SKU', own_url, 'own', 'Наш горшок', 1)
        self._observe('111111111', own_url, 300, 'Наш горшок', 'd' * 32)
        prices.save_card(self.db, 'SKU', ozon_url, 'competitor', 'Ozon аналог', 2)
        wb.save_card(self.db, 'SKU', wb_url, 'WB аналог', 3)
        wb.record_price(self.db, '987654321', 45000, regular_kopecks=48000,
                        checked_at=datetime.now().astimezone().isoformat(timespec='seconds'))
        self.wb_helper = WbPricesTab(
            self.app, self.tab, selected_callback=self.tab._selected_wb,
            on_refresh=lambda: self.tab.refresh(force=True),
        )
        self.tab.attach_wb(self.wb_helper)
        self.tab.refresh(force=True)
        ozon_iid = 'card:SKU:123456789'
        wb_iid = 'wb:SKU:987654321'
        self.assertTrue(self.tab.tree.exists(ozon_iid))
        self.assertTrue(self.tab.tree.exists(wb_iid))
        self.assertEqual(self.tab.tree.parent(wb_iid), 'own:SKU')
        self.assertEqual((self.tab.tree.set(wb_iid, 'card'), self.tab.tree.set(wb_iid, 'regular')),
                         ('450,00 ₽', '480,00 ₽'))
        self.assertEqual(self.tab.tree.set(wb_iid, 'unit_card'), '150,00 ₽')

        self.tab.platform.set('Ozon')
        self.tab.refresh(force=True)
        self.assertTrue(self.tab.tree.exists(ozon_iid))
        self.assertFalse(self.tab.tree.exists(wb_iid))
        self.assertEqual(self.tab.tree.heading('ozon')['text'], 'Ozon ID')
        self.assertEqual(self.tab.tree.set('own:SKU', 'card'), '300,00 ₽')

        self.tab.platform.set('WB')
        self.tab.refresh(force=True)
        self.assertFalse(self.tab.tree.exists(ozon_iid))
        self.assertTrue(self.tab.tree.exists(wb_iid))
        self.assertEqual(self.tab.tree.heading('ozon')['text'], 'WB ID')
        self.assertEqual(self.tab.tree.set('own:SKU', 'card'), '—')
        self.assertEqual(self.tab.tree.set('own:SKU', 'link'), '')
        self.assertEqual(self.tab.tree.set('own:SKU', 'state'), 'WB-конкурентов: 1')
        self.tab.search.set('WB аналог')
        self.assertTrue(self.tab.tree.exists(wb_iid))
        self.tab.search.set('нет совпадений')
        self.assertTrue(self.tab.tree.exists('empty:filter'))
        self.tab.search.set('')

        self._select(wb_iid)
        with patch.object(self.wb_helper, 'edit') as edit, patch.object(self.wb_helper, 'delete') as delete, \
                patch.object(competitor_ui, 'open_in_chrome') as open_ozon, \
                patch.object(competitor_ui, 'open_wb_card_in_chrome') as open_wb:
            self.tab.edit_button.invoke()
            self.tab.delete_button.invoke()
            self.tab.open_button.invoke()
        edit.assert_called_once()
        delete.assert_called_once()
        open_ozon.assert_not_called()
        open_wb.assert_called_once_with(wb_url)
        # Двойной щелчок по строке WB тоже идёт через WB-валидатор, а не Ozon.
        with patch.object(competitor_ui, 'open_wb_card_in_chrome') as open_wb:
            with patch.object(self.tab.tree, 'identify_region', return_value='tree'), \
                    patch.object(self.tab.tree, 'identify_element', return_value='text'), \
                    patch.object(self.tab.tree, 'identify_row', return_value=wb_iid):
                self.assertEqual(self.tab._double_click(SimpleNamespace(x=300, y=10)), 'break')
            open_wb.assert_called_once_with(wb_url)

    def test_add_by_link_fetches_price_then_edit_and_delete(self):
        dialog = self._open_add()
        dialog.link_var.set('https://www.ozon.ru/product/new-fabric-pot-123456789/?at=tracking')
        dialog.pack_var.set('3')
        dialog.submit_button.invoke()
        self.assertFalse(dialog.winfo_exists())
        self.assertEqual(len(self.browser_prices_tab.requests), 1)
        requested, job = self.browser_prices_tab.requests[0]
        self.assertEqual(requested, {'123456789'})
        self.assertIsNotNone(job)
        iid = 'card:SKU:123456789'
        card = next(r for r in prices.cards(self.db) if r['product_id'] == '123456789')
        self.assertEqual((card['article'], card['role'], card['pack_qty'], card['name']),
                         ('SKU', 'competitor', 3, 'Ozon 123456789'))
        self.assertEqual(self.tab.tree.set(iid, 'state'), 'Ожидает проверки в Chrome')
        self.assertEqual(self.tab.tree.set(iid, 'card'), '—')
        task = prices.claim(self.db, CLIENT)
        self.assertEqual(task['job_id'], job)
        url = 'https://www.ozon.ru/product/new-fabric-pot-123456789/'
        data = report(job, product_id='123456789', url=url, value=250,
                      title='Тканевый горшок нового конкурента')
        prices.finish_job(self.db, job, CLIENT, data)
        self.tab.refresh(force=True)
        self.assertEqual(self.tab.tree.set(iid, 'state'), 'Цена подтверждена')
        self.assertEqual(self.tab.tree.item(iid, 'text'), 'Тканевый горшок нового конкурента')
        self.assertEqual(self.tab.tree.set(iid, 'card'), '250,00 ₽')
        self.assertEqual(self.tab.tree.set(iid, 'regular'), '491,00 ₽')

        # Edit name and pack quantity: no unnecessary new network check.
        self._select(iid)
        self.tab.edit_button.invoke()
        edit = self.tab._dialog
        self.assertEqual(edit.link_var.get(), url)
        self.assertEqual(edit.pack_var.get(), '3')
        edit.name_var.set('Мой конкурент')
        edit.pack_var.set('2')
        edit.submit_button.invoke()
        self.assertEqual(len(self.browser_prices_tab.requests), 1)
        card = next(r for r in prices.cards(self.db) if r['product_id'] == '123456789')
        self.assertEqual((card['name'], card['pack_qty'], card['check_state']),
                         ('Мой конкурент', 2, 'done'))
        self.assertEqual(self.tab.tree.set(iid, 'unit_card'), '125,00 ₽')

        # Delete mapping, but keep collected history.
        self._select(iid)
        with patch('ozon_app.competitor_prices_ui.messagebox.askyesno', return_value=True):
            self.tab.delete_button.invoke()
        self.assertFalse(self.tab.tree.exists(iid))
        self.assertFalse(prices.cards(self.db))
        self.assertEqual(len(prices.history(self.db, '123456789')), 1)

    def test_manual_add_without_check_and_invalid_and_duplicate_links(self):
        dialog = self._open_add()
        dialog.link_var.set('https://example.com/product/123456789/')
        dialog.submit_button.invoke()
        self.assertTrue(dialog.winfo_exists())
        self.assertIn('Ozon', dialog.error.get())
        self.assertFalse(prices.cards(self.db))
        self.assertFalse(self.browser_prices_tab.requests)
        # WB is detected automatically by the same Ozon-style form.
        dialog.link_var.set('https://www.wildberries.ru/catalog/385380960/detail.aspx')
        dialog.pack_var.set('3')
        dialog.submit_button.invoke()
        self.assertFalse(dialog.winfo_exists())
        self.assertFalse(prices.cards(self.db))
        self.assertFalse(self.browser_prices_tab.requests)
        saved_wb = wb.cards(self.db)
        self.assertEqual(len(saved_wb), 1)
        self.assertEqual((saved_wb[0]['article'], saved_wb[0]['nm_id'], saved_wb[0]['pack_qty']),
                         ('SKU', '385380960', 3))
        self.assertTrue(self.tab.tree.exists('wb:SKU:385380960'))

        self._select('own:SKU')
        self.tab.add_button.invoke()
        dialog = self.tab._dialog
        dialog.link_var.set('https://www.ozon.ru/product/manual-competitor-444444444/')
        dialog.name_var.set('Ручной конкурент')
        dialog.pack_var.set('2')
        dialog.manual_button.invoke()
        self.assertFalse(dialog.winfo_exists())
        self.assertFalse(self.browser_prices_tab.requests)
        iid = 'card:SKU:444444444'
        self.assertEqual(self.tab.tree.set(iid, 'state'), 'Проверить цену')
        card = next(r for r in prices.cards(self.db) if r['product_id'] == '444444444')
        self.assertEqual((card['name'], card['pack_qty'], card['check_state']),
                         ('Ручной конкурент', 2, None))

        # Adding the same competitor again must not silently replace it.
        self._select('own:SKU')
        self.tab.add_button.invoke()
        duplicate = self.tab._dialog
        duplicate.link_var.set('https://www.ozon.ru/product/manual-competitor-444444444/')
        duplicate.submit_button.invoke()
        self.assertTrue(duplicate.winfo_exists())
        self.assertIn('уже добавлен', duplicate.error.get())
        duplicate.destroy()

    def test_edit_url_moves_only_mapping_and_queues_new_card(self):
        old_url = 'https://www.ozon.ru/product/old-card-123456789/'
        prices.save_card(self.db, 'SKU', old_url, 'competitor', 'Старый конкурент', 1)
        job = prices.queue_job(self.db, 'Проверка', product_ids={'123456789'})
        prices.claim(self.db, CLIENT)
        prices.finish_job(self.db, job, CLIENT, report(job, product_id='123456789', url=old_url))
        self.tab.refresh(force=True)
        self._select('card:SKU:123456789')
        self.tab.edit_button.invoke()
        edit = self.tab._dialog
        edit.link_var.set('https://www.ozon.ru/product/replacement-555555555/')
        edit.name_var.set('Новый конкурент')
        edit.submit_button.invoke()
        self.assertEqual(self.browser_prices_tab.requests[-1][0], {'555555555'})
        rows = {r['product_id']: r for r in prices.cards(self.db)}
        self.assertEqual(set(rows), {'555555555'})
        self.assertEqual((rows['555555555']['name'], rows['555555555']['check_state'], rows['555555555']['card_kopecks']),
                         ('Новый конкурент', 'pending', None))
        self.assertEqual(len(prices.history(self.db, '123456789')), 1)

    def test_actions_require_proper_selected_row(self):
        self.assertEqual(str(self.tab.add_button['state']), 'disabled')
        self.assertEqual(str(self.tab.edit_button['state']), 'disabled')
        self.assertEqual(str(self.tab.delete_button['state']), 'disabled')
        self._select('missing:SECOND')
        self.assertEqual(str(self.tab.add_button['state']), 'disabled')
        self._select('own:SECOND')
        self.assertEqual(str(self.tab.add_button['state']), 'normal')
        self.assertEqual(str(self.tab.edit_button['state']), 'disabled')

    def test_column_settings_reorder_hide_persist_and_reset(self):
        defaults = tuple(column_id for column_id, _heading, _width in COMPETITOR_COLUMN_SPECS)
        self.assertEqual(tuple(self.tab.tree['displaycolumns']), defaults)
        captured = {}

        def drive(action):
            def run():
                dialog = self.tab._column_dialog
                try:
                    action(dialog)
                    if dialog.winfo_exists():
                        dialog._save()
                    captured['done'] = True
                except BaseException as error:
                    captured['error'] = error
                    try:
                        dialog.destroy()
                    except tk.TclError:
                        pass
            self.root.after(80, run)
            self.tab.columns_button.invoke()
            if 'error' in captured:
                raise captured['error']
            self.assertTrue(captured.get('done'))

        def customize(dialog):
            dialog.tree.selection_set('ozon')
            dialog.tree.focus('ozon')
            dialog._toggle_selected()
            dialog.tree.selection_set('checked')
            dialog.tree.focus('checked')
            dialog._move(-1)
            dialog._move(-1)
            dialog._move(-1)

        drive(customize)
        expected = ('article', 'category', 'role', 'state', 'report', 'qty', 'link', 'card', 'checked',
                    'regular', 'unit_card', 'unit_regular')
        self.assertEqual(tuple(self.tab.tree['displaycolumns']), expected)
        saved = json.loads(self.db.get_setting(COMPETITOR_COLUMNS_SETTING, ''))
        self.assertEqual([c['id'] for c in saved['columns'] if c['visible']], list(expected))
        self.assertIn({'id': 'ozon', 'visible': False}, saved['columns'])

        # Recreate the tab (same as app restart): saved order and visibility apply.
        self.tab.destroy()
        self.tab = CompetitorPricesTab(self.app, self.inner)
        self.inner.add(self.tab, text='Цены конкурентов')
        self.inner.select(self.tab)
        self.root.update_idletasks()
        self.tab.refresh(force=True)
        self.assertEqual(tuple(self.tab.tree['displaycolumns']), expected)
        self.assertEqual(str(self.tab.columns_button['text']), 'Настроить столбцы…')

        # "Сбросить по умолчанию" restores all 13 columns and original order.
        drive(lambda dialog: dialog._reset_defaults())
        self.assertEqual(tuple(self.tab.tree['displaycolumns']), defaults)
        reset = json.loads(self.db.get_setting(COMPETITOR_COLUMNS_SETTING, ''))
        self.assertTrue(all(item['visible'] for item in reset['columns']))
        self.assertEqual([item['id'] for item in reset['columns']], list(defaults))

    def _observe(self, pid, url, value, title, run):
        data = report('manual', product_id=pid, url=url, value=value, title=title)
        data['run_id'] = run
        prices.import_manual(self.db, data)

    def test_our_card_and_prices_are_in_the_own_product_row_not_competitor(self):
        own_url = 'https://www.ozon.ru/product/nash-gorshok-111111111/'
        other_url = 'https://www.ozon.ru/product/chuzhoy-gorshok-222222222/'
        prices.save_card(self.db, 'SKU', own_url, 'own', 'Наш горшок', 1)
        prices.save_card(self.db, 'SKU', other_url, 'competitor', 'Конкурент', 2)
        self.tab.refresh(force=True)
        self.assertEqual(self.tab.tree.set('own:SKU', 'role'), 'Наш товар')
        self.assertEqual(self.tab.tree.set('own:SKU', 'ozon'), '111111111')
        self.assertEqual(self.tab.tree.set('own:SKU', 'qty'), '1')
        self.assertEqual(self.tab.tree.set('own:SKU', 'link'), own_url)
        self.assertEqual(self.tab.tree.set('own:SKU', 'card'), '—')
        self.assertIn('Наша цена: проверить цену', self.tab.tree.set('own:SKU', 'state'))

        self._observe('111111111', own_url, 777, 'Наш большой горшок', 'a' * 32)
        self._observe('222222222', other_url, 555, 'Чужой горшок', 'b' * 32)
        self.tab.refresh(force=True)
        self.assertEqual(self.tab.tree.set('own:SKU', 'card'), '777,00 ₽')
        self.assertEqual(self.tab.tree.set('own:SKU', 'regular'), '491,00 ₽')
        self.assertEqual(self.tab.tree.set('own:SKU', 'unit_card'), '777,00 ₽')
        self.assertTrue(self.tab.tree.set('own:SKU', 'checked'))
        state = self.tab.tree.set('own:SKU', 'state')
        self.assertIn('Наша цена: цена подтверждена', state)
        self.assertIn('конкурентов: 1', state)
        self.assertEqual(self.tab.tree.set('card:SKU:222222222', 'role'), 'Конкурент')
        self.assertEqual(self.tab.tree.set('card:SKU:222222222', 'card'), '555,00 ₽')
        self.assertEqual(self.tab.tree.set('card:SKU:222222222', 'unit_card'), '277,50 ₽')
        self._select('own:SKU')
        self.assertEqual(str(self.tab.edit_button['state']), 'normal')
        self.assertEqual(str(self.tab.edit_button['text']), 'Изменить нашу карточку')
        self.assertEqual(str(self.tab.open_button['text']), 'Открыть нашу ссылку')
        self.assertEqual(str(self.tab.add_button['state']), 'normal')
        self.assertEqual(str(self.tab.add_own_button['state']), 'normal')

    def test_add_our_card_by_link_targeted_check_and_manual_edit_from_parent(self):
        self._select('own:SKU')
        self.assertEqual(str(self.tab.add_own_button['state']), 'normal')
        self.tab.add_own_button.invoke()
        dialog = self.tab._dialog
        self.assertIsInstance(dialog, CompetitorCardDialog)
        self.assertEqual(dialog.role_var.get(), 'Наш товар')
        self.assertIn('нашу карточку', dialog.title())
        self.assertEqual(str(self.tab.add_button['text']), 'Добавить конкурента к выбранному товару')
        url = 'https://www.ozon.ru/product/nasha-novaya-333333333/'
        dialog.link_var.set(url)
        dialog.submit_button.invoke()
        self.assertFalse(dialog.winfo_exists())
        requested, job = self.browser_prices_tab.requests[-1]
        self.assertEqual(requested, {'333333333'})
        self.assertIsNotNone(job)
        card = next(r for r in prices.cards(self.db) if r['product_id'] == '333333333')
        self.assertEqual((card['article'], card['role'], card['name'], card['pack_qty']),
                         ('SKU', 'own', 'Ozon 333333333', 1))
        # Одна наша карточка показывается прямо в родительской строке.
        self.assertEqual(self.tab.tree.set('own:SKU', 'ozon'), '333333333')
        self.assertEqual(self.tab.tree.set('own:SKU', 'link'), url)
        self.assertFalse(self.tab.tree.exists('card:SKU:333333333'))
        self.assertIn('Наша цена: ожидает проверки в Chrome', self.tab.tree.set('own:SKU', 'state'))
        prices.claim(self.db, CLIENT)
        prices.finish_job(self.db, job, CLIENT, report(job, product_id='333333333', url=url,
                                                        value=640, title='Наша карточка Ozon'))
        self.tab.refresh(force=True)
        self.assertEqual(self.tab.tree.set('own:SKU', 'card'), '640,00 ₽')
        self.assertEqual(self.tab.tree.set('own:SKU', 'state').split(' · ')[0],
                         'Наша цена: цена подтверждена')

        # Редактируем нашу карточку из родительской строки: имя и упаковка.
        self._select('own:SKU')
        self.tab.edit_button.invoke()
        edit = self.tab._dialog
        self.assertEqual(edit.role_var.get(), 'Наш товар')
        self.assertEqual(edit.link_var.get(), url)
        edit.name_var.set('Наш товар · основная карточка')
        edit.pack_var.set('2')
        edit.submit_button.invoke()
        self.assertEqual(len(self.browser_prices_tab.requests), 1)
        card = next(r for r in prices.cards(self.db) if r['product_id'] == '333333333')
        self.assertEqual((card['name'], card['pack_qty'], card['role']),
                         ('Наш товар · основная карточка', 2, 'own'))
        self.assertEqual(self.tab.tree.set('own:SKU', 'unit_card'), '320,00 ₽')

        # Удаление из строки нашего товара: история цены остаётся.
        self._select('own:SKU')
        with patch('ozon_app.competitor_prices_ui.messagebox.askyesno', return_value=True) as ask:
            self.tab.delete_button.invoke()
        self.assertIn('нашу карточку', ask.call_args.args[1])
        self.assertFalse(prices.cards(self.db))
        self.assertIn('Наша цена не настроена', self.tab.tree.set('own:SKU', 'state'))
        self.assertEqual(len(prices.history(self.db, '333333333')), 1)

    def test_multiple_our_cards_are_shown_separately_and_searchable_by_our_id(self):
        first_url = 'https://www.ozon.ru/product/own-first-444444444/'
        second_url = 'https://www.ozon.ru/product/own-second-555555555/'
        prices.save_card(self.db, 'SKU', first_url, 'own', 'Горшок основной', 1)
        prices.save_card(self.db, 'SKU', second_url, 'own', 'Набор наших горшков', 3)
        self.tab.refresh(force=True)
        self.assertEqual(self.tab.tree.set('own:SKU', 'link'), first_url)
        self.assertEqual(self.tab.tree.set('own:SKU', 'ozon'), '444444444')
        child = 'card:SKU:555555555'
        self.assertTrue(self.tab.tree.exists(child))
        self.assertEqual(self.tab.tree.set(child, 'role'), 'Наш товар')
        self.assertEqual(self.tab.tree.set(child, 'link'), second_url)
        self._observe('444444444', first_url, 100, 'Первая наша', 'c' * 32)
        self._observe('555555555', second_url, 300, 'Вторая наша', 'd' * 32)
        self.tab.refresh(force=True)
        self.assertEqual(self.tab.tree.set('own:SKU', 'card'), '100,00 ₽')
        self.assertEqual(self.tab.tree.set(child, 'card'), '300,00 ₽')
        self.assertEqual(self.tab.tree.set(child, 'unit_card'), '100,00 ₽')
        self.tab.search.set('555555555')
        self.root.update()
        self.assertTrue(self.tab.tree.exists('own:SKU'))
        self.assertTrue(self.tab.tree.exists(child))

    def test_new_dialog_can_switch_an_added_card_to_our_role(self):
        dialog = self._open_add()
        self.assertEqual(dialog.role_var.get(), 'Конкурент')
        dialog.role_var.set('Наш товар')
        dialog.role_box.event_generate('<<ComboboxSelected>>')
        self.root.update()
        self.assertIn('нашу карточку', dialog.title())
        url = 'https://www.ozon.ru/product/switched-role-666666666/'
        dialog.link_var.set(url)
        dialog.name_var.set('Наша переключённая')
        dialog.manual_button.invoke()
        card = next(r for r in prices.cards(self.db) if r['product_id'] == '666666666')
        self.assertEqual(card['role'], 'own')
        self.assertEqual(self.tab.tree.set('own:SKU', 'ozon'), '666666666')
        self.assertEqual(self.tab.tree.set('own:SKU', 'state').split(' · ')[0],
                         'Наша цена: проверить цену')
        self.assertEqual(len(self.browser_prices_tab.requests), 0)

    def _choose_category(self, value):
        self.tab.category.set(value)
        self.tab.category_box.event_generate('<<ComboboxSelected>>')
        self.root.update()

    def test_category_filter_combines_with_search_and_keeps_children_together(self):
        self.db.save_products([
            Product(article='SKU', name='Горшок', category='Горшок без ручек'),
            Product(article='SECOND', name='Горшок 2', category='Горшок с ручками'),
        ], source='test')
        prices.save_card(self.db, 'SKU', 'https://www.ozon.ru/product/our-filter-111111111/', 'own', 'Наш горшок', 1)
        prices.save_card(self.db, 'SKU', 'https://www.ozon.ru/product/competitor-filter-222222222/', 'competitor', 'Конкурент', 1)
        self.tab.refresh(force=True)
        self.root.update()
        self.assertEqual(tuple(self.tab.category_box.cget('values')),
                         (ALL_CATEGORIES, 'Горшок без ручек', 'Горшок с ручками'))
        self.assertEqual(self.tab.category.get(), ALL_CATEGORIES)
        self.assertTrue(self.tab.tree.exists('own:SKU'))
        self.assertTrue(self.tab.tree.exists('card:SKU:222222222'))
        self.assertTrue(self.tab.tree.exists('own:SECOND'))

        self._choose_category('Горшок без ручек')
        self.assertEqual(self.db.get_setting(COMPETITOR_CATEGORY_SETTING, ''), 'Горшок без ручек')
        self.assertTrue(self.tab.tree.exists('own:SKU'))
        self.assertTrue(self.tab.tree.exists('card:SKU:222222222'))
        self.assertFalse(self.tab.tree.exists('own:SECOND'))
        self.assertTrue(self.tab.status.get().startswith('Показано товаров: 1 из 2'))

        # Поиск работает внутри категории: «Горшок 2» есть только у SECOND,
        # который сейчас скрыт категорией, поэтому результат пустой и понятный.
        self.tab.search.set('Горшок 2')
        self.root.update()
        self.assertFalse(self.tab.tree.exists('own:SKU'))
        self.assertFalse(self.tab.tree.exists('card:SKU:222222222'))
        self.assertTrue(self.tab.tree.exists('empty:filter'))
        self.assertIn('Ничего не найдено', self.tab.tree.item('empty:filter', 'text'))
        self.assertEqual(self.tab.rows['empty:filter']['kind'], 'empty')
        self.assertEqual(str(self.tab.add_button['state']), 'disabled')
        self.assertTrue(self.tab.status.get().startswith('Показано товаров: 0 из 2'))

        self.tab.search.set('SKU')
        self.root.update()
        self.assertTrue(self.tab.tree.exists('own:SKU'))
        self.assertTrue(self.tab.tree.exists('card:SKU:222222222'))

        self.tab.search.set('')
        self.root.update()
        self._choose_category(ALL_CATEGORIES)
        self.assertTrue(self.tab.tree.exists('own:SKU'))
        self.assertTrue(self.tab.tree.exists('own:SECOND'))
        self.assertEqual(self.db.get_setting(COMPETITOR_CATEGORY_SETTING, ''), ALL_CATEGORIES)
        self.assertTrue(self.tab.status.get().startswith('Показано товаров: 2 из 2'))

    def test_category_filter_survives_tab_restart_and_unknown_value_falls_back(self):
        self.db.save_products([
            Product(article='SKU', name='Горшок', category='Горшок без ручек'),
            Product(article='SECOND', name='Горшок 2', category='Горшок с ручками'),
        ], source='test')
        self.tab.refresh(force=True)
        self.root.update()
        self._choose_category('Горшок с ручками')
        self.assertTrue(self.tab.tree.exists('own:SECOND'))
        self.assertFalse(self.tab.tree.exists('own:SKU'))

        self.tab.destroy()
        self.tab = CompetitorPricesTab(self.app, self.inner)
        self.inner.add(self.tab, text='Цены конкурентов')
        self.inner.select(self.tab)
        self.root.update_idletasks()
        self.tab.refresh(force=True)
        self.root.update()
        self.assertEqual(self.tab.category.get(), 'Горшок с ручками')
        self.assertTrue(self.tab.tree.exists('own:SECOND'))
        self.assertFalse(self.tab.tree.exists('own:SKU'))

        # Если сохранённая категория исчезла из справочника, безопасно
        # возвращаемся ко всем товарам и исправляем сохранённую настройку.
        self.db.set_setting(COMPETITOR_CATEGORY_SETTING, 'Удалённая категория')
        self.tab.destroy()
        self.tab = CompetitorPricesTab(self.app, self.inner)
        self.inner.add(self.tab, text='Цены конкурентов')
        self.inner.select(self.tab)
        self.root.update_idletasks()
        self.tab.refresh(force=True)
        self.root.update()
        self.assertEqual(self.tab.category.get(), ALL_CATEGORIES)
        self.assertEqual(self.db.get_setting(COMPETITOR_CATEGORY_SETTING, ''), ALL_CATEGORIES)
        self.assertTrue(self.tab.tree.exists('own:SKU'))
        self.assertTrue(self.tab.tree.exists('own:SECOND'))

    def _red(self, article='SKU'):
        return 'own_cheaper' in self.tab.tree.item(f'own:{article}', 'tags')

    def test_red_highlight_uses_competitor_card_price_per_unit_and_clears(self):
        own_url = 'https://www.ozon.ru/product/own-red-111111111/'
        expensive_url = 'https://www.ozon.ru/product/red-expensive-222222222/'
        cheap_url = 'https://www.ozon.ru/product/red-cheap-333333333/'
        # Наш набор: 550 ₽ за 2 шт. = 275 ₽/шт.
        prices.save_card(self.db, 'SKU', own_url, 'own', 'Наш набор', 2)
        prices.save_card(self.db, 'SKU', expensive_url, 'competitor', 'Дорогой', 1)
        self._observe('111111111', own_url, 550, 'Наш набор', 'a' * 32)
        self._observe('222222222', expensive_url, 600, 'Дорогой', 'b' * 32)
        self.tab.refresh(force=True)
        self.assertFalse(self._red())
        self.assertEqual(self.tab.rows['own:SKU']['cheaper'], [])
        self.assertEqual(self.tab.tree.set('own:SKU', 'unit_card'), '275,00 ₽')
        # У «дорогого» другая цена без банков 491 ₽ ниже цены нашего набора,
        # но сравнивать нужно именно «С банками / шт.», а не другие банки.
        self.assertEqual(self.tab.tree.set('card:SKU:222222222', 'regular'), '491,00 ₽')
        self.assertNotIn('own_cheaper', self.tab.tree.item('card:SKU:222222222', 'tags'))

        # Второй конкурент: набор 500 ₽ за 2 шт. = 250 ₽/шт., но при наличии
        # действующего одиночного конкурента он скрыт правилом и не красит нашу цену.
        prices.save_card(self.db, 'SKU', cheap_url, 'competitor', 'Дешёвый набор', 2)
        self._observe('333333333', cheap_url, 500, 'Дешёвый набор', 'c' * 32)
        self.tab.refresh(force=True)
        self.assertFalse(self._red())
        self.assertEqual([c['product_id'] for c in self.tab.rows['own:SKU']['cheaper']], [])
        self.assertEqual(self.tab.tree.parent('card:SKU:333333333'), 'hidden:ozon:SKU')
        self.assertEqual(self.tab.tree.set('card:SKU:333333333', 'report'), '☐')
        # Галочка «В отчёт» возвращает именно этот набор в основной список и расчёт.
        self.tab._toggle_report('card:SKU:333333333')
        self.root.update()
        self.assertTrue(self._red())
        self.assertEqual([c['product_id'] for c in self.tab.rows['own:SKU']['cheaper']], ['333333333'])
        self.assertEqual(self.tab.tree.parent('card:SKU:333333333'), 'own:SKU')
        self.assertEqual(self.tab.tree.set('card:SKU:333333333', 'report'), '☑')
        self.assertIn('в отчёт вручную', self.tab.tree.set('card:SKU:333333333', 'state'))
        self.assertIn('manual_report', self.tab.tree.item('card:SKU:333333333', 'tags'))
        self.assertEqual(str(self.tab.tree.tag_configure('own_cheaper', 'foreground')).upper(), '#F1707B')
        self.assertEqual(self.tab.tree.set('own:SKU', 'unit_card'), '275,00 ₽')
        # После переключения галочки выбран именно возвращённый набор.
        self.assertEqual(str(self.tab.edit_button['state']), 'normal')
        self._select('own:SKU')
        self.assertEqual(str(self.tab.edit_button['state']), 'normal')
        self.assertFalse(self._red('SECOND'))

        # Наша цена за штуку снизилась до 200 ₽ — конкурент больше не дешевле,
        # подсветка снимается сразу после обновления данных.
        self._observe('111111111', own_url, 400, 'Наш набор', 'f' * 32)
        self.tab.refresh(force=True)
        self.assertEqual(self.tab.tree.set('own:SKU', 'unit_card'), '200,00 ₽')
        self.assertFalse(self._red())
        self.assertEqual(self.tab.rows['own:SKU']['cheaper'], [])

    def test_red_highlight_uses_exact_integer_price_per_unit_and_equality_is_not_red(self):
        own_url = 'https://www.ozon.ru/product/own-equal-444444444/'
        comp_url = 'https://www.ozon.ru/product/competitor-equal-555555555/'
        prices.save_card(self.db, 'SKU', own_url, 'own', 'Наша тройка', 3)
        prices.save_card(self.db, 'SKU', comp_url, 'competitor', 'Конкурентная тройка', 3)
        self._observe('444444444', own_url, 100, 'Наша тройка', 'a' * 32)
        self._observe('555555555', comp_url, 100, 'Конкурентная тройка', 'b' * 32)
        self.tab.refresh(force=True)
        self.assertFalse(self._red())
        # 99 ₽ / 3 шт. = 33 ₽/шт. строго меньше 100 ₽ / 3 шт.
        self._observe('555555555', comp_url, 99, 'Конкурентная тройка', 'c' * 32)
        self.tab.refresh(force=True)
        self.assertTrue(self._red())
        self.assertEqual(self.tab.tree.set('own:SKU', 'unit_card'), '33,33 ₽')
        self.assertEqual(self.tab.tree.set('card:SKU:555555555', 'unit_card'), '33,00 ₽')

    def test_red_highlight_requires_confirmed_price_and_never_marks_error_or_missing_own(self):
        own_url = 'https://www.ozon.ru/product/own-unconfirmed-666666666/'
        comp_url = 'https://www.ozon.ru/product/competitor-unconfirmed-777777777/'
        prices.save_card(self.db, 'SKU', own_url, 'own', 'Без нашей цены', 1)
        prices.save_card(self.db, 'SKU', comp_url, 'competitor', 'Без цены', 1)
        self._observe('777777777', comp_url, 50, 'Без цены', 'a' * 32)
        self.tab.refresh(force=True)
        self.assertFalse(self._red())
        self.assertIn('Наша цена: проверить цену', self.tab.tree.set('own:SKU', 'state'))

        # Наша подтверждённая цена 100 ₽ > 50 ₽ конкурента — подсветка есть.
        self._observe('666666666', own_url, 100, 'Наши 100', 'b' * 32)
        self.tab.refresh(force=True)
        self.assertTrue(self._red())

        # Убираем подешевевшего конкурента и добавляем другую карточку без
        # подтверждённой цены: pending/error не должны давать красную подсветку.
        prices.delete_card(self.db, 'SKU', '777777777')
        pending_url = 'https://www.ozon.ru/product/competitor-unconfirmed-888888888/'
        prices.save_card(self.db, 'SKU', pending_url, 'competitor', 'Проверяется', 1)
        self.tab.refresh(force=True)
        self.assertFalse(self._red())
        self.assertIn('Наша цена: цена подтверждена', self.tab.tree.set('own:SKU', 'state'))
        job = prices.queue_job(self.db, 'Проверка', product_ids={'888888888'})
        prices.claim(self.db, CLIENT)
        prices.finish_job(self.db, job, CLIENT, error='Нет ответа браузера')
        self.tab.refresh(force=True)
        self.assertFalse(self._red())
        self.assertIn('Ошибка:', self.tab.tree.set('card:SKU:888888888', 'state'))
        self.assertEqual(self.tab.tree.set('own:SKU', 'card'), '100,00 ₽')

    def test_open_button_and_double_click_open_our_and_competitor_links_via_chrome(self):
        own_url = 'https://www.ozon.ru/product/our-chrome-link-111111111/'
        other_url = 'https://www.ozon.ru/product/competitor-chrome-link-222222222/'
        prices.save_card(self.db, 'SKU', own_url, 'own', 'Наша карточка', 1)
        prices.save_card(self.db, 'SKU', other_url, 'competitor', 'Карточка конкурента', 1)
        self.tab.refresh(force=True)
        child = 'card:SKU:222222222'

        with patch('ozon_app.competitor_prices_ui.open_in_chrome') as open_chrome:
            self._select('own:SKU')
            self.assertEqual(str(self.tab.open_button['state']), 'normal')
            self.assertEqual(str(self.tab.open_button['text']), 'Открыть нашу ссылку')
            self.tab.open_button.invoke()
            open_chrome.assert_called_once_with(own_url)

            self._select(child)
            self.assertEqual(str(self.tab.open_button['text']), 'Открыть ссылку конкурента')
            self.tab.open_button.invoke()
            self.assertEqual(open_chrome.call_args.args, (other_url,))

            # Двойной щелчок по строке идёт через ту же функцию Chrome.
            with patch.object(self.tab.tree, 'identify_region', return_value='cell'), \
                    patch.object(self.tab.tree, 'identify_element', return_value='text'), \
                    patch.object(self.tab.tree, 'identify_row', return_value=child):
                self.tab._double_click(SimpleNamespace(x=300, y=10))
            self.assertEqual(open_chrome.call_args.args, (other_url,))
            with patch.object(self.tab.tree, 'identify_region', return_value='tree'), \
                    patch.object(self.tab.tree, 'identify_element', return_value='text'), \
                    patch.object(self.tab.tree, 'identify_row', return_value='own:SKU'):
                self.tab._double_click(SimpleNamespace(x=100, y=10))
            self.assertEqual(open_chrome.call_args.args, (own_url,))
            self.assertEqual(open_chrome.call_count, 4)

    def test_chrome_open_failure_is_shown_and_not_silently_replaced_by_default_browser(self):
        own_url = 'https://www.ozon.ru/product/fail-chrome-link-333333333/'
        prices.save_card(self.db, 'SKU', own_url, 'own', 'Наша карточка', 1)
        self.tab.refresh(force=True)
        self._select('own:SKU')
        message = 'Google Chrome не найден. Установите Chrome; браузер Windows по умолчанию не изменялся.'
        with patch('ozon_app.competitor_prices_ui.open_in_chrome', side_effect=ChromeLinkError(message)) as open_chrome, \
                patch('ozon_app.competitor_prices_ui.messagebox.showerror') as error:
            self.tab.open_button.invoke()
        open_chrome.assert_called_once_with(own_url)
        error.assert_called_once_with('Открыть ссылку в Chrome', message, parent=self.tab)
        # Никакого скрытого перехода на webbrowser/браузер по умолчанию нет.
        self.assertFalse(hasattr(competitor_ui, 'webbrowser'))

    def test_double_click_on_indicator_or_non_row_never_opens_link(self):
        own_url = 'https://www.ozon.ru/product/arrow-only-111111111/'
        prices.save_card(self.db, 'SKU', own_url, 'own', 'Наша карточка', 1)
        prices.save_card(self.db, 'SKU', 'https://www.ozon.ru/product/arrow-only-333333333/', 'competitor', 'Конкурент', 1)
        self.tab.refresh(force=True)
        event = SimpleNamespace(x=12, y=10)
        with patch('ozon_app.competitor_prices_ui.open_in_chrome') as open_chrome:
            for iid in ('own:SKU', 'card:SKU:333333333'):
                for region, element in (
                    ('tree', 'Treeitem.indicator'), ('cell', 'Treeitem.indicator'),
                    ('tree', 'disclosure'), ('cell', 'disclosure'),
                    ('heading', 'text'), ('separator', 'text'), ('nothing', ''),
                ):
                    with self.subTest(iid=iid, region=region, element=element), \
                            patch.object(self.tab.tree, 'identify_region', return_value=region), \
                            patch.object(self.tab.tree, 'identify_element', return_value=element), \
                            patch.object(self.tab.tree, 'identify_row', return_value=iid):
                        self.assertEqual(self.tab._double_click(event), 'break')
            open_chrome.assert_not_called()

    def test_real_tree_geometry_arrow_toggles_and_double_handler_returns_break(self):
        own_url = 'https://www.ozon.ru/product/real-double-click-222222222/'
        prices.save_card(self.db, 'SKU', own_url, 'own', 'Наша карточка', 1)
        self.root.deiconify()
        self.root.geometry('1500x820+40+40')
        self.root.update()
        self.tab.refresh(force=True)
        self.root.update()
        tree = self.tab.tree
        box = tree.bbox('own:SKU', '#0')
        self.assertTrue(box)
        y = box[1] + box[3] // 2
        arrow_x = next(x for x in range(box[0], box[0] + box[2])
                       if 'indicator' in str(tree.identify_element(x, y)).casefold())
        text_x = next(x for x in range(box[0], box[0] + box[2])
                      if str(tree.identify_element(x, y)).casefold() == 'text')
        self.assertEqual(tree.identify_region(arrow_x, y), 'tree')
        self.assertEqual(tree.identify_region(text_x, y), 'tree')

        with patch('ozon_app.competitor_prices_ui.open_in_chrome') as open_chrome:
            # Одиночное нажатие на саму стрелку штатно сворачивает строку.
            tree.item('own:SKU', open=True)
            tree.event_generate('<ButtonPress-1>', x=arrow_x, y=y)
            tree.event_generate('<ButtonRelease-1>', x=arrow_x, y=y)
            self.root.update()
            self.assertFalse(bool(tree.item('own:SKU', 'open')))
            open_chrome.assert_not_called()

            # Повторное нажатие по стрелке наш Double-обработчик не открывает
            # ссылку и сам состояние не меняет; одиночный штатный клик выше
            # уже доказал, что стрелка реагирует на нажатие на себя.
            tree.item('own:SKU', open=True)
            self.root.update()
            self.assertEqual(
                self.tab._double_click(SimpleNamespace(x=arrow_x, y=y)), 'break')
            self.assertTrue(bool(tree.item('own:SKU', 'open')))
            open_chrome.assert_not_called()

            # Одиночный клик по названию лишь выбирает строку и не меняет
            # раскрытие; ссылка при этом не открывается.
            tree.event_generate('<ButtonPress-1>', x=text_x, y=y)
            tree.event_generate('<ButtonRelease-1>', x=text_x, y=y)
            self.root.update()
            self.assertTrue(bool(tree.item('own:SKU', 'open')))
            open_chrome.assert_not_called()

            # Наш обработчик Double-Button-1 для текста/ячейки возвращает
            # "break" (штатный Toggle не выполнится), открывает нашу ссылку
            # и оставляет раскрытие True. Реальное событие Double-Button-1
            # нельзя сгенерировать через Tk event_generate, поэтому здесь
            # проверяются настоящие координаты identify_* и возврат "break".
            self.assertEqual(
                self.tab._double_click(SimpleNamespace(x=text_x, y=y)), 'break')
            self.assertTrue(bool(tree.item('own:SKU', 'open')))
            open_chrome.assert_called_once_with(own_url)
            # Убедиться, что наш виджет действительно перехватывает
            # <Double-1> раньше встроенного класса Treeview.
            self.assertIn('_double_click', str(tree.bind('<Double-1>')))
