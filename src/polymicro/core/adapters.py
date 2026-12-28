"""Pure identity boundary checks shared by I/O adapters."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .models import RoundMeta, require


class QualityGate:
    def __init__(self, meta: RoundMeta, slug: str) -> None:
        require(meta.slug == slug, "metadata slug")
        self.meta = meta

    def rows(self, stream: Iterable[dict[str, Any]]) -> Iterable[dict[str, Any]]:
        m = self.meta
        for row in stream:
            for key in ("slug", "coin", "condition_id"):
                value = row.get(key)
                if value is not None:
                    require(value == getattr(m, key), "round identity")
            if row.get("token_id") is not None:
                require(
                    row["token_id"] == {"UP": m.token_up_id, "DOWN": m.token_down_id}.get(row.get("token_side")),
                    "token identity",
                )
            yield row
