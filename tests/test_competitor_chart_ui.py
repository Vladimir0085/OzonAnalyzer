from datetime import datetime, timezone
from types import SimpleNamespace
import unittest

from ozon_app.competitor_chart import CompetitorPricePoint
from ozon_app.price_analysis import PriceAnalysisPoint
from ozon_app.price_analysis_ui import COMPETITOR_COMPARISON_LABEL, PriceAnalysisTab


class FakeCanvas:
    def __init__(self):
        self.items = []
        self.next_id = 0

    def _add(self, kind, args, kwargs):
        self.next_id += 1
        self.items.append((kind, args, kwargs))
        return self.next_id

    def create_text(self, *args, **kwargs):
        return self._add("text", args, kwargs)

    def create_line(self, *args, **kwargs):
        return self._add("line", args, kwargs)

    def create_polygon(self, *args, **kwargs):
        return self._add("polygon", args, kwargs)

    def create_oval(self, *args, **kwargs):
        return self._add("oval", args, kwargs)

    def bbox(self, _item):
        return (0, 0, 100, 16)


class CompetitorChartUiTests(unittest.TestCase):
    def test_comparison_mode_draws_three_price_series_and_selected_metric(self):
        tab = PriceAnalysisTab.__new__(PriceAnalysisTab)
        tab.canvas = FakeCanvas()
        tab.app = SimpleNamespace(colors={
            "accent": "#111111",
            "warning": "#222222",
            "negative": "#333333",
            "positive": "#444444",
            "border": "#555555",
            "surface": "#ffffff",
            "muted": "#666666",
        })
        tab.markers = []
        tab.comparison_markers = []
        first = datetime(2026, 12, 10, 9, tzinfo=timezone.utc)
        second = datetime(2026, 12, 11, 9, tzinfo=timezone.utc)
        tab.points = [
            PriceAnalysisPoint(1, "10.12.2026", 250, 5, 100, .5, at=first, account="101"),
            PriceAnalysisPoint(2, "11.12.2026", 260, 7, 120, .6, at=second, account="101"),
        ]
        tab.competitor_points = [
            CompetitorPricePoint(first, 200, 180, 220, 3),
            CompetitorPricePoint(second, 210, 190, 230, 4),
        ]

        tab._draw_competitor_comparison("units", "Объём продаж, шт.", 900, 320)

        self.assertEqual(COMPETITOR_COMPARISON_LABEL, "Конкуренты Ozon, ₽/шт.")
        self.assertEqual(len(tab.comparison_markers), 6)
        self.assertEqual(len(tab.markers), 2)
        self.assertGreaterEqual(sum(kind == "line" for kind, *_ in tab.canvas.items), 4)
        labels = [kwargs.get("text", "") for kind, _args, kwargs in tab.canvas.items if kind == "text"]
        self.assertIn("Цена за 1 шт., ₽", labels)
        self.assertIn("Объём продаж, шт.", labels)


if __name__ == "__main__":
    unittest.main()
