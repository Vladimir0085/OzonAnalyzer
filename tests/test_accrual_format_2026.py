from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import Workbook

from ozon_app.calculator import calculate_run, calculate_scenario
from ozon_app.excel_reader import parse_report
from ozon_app.models import Product, RealizationRow


class AccrualFormatTests(unittest.TestCase):
    def source(self, rows, *, modern=True):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "Начисления.xlsx"
        book = Workbook()
        sheet = book.active
        sheet.append(["Период"])
        sheet.append([
            "ID начисления", "Дата начисления", "Группа услуг", "Тип начисления",
            "Артикул", "SKU", "Название товара", "Количество",
            "Предельная цена" if modern else "Цена продавца",
            "Дата принятия заказа в обработку или оказания услуги",
            "Предельная процентная ставка вознаграждения Ozon, %", "Сумма итого, руб.",
        ])
        for day, order, group, operation, quantity, price, amount in rows:
            sheet.append([
                order, day, group, operation, "A", "123", "Товар", quantity,
                price, day, 0.52, amount,
            ])
        book.save(path)
        book.close()
        return parse_report(path)

    def test_november_sale_and_return_legacy_points_and_buyout_deduplication(self):
        day = date(2026, 11, 30)
        source = self.source([
            (day, "sale", "Продажи", "Сумма реализации", 2, 100, 140),
            (day, "sale", "Продажи", "Программы партнёров", 2, 100, 4),
            (day, "sale", "Продажи", "Баллы за скидки", 2, 100, 56),
            (day, "sale", "Услуги маркетплейса и штрафы", "Вознаграждение за продажу", 2, 100, -40),
            (day, "return", "Возвраты", "Возврат суммы реализации", 1, 100, -70),
            (day, "return", "Возвраты", "Программы партнёров", 1, 100, -2),
            (day, "return", "Возвраты", "Баллы за скидки", 1, 100, -28),
            (day, "return", "Услуги маркетплейса и штрафы", "Возврат вознаграждения", 1, 100, 20),
        ])
        source.realization_rows.append(RealizationRow("Выкуп.xlsx", "Выкуп", 2, "A", "123", "Товар", "sale", 70, 2, 140))
        calculation = calculate_run([source], {"A": Product("A", "Товар", 35, 5)}, 0.06)
        item = calculation.products[0]
        self.assertEqual(calculation.already_accrued_realization_rows, 1)
        self.assertEqual(item.units, 1)
        self.assertEqual(item.revenue_including_points, 100)
        self.assertEqual(item.points, 28)
        self.assertEqual(item.taxable_income, 72)
        self.assertAlmostEqual(item.tax(0.06), 4.32)
        self.assertEqual(item.financial_result, 80)

    def test_december_commission_discount_and_fee_adjustments(self):
        day = date(2026, 12, 2)
        source = self.source([
            # Ozon's example: 4,000 ₽ ceiling, 50% buyer discount, 80 ₽ actual fee.
            (day, "sale", "Продажи", "Сумма реализации", 5, 4000, 10000),
            (day, "sale", "Услуги маркетплейса и штрафы", "Вознаграждение за продажу", 5, 4000, -400),
            (day, "sale", "Услуги маркетплейса и штрафы", "Логистика", 5, 4000, -550),
            (day, "sale", "Услуги маркетплейса и штрафы", "Пересчёт стоимости услуг", 5, 4000, 50),
            (day, "sale", "Услуги маркетплейса и штрафы", "Пересчет стоимости услуг", 5, 4000, -10),
        ])
        item = calculate_run([source], {"A": Product("A", "Товар", 80, 20)}, 0.06).products[0]
        self.assertEqual(item.units, 5)
        self.assertEqual(item.revenue_including_points, 10000)
        self.assertEqual(item.commission, -400)
        self.assertEqual(item.other, 40)
        self.assertEqual(item.financial_result, 9090)
        self.assertEqual(item.tax(0.06), 600)
        self.assertEqual(item.cost_sold, 500)
        self.assertEqual(item.net_profit(0.06), 7990)
        self.assertAlmostEqual(calculate_scenario(item, 0.06).net_profit_total, 7990)
        planned = calculate_scenario(item, 0.06, 2200)
        self.assertEqual(planned.planned_points, 0)
        self.assertEqual(planned.taxable_base, 11000)
        self.assertEqual(planned.planned_commission, -440)
        self.assertAlmostEqual(planned.net_profit_total, 8890)

    def test_mixed_formats_in_one_calculation(self):
        old_day = date(2026, 10, 31)
        new_day = date(2026, 12, 1)
        old = self.source([
            (old_day, "old", "Продажи", "Выручка", 2, 100, 160),
            (old_day, "old", "Продажи", "Баллы за скидки", 2, 100, 40),
        ], modern=False)
        new = self.source([
            (new_day, "new", "Продажи", "Сумма реализации", 2, 100, 100),
            (new_day, "new", "Продажи", "Программы партнёров", 2, 70, 4),
            (new_day, "old-return", "Возвраты", "Возврат суммы реализации", 1, 100, -80),
            (new_day, "old-return", "Возвраты", "Баллы за скидки", 1, 100, -20),
        ])
        item = calculate_run([old, new], {"A": Product("A", "Товар")}, 0.06).products[0]
        self.assertEqual(item.units, 3)
        self.assertEqual(item.points, 20)
        self.assertEqual(item.taxable_income, 184)
        self.assertEqual(item.revenue_including_points, 204)
