# Ozon Price Parser — diagnostic prototype

Windows: install Python 3.12, then run `pip install -r requirements.txt`, `python -m playwright install chromium`, `python app.py`.

Use only where automated access is permitted. Start with one full product URL. Set Moscow manually in the visible browser; the target region field does not change the website region. Re-run after setting it. Price widget text is a candidate, not a verified price. Stop on access challenges. History and diagnostic screenshots are in ~/OzonPriceParserTest. No Seller API credentials are required. No integration with OA.

Not yet validated against live Ozon or Windows. Excel export, scheduling, automatic region verification and typed prices are pending.
