from __future__ import annotations

from .base import load_batch
from .ozon import OzonAdapter
from .wildberries import WildberriesAdapter

ADAPTERS = {a.code: a for a in (OzonAdapter(), WildberriesAdapter())}


def sync_marketplace(conn, marketplace: str, payload: dict | None = None) -> dict:
    adapter = ADAPTERS[marketplace]
    data = payload if payload is not None else adapter.fetch()
    return load_batch(conn, marketplace, adapter.parse(data))
