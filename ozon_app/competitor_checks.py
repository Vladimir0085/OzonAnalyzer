"""Persisted switches for competitor price collection by marketplace."""
OZON_SETTING = "check_competitors_ozon"
WB_SETTING = "check_competitors_wb"


def _enabled(db, key):
    try:
        return str(db.get_setting(key, "1")) != "0"
    except Exception:
        return True


def ozon_enabled(db):
    return _enabled(db, OZON_SETTING)


def wb_enabled(db):
    return _enabled(db, WB_SETTING)
