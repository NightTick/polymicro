"""Privacy-preserving remote round tape fetcher with local Parquet disk caching.

Zero order data ever leaves the client machine: only the public market `slug`
(e.g. `btc-updown-5m-1798425600`) is requested over HTTPS using a Bearer API key,
and the returned Parquet tables are cached under `cache_dir/<slug>/` for offline reuse.
"""

from __future__ import annotations

import io
import os
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from polymicro.core import CanonicalRoundTape, DataError, RoundMeta
from polymicro.core.models import require, slug_parts

from .parquet import LocalParquetAdapter

ALLOWED_FILES = {
    "round_meta.parquet",
    "poly_deltas.parquet",
    "poly_trades.parquet",
    "cex_ticks_ms.parquet",
    "settlement_ticks_1s.parquet",
}
REQUIRED_FILES = {
    "round_meta.parquet",
    "poly_deltas.parquet",
    "poly_trades.parquet",
}
MAX_BUNDLE_BYTES = 48 * 1024 * 1024


def default_cache_dir() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".cache")
    return base / "polymicro" / "tapes"


class RemoteTapeAdapter:
    """Fetches missing round Parquet bundles over HTTPS and caches them locally."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        cache_dir: str | Path | None = None,
        local_dir: str | Path | None = None,
        include_cex: bool = True,
        include_settlement: bool = True,
        timeout_s: float = 25.0,
    ) -> None:
        parsed = urllib.parse.urlparse(base_url.strip().rstrip("/"))
        require(parsed.scheme in ("https", "http") and bool(parsed.netloc), "tape_url")
        self.base_url = base_url.strip().rstrip("/")
        self.api_key = (api_key or "").strip() or None
        self.cache_root = Path(cache_dir) if cache_dir is not None else default_cache_dir()
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.cache_port = LocalParquetAdapter(
            self.cache_root,
            include_cex=include_cex,
            include_settlement=include_settlement,
        )
        self.local_port = (
            LocalParquetAdapter(
                local_dir,
                include_cex=include_cex,
                include_settlement=include_settlement,
            )
            if local_dir is not None
            else None
        )
        self.timeout_s = timeout_s

    def list_rounds(self) -> list[RoundMeta]:
        seen: dict[str, RoundMeta] = {}
        if self.local_port is not None:
            for m in self.local_port.list_rounds():
                seen[m.slug] = m
        for m in self.cache_port.list_rounds():
            seen.setdefault(m.slug, m)
        return sorted(seen.values(), key=lambda x: (x.open_ts_ms, x.slug))

    def _download_to_cache(self, slug: str) -> None:
        slug_parts(slug)
        url = f"{self.base_url}/api/v1/tapes/{urllib.parse.quote(slug, safe='')}"
        headers = {
            "Accept": "application/x-tar",
            "User-Agent": "polymicro-cli/0.2.0 (+https://github.com/NightTick/polymicro)",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read(MAX_BUNDLE_BYTES + 1)
                require(len(raw) <= MAX_BUNDLE_BYTES, "remote tape bundle too large")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise FileNotFoundError(slug) from exc
            if exc.code in (401, 403):
                raise DataError(f"remote tape access denied (HTTP {exc.code}): check --api-key or lookback window") from exc
            if exc.code == 429:
                raise DataError("remote tape quota or rate limit exceeded (HTTP 429)") from exc
            raise DataError(f"remote tape fetch failed (HTTP {exc.code})") from exc
        except urllib.error.URLError as exc:
            raise DataError("unable to reach remote tape endpoint") from exc

        tmp_parent = self.cache_root
        tmp_dir = Path(tempfile.mkdtemp(prefix=f".{slug}.", dir=tmp_parent))
        try:
            extracted: set[str] = set()
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    name = Path(member.name).name
                    require(name == member.name and name in ALLOWED_FILES, "unexpected file in tape bundle")
                    require(0 <= member.size <= MAX_BUNDLE_BYTES, "invalid member size")
                    src = tf.extractfile(member)
                    require(src is not None, "corrupt tar member")
                    assert src is not None
                    data = src.read(MAX_BUNDLE_BYTES + 1)
                    require(len(data) == member.size, "truncated tar member")
                    (tmp_dir / name).write_bytes(data)
                    extracted.add(name)
            require(REQUIRED_FILES <= extracted, "incomplete remote tape bundle")
            dest = self.cache_root / slug
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
            tmp_dir.replace(dest)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    def load(self, slug: str) -> CanonicalRoundTape:
        slug_parts(slug)
        if self.local_port is not None:
            try:
                return self.local_port.load(slug)
            except FileNotFoundError:
                pass
        if not (self.cache_root / slug / "round_meta.parquet").is_file():
            self._download_to_cache(slug)
        return self.cache_port.load(slug)
