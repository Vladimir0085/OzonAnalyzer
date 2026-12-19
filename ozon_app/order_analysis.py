"""Read-only reconciliation by order date. Never changes accounting runs or prices."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from .calculator import _RETURN_TYPES, _SALE_TYPES, _is_sale_component, _type_key, calculate_run
from .excel_reader import REPORT_ACCRUAL, REPORT_REALIZATION, normalize_sku, normalize_text, parse_report
from .models import Product
from .order_files import OrderLine, status_group
from .price_monitor_storage import timeline_observations
from .seller_reports import _MOSCOW


@dataclass
class OrderResult:
    scheme: str
    order: OrderLine
    seller: int | None = None       # kopecks per unit
    seller_source: str = ""
    site: int | None = None        # observed site price, never the actual payment
    operation_days: set = field(default_factory=set)
    cash: float | None = None      # signed amounts already linked, for the entire item line
    direct: float | None = None    # after archived cost and tax; only if reconciled
    returned: float = 0
    reason: str = "Ожидаем начисления"


def _observed(db, client):
    points = defaultdict(list)
    for r in timeline_observations(db, client):
        dt = datetime.fromisoformat(r["observed_at"])
        if dt.tzinfo is not None:
            points[(r["article"].casefold(), r["kind"])].append((dt.timestamp(), r["price_kopecks"]))
    return {k: sorted(v) for k, v in points.items()}


def _as_of(points, accepted):
    if not points:
        return None
    t = datetime.fromisoformat(accepted)
    # Ozon exports may omit the offset. Do not guess if the two readings straddle a price change.
    instants = [t] if t.tzinfo else [t.replace(tzinfo=_MOSCOW), t.replace(tzinfo=timezone.utc)]
    indexes = [bisect_right(points, (i.timestamp(), float("inf"))) - 1 for i in instants]
    return points[indexes[0]][1] if indexes[0] >= 0 and min(indexes) == max(indexes) else None


def _key(posting, sku):
    return normalize_text(posting), normalize_sku(sku)


def _sale(row):
    k = _type_key(row.accrual_type)
    return k in _SALE_TYPES and _is_sale_component(row, k)


def _signature(rows, realization):
    if realization:
        return sorted((r.quantity, r.amount) for r in rows)
    return sorted((_type_key(r.accrual_type), r.amount, r.quantity, r.seller_price, _type_key(r.service_group))
                  for r in rows)


def analyze_orders(service, client):
    db = service.db
    with db.read() as con:
        lines = con.execute("SELECT * FROM ozon_order_lines WHERE client=? ORDER BY accepted DESC,posting,sku",
                            (client,)).fetchall()
        others = {_key(*r) for r in con.execute(
            "SELECT DISTINCT posting,sku FROM ozon_order_lines WHERE client<>?", (client,))}
    results, index = [], defaultdict(list)
    points = _observed(db, client)
    for r in lines:
        order = OrderLine(**{key: r[key] for key in OrderLine.__dataclass_fields__})
        item = OrderResult(r["scheme"], order)
        for kind in ("seller", "site"):
            setattr(item, kind, _as_of(points.get((order.article.casefold(), kind)), order.accepted))
        if item.seller is not None:
            item.seller_source = "Наблюдение до заказа"
        index[_key(*order.key)].append(item)
        results.append(item)
    if not results:
        return [], []
    earliest = min(item.order.accepted[:10] for item in results)
    owners = db.api_accounts_by_run()
    # Separate file contents, financial day and run: overlapping archives must not double money.
    per_key = defaultdict(lambda: defaultdict(list))
    known_postings = {k[0] for k in index}
    unassigned = set()
    conflicts, unmatched, warnings, missing_through = set(), set(), [], ""
    historical = {}
    for run in db.list_runs():
        owner = owners.get(run.id)
        if (owner and owner != client) or (run.period_end and run.period_end < earliest):
            continue
        batches, used = defaultdict(list), set()
        try:
            for src in db.list_source_files(run.id):
                kind, digest = src["report_type"], src["file_hash"]
                if kind not in (REPORT_ACCRUAL, REPORT_REALIZATION) or digest in used:
                    continue
                source = parse_report(Path(src["stored_path"]))
                if source.file_hash != digest or source.report_type != kind:
                    raise ValueError("Изменён исходный отчёт")
                used.add(digest)
                realization = kind == REPORT_REALIZATION
                for row in source.realization_rows if realization else source.accrual_rows:
                    posting = row.shipment if realization else row.accrual_id
                    key = _key(posting, row.sku)
                    if not all(key):
                        if key[0] in known_postings and row.amount:
                            unassigned.add(key[0])
                        continue
                    if key not in index:
                        if realization or _sale(row):
                            unmatched.add(key)
                        continue
                    article = row.raw_article if realization else row.article
                    targets = index[key]
                    if (len(targets) != 1 or (owner is None and key in others)
                            or (article and targets[0].order.article.casefold() != article.casefold())
                            or (not article and not realization)):
                        conflicts.add(key)
                        continue
                    day = row.sale_date if realization else row.accrual_date
                    batches[key, day, realization].append((row, source))
        except (ValueError, OSError, KeyError):
            warnings.append(f"Не удалось сверить исходные файлы отчёта №{run.id}.")
            missing_through = max(missing_through, run.period_end or "9999")
            continue
        if batches:
            archived = db.load_calculation(run.id)
            historical[run.id] = (archived, {p.article.casefold(): p for p in archived.products}, run.incomplete)
        for (key, day, realization), entries in batches.items():
            per_key[key][day, realization].append((run.id, entries))

    for key, targets in index.items():
        item = targets[0]
        if key in conflicts or len(targets) != 1:
            for target in targets:
                target.reason = "Неоднозначное отправление, SKU или артикул"
            continue
        try:
            _settle(item, per_key.get(key, {}), historical)
        except (ValueError, ArithmeticError):
            item.cash = item.direct = None
            item.reason = "Расхождение исходных строк — требуется сверка"
        if key[0] in unassigned:
            item.direct = None
            item.reason = "По отправлению есть суммы без SKU; требуется распределение"
        if missing_through and item.order.accepted[:10] <= missing_through:
            item.direct = None
            item.reason = "Не все финансовые источники доступны"
    if unmatched:
        warnings.append(f"Отправлений × SKU с продажей или выкупом без строки заказа в просмотренных отчётах: {len(unmatched)}. "
                        "Для старых заказов можно добавить CSV.")
    return results, warnings


def _settle(item, day_groups, historical):
    order = item.order
    groups = defaultdict(lambda: [[], []])
    buyouts, prices = [], set()
    has_sale = False
    for (day, realization), copies in day_groups.items():
        signatures = [_signature([r for r, _ in entries], realization) for _, entries in copies]
        if any(s != signatures[0] for s in signatures[1:]):
            raise ValueError("Различаются источники за один день")
        # Prefer a verified archive to an identical provisional one.
        rid, entries = min(copies, key=lambda c: (historical[c[0]][2], -c[0]))
        if realization:
            buyouts.extend((rid, day, r, src) for r, src in entries)
            continue
        if day:
            item.operation_days.add(day)
        for row, src in entries:
            has_sale |= _is_sale_component(row, _type_key(row.accrual_type))
            groups[rid][0].append((row, src))
            if _sale(row) and row.seller_price > 0:
                prices.add(round(row.seller_price * 100))
            if _type_key(row.accrual_type) in _RETURN_TYPES:
                item.returned += abs(row.quantity)
    if not has_sale and buyouts:
        if len({(r.amount, r.quantity) for _, _, r, _ in buyouts}) != 1:
            raise ValueError("Спорный выкуп")
        rid, day, row, src = min(buyouts, key=lambda c: (historical[c[0]][2], c[1] is None, -c[0]))
        groups[rid][1].append((row, src))
        if day:
            item.operation_days.add(day)
    if len(prices) == 1:
        item.seller, item.seller_source = prices.pop(), "Из начислений"
    elif len(prices) > 1:
        item.seller, item.seller_source = None, "Разные цены в начислениях"
    if not groups:
        if status_group(order.status) == "cancelled":
            item.reason = "Отмена; начислений пока нет"
        return
    cash = direct = net_units = 0.
    flags = set()
    for rid, (accrual, realized) in groups.items():
        saved, catalog, draft = historical[rid]
        product = catalog.get(order.article.casefold())
        if draft:
            flags.add("Неполный финансовый отчёт")
        if not product or product.total_cost <= 0:
            flags.add("Нет подтверждённой себестоимости")
        if order.sku in saved.sku_conflicts or order.article in saved.skipped_articles:
            flags.add("SKU или артикул не подтверждён в отчёте")
        article = product.article if product else order.article
        local_product = Product(article, product.name if product else article,
                                product.material_cost if product else 0, product.labor_cost if product else 0)
        slices = []
        # Preserve archive period and the historical tax schedule, including buyouts without a line date.
        for rows, is_buyout in ((accrual, False), (realized, True)):
            by_source = defaultdict(list)
            for row, src in rows:
                by_source[id(src)].append((row, src))
            for block in by_source.values():
                src = block[0][1]
                if is_buyout:
                    values = [replace(row, raw_article=article) for row, _ in block]
                    slices.append(replace(src, realization_rows=values, accrual_rows=[], additional_income_rows=[]))
                else:
                    values = [replace(row, article=article) for row, _ in block]
                    slices.append(replace(src, accrual_rows=values, realization_rows=[], additional_income_rows=[]))
        calc = calculate_run(slices, {article: local_product}, saved.tax_schedule or saved.tax_rate)
        p = calc.products[0]
        cash += p.financial_result
        direct += p.net_profit(calc.tax_rate)
        net_units += p.units
    item.cash = round(cash, 2)
    cancelled_fees = status_group(order.status) == "cancelled" and not (has_sale or buyouts or item.returned)
    if not cancelled_fees and net_units + item.returned != order.qty:
        flags.add("Начисления не покрывают количество заказа")
    if status_group(order.status) == "open":
        flags.add("Ожидаем окончательный статус заказа")
    if item.returned > order.qty or (status_group(order.status) == "cancelled" and net_units > 0):
        flags.add("Статус и начисления расходятся")
    if flags:
        item.reason = "; ".join(sorted(flags))
    else:
        item.direct = round(direct, 2)
        item.reason = ("Сверено: расходы при отмене" if cancelled_fees else
                       "Сверено; есть возврат" if item.returned else "Сверено")


def group_orders(items):
    """Order day × SKU × seller price; unknown outcomes never enter money as zero."""
    groups = defaultdict(list)
    for item in items:
        o = item.order
        groups[o.accepted[:10], o.article, o.sku, item.seller].append(item)
    for (day, article, sku, price), rows in sorted(groups.items(), key=lambda v: (v[0][:3], v[0][3] or -1), reverse=True):
        qty = defaultdict(int)
        for item in rows:
            qty[status_group(item.order.status)] += item.order.qty
        total = sum(qty.values())
        matched = sum(r.order.qty for r in rows if r.direct is not None)
        yield (day, article, sku, price, len({r.order.number or r.order.posting for r in rows}), total,
               qty["delivered"], qty["cancelled"], qty["open"],
               sum(r.returned for r in rows) if any(r.cash is not None for r in rows) else None,
               matched, round(sum(r.direct for r in rows), 2) if matched == total else None)
