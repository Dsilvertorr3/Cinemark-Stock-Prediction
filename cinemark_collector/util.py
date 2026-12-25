import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def items(value):
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ("dataResult", "data", "items", "results"):
            if isinstance(value.get(key), list):
                return value[key]
    return []


def value(obj, *names):
    if not isinstance(obj, dict):
        return None
    for name in names:
        if obj.get(name) is not None:
            return obj[name]
    return None


def as_int(value_):
    try:
        return int(value_)
    except (TypeError, ValueError):
        return None


def as_money(value_):
    try:
        if isinstance(value_, str):
            value_ = re.sub(r"[^\d,.-]", "", value_)
            if "," in value_:
                value_ = value_.replace(".", "").replace(",", ".")
        return float(value_)
    except (TypeError, ValueError):
        return None


def as_utc(value_, tz=None):
    if not value_:
        return None
    try:
        dt = datetime.fromisoformat(str(value_).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            if not tz:
                return None
            dt = dt.replace(tzinfo=ZoneInfo(tz))
        return dt.astimezone(timezone.utc).isoformat()
    except (ValueError, KeyError):
        return None
