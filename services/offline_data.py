"""Explicit in-memory data context for the standalone file-only application."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Iterator

import pandas as pd


@dataclass
class OfflineDataBundle:
    transactions: dict[str, pd.DataFrame] = field(default_factory=dict)
    tables: dict[str, pd.DataFrame] = field(default_factory=dict)
    signature: str = ""


_active_bundle: ContextVar[OfflineDataBundle | None] = ContextVar(
    "offline_data_bundle", default=None
)


def get_offline_bundle() -> OfflineDataBundle | None:
    return _active_bundle.get()


@contextmanager
def use_offline_bundle(bundle: OfflineDataBundle) -> Iterator[None]:
    token: Token = _active_bundle.set(bundle)
    try:
        yield
    finally:
        _active_bundle.reset(token)