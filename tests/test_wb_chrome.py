import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ozon_app.wb_chrome import (
    WbChromeError, WbOutOfStock, _close_temporary_tab, _current_nm, collect_card, parse_dialog, read_open_card,
)


class WbChromePriceTests(unittest.TestCase):
    def test_verified_wb_card_can_report_no_stock_without_a_price(self):
        price_elsewhere = SimpleNamespace(element_info=SimpleNamespace(control_type="Button"),
                                          window_text=lambda: "400 ₽")
        status = SimpleNamespace(element_info=SimpleNamespace(control_type="Group", name="Нет в наличии"),
                                 window_text=lambda: "")
        favourites = SimpleNamespace(element_info=SimpleNamespace(control_type="Button", name="Добавить в избранное"),
                                     window_text=lambda: "Добавить в избранное")
        with (
            patch("ozon_app.wb_chrome._chrome_window"),
            patch("ozon_app.wb_chrome._page_info", return_value=("Горшки", "Москва")),
            patch("ozon_app.wb_chrome._controls", return_value=[price_elsewhere, status, favourites]),
        ):
            with self.assertRaisesRegex(WbOutOfStock, "Нет в наличии"):
                read_open_card("336196788")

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

    def test_only_the_tab_created_for_wb_is_closed(self):
        personal_close = Mock()
        temporary_close = Mock()

        def tab(identity, close):
            button = SimpleNamespace(window_text=lambda: "Закрыть", invoke=close)
            return SimpleNamespace(element_info=SimpleNamespace(runtime_id=identity),
                                   descendants=lambda control_type: [button])

        personal = tab([1, 2, 3], personal_close)
        temporary = tab([1, 2, 4], temporary_close)
        window = SimpleNamespace(descendants=lambda control_type: [personal, temporary])
        self.assertTrue(_close_temporary_tab(window, (1, 2, 4)))
        temporary_close.assert_called_once_with()
        personal_close.assert_not_called()
        self.assertFalse(_close_temporary_tab(window, (9,)))
        personal_close.assert_not_called()

    def test_collection_closes_its_tab_after_success_and_error(self):
        url = "https://www.wildberries.ru/catalog/26717167/detail.aspx"
        for failure in (False, True):
            with self.subTest(failure=failure):
                personal_close, temporary_close = Mock(), Mock()
                opened = [False]

                def tab(identity, close):
                    button = SimpleNamespace(window_text=lambda: "Закрыть", invoke=close)
                    return SimpleNamespace(element_info=SimpleNamespace(runtime_id=identity),
                                           descendants=lambda control_type: [button])

                personal = tab([1], personal_close)
                temporary = tab([2], temporary_close)
                new_button = SimpleNamespace(window_text=lambda: "Новая вкладка",
                                             invoke=lambda: opened.__setitem__(0, True))
                window = SimpleNamespace(
                    descendants=lambda control_type: ([personal, temporary] if opened[0] else [personal])
                    if control_type == "TabItem" else [new_button],
                    window_text=lambda: "Новая вкладка - Google Chrome" if opened[0] else "Google Chrome",
                )
                address = SimpleNamespace(
                    element_info=SimpleNamespace(control_type="Edit", automation_id="view_1012"),
                    set_edit_text=Mock(), type_keys=Mock(),
                )
                outcome = WbChromeError("Цена не прочитана") if failure else object()
                with patch("ozon_app.wb_chrome._chrome_window", return_value=window), \
                     patch("ozon_app.wb_chrome._controls", return_value=[address]), \
                     patch("ozon_app.wb_chrome.read_open_card", side_effect=outcome if failure else None,
                           return_value=None if failure else outcome):
                    if failure:
                        with self.assertRaises(WbChromeError):
                            collect_card("26717167", url)
                    else:
                        self.assertIs(collect_card("26717167", url), outcome)
                temporary_close.assert_called_once_with()
                personal_close.assert_not_called()
