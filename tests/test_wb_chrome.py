import unittest

from ozon_app.wb_chrome import WbChromeError, _current_nm, parse_dialog


class WbChromePriceTests(unittest.TestCase):
    def test_price_dialog_uses_no_wallet_price_not_crossed_original(self):
        items = [
            ("Text", "Детализация цены"),
            ("Text", "Цены указаны с учётом вашей скидки"),
            ("Text", "342\u00a0₽"),
            ("Text", "с WB Кошельком"),
            ("Text", "353\u00a0₽"),
            ("Text", "450\u00a0₽"),
            ("Text", "без WB Кошелька"),
        ]
        self.assertEqual(parse_dialog(items), (34200, 35300))

    def test_missing_wallet_condition_is_rejected(self):
        with self.assertRaises(WbChromeError):
            parse_dialog([("Text", "Детализация цены"), ("Text", "353 ₽")])

    def test_card_id_is_read_from_exact_wb_path(self):
        self.assertEqual(_current_nm("wildberries.ru/catalog/26717167/detail.aspx"), "26717167")
        self.assertIsNone(_current_nm("wildberries.ru/catalog/26717167/feedbacks"))
        self.assertIsNone(_current_nm("https://example.com/catalog/26717167/detail.aspx"))
