from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import json


def _json_default(value):
    if isinstance(value, Decimal):
        return {"__type__": "decimal", "value": format(value, "f")}
    if isinstance(value, datetime):
        return {"__type__": "datetime", "value": value.isoformat()}
    if isinstance(value, date):
        return {"__type__": "date", "value": value.isoformat()}
    raise TypeError(f"Tipo no serializable: {type(value).__name__}")


def _json_object_hook(value):
    kind = value.get("__type__")
    if kind == "decimal":
        return Decimal(value["value"])
    if kind == "datetime":
        return datetime.fromisoformat(value["value"])
    if kind == "date":
        return date.fromisoformat(value["value"])
    return value


def encode_row(row) -> str:
    return json.dumps(list(row), ensure_ascii=False, default=_json_default, separators=(",", ":"))


def decode_row(payload: str) -> list:
    return json.loads(payload, object_hook=_json_object_hook)

