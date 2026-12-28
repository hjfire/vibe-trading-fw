"""Alpha bench orchestrator: registry → universe panel → IC/IR → HTML report.

Benchmarks run on the panel universes of ``src.factors.universes.registry.BENCH_UNIVERSES``,
which owns each universe's loader, readiness and enrichment (and
states each roster's survivorship caveat). Unknown names and single-asset
universes are rejected before data loading. The HTML path is autoescaped via Jinja2, with
manual ``html.escape`` fallback when Jinja2 is absent, plus a strict CSP
``<meta>`` so the report cannot fetch or execute external resources.

Output contract — JSON envelope:
    {"status": "ok"|"error",
     "report_path": str | None,
     "n_alphas_tested": int,
     "n_skipped": int,
     "top": [{"id": ..., "ic_mean": ..., "ir": ..., ...}, ...]}

Cache integrity note: the universe panel cache lives in ``~/.vibe-trading/cache/``
as pickle blobs. Each pickle is paired with a ``<name>.sha256`` sidecar holding a
**keyed HMAC-SHA256 tag** (not a bare digest) computed over the blob. On load we
recompute the tag with the same key and refuse the cache on mismatch before the
``pickle.loads`` call. The key is ``API_AUTH_KEY`` when configured, else a
machine-local random 32-byte secret persisted at ``cache/.hmac_key`` (mode 0600).
Because the tag is keyed, a local attacker who rewrites the pickle cannot forge a
matching sidecar without the secret — so this is an authenticity guard against
local-write RCE via ``pickle.loads``, not merely a corruption check.
"""

from __future__ import annotations

from src.factors import bench_core
from src.factors.universes._panel import wide_from_fetched
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.agent.tools import BaseTool, FileBoundTool
from src.config.accessor import get_env_config
from src.config.paths import get_runtime_root
from src.tools.path_utils import OUTSIDE_WRITE_ROOTS, FileRoots, resolve_output_dir
from src.factors.universes.registry import (
    FUNDAMENTAL_PREFIX,
    enrich_panel,
    fundamental_exclusion_error,
    fundamental_source_note,
    fundamental_keys,
    get_panel_universe,
    panel_universe_keys,
    single_asset_keys,
    split_supported_alphas,
)
from src.factors.research_contract import (
    RESEARCH_MODES,
    RESEARCH_STAGES,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Universe + period parsing
# ---------------------------------------------------------------------------

_PERIOD_YEAR = re.compile(r"^(\d{4})-(\d{4})$")
_PERIOD_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})/(\d{4}-\d{2}-\d{2})$")


def _parse_period(period: str) -> tuple[str, str]:
    """Return (start_date, end_date) as YYYY-MM-DD strings."""
    if not isinstance(period, str):
        raise ValueError(f"period must be string, got {type(period).__name__}")
    m = _PERIOD_DATE.match(period)
    if m:
        start, end = m.group(1), m.group(2)
    else:
        m = _PERIOD_YEAR.match(period)
        if m:
            start, end = f"{m.group(1)}-01-01", f"{m.group(2)}-12-31"
        else:
            raise ValueError(
                f"period {period!r} must be YYYY-YYYY or YYYY-MM-DD/YYYY-MM-DD"
            )
    # Match backtest loaders.validate_date_range: reject inverted ranges.
    if pd.Timestamp(start) > pd.Timestamp(end):
        raise ValueError(f"start_date ({start}) > end_date ({end})")
    return start, end


def _load_universe_panel(
    universe: str, period: str, *, use_cache: bool = True, source: str | None = None
) -> dict[str, pd.DataFrame]:
    """Load OHLCV(+amount, +vwap) wide panel for the requested universe.

    Returns a dict keyed by panel column (open/high/low/close/volume/amount/vwap)
    where each value is a wide ``pd.DataFrame`` indexed by date (DatetimeIndex)
    with one column per instrument.

    Args:
        universe: A panel universe key from ``src.factors.universes.registry``. A
            single-asset universe is rejected before cache or data access.
        period: ``YYYY-YYYY`` or ``YYYY-MM-DD/YYYY-MM-DD``.
        use_cache: When True (default) reuse a pickle in
            ``~/.vibe-trading/cache/`` if the same universe+period was fetched
            before. Set to False to force a re-fetch.
        source: ``None`` (default) fetches from the vendor. ``"warehouse"``
            builds the identical contract from locally stored bars, offline.
            Any other value is refused rather than quietly ignored.

    Returns:
        The panel the universe's loader produced.

    Raises:
        ValueError: Unknown universe, bad period, or an unsupported source.
        RuntimeError: The loader failed (e.g. ``TUSHARE_TOKEN`` unset for
            csi300), produced an empty panel, or the warehouse cannot serve.
    """
    spec = get_panel_universe(universe)
    if source not in (None, "warehouse"):
        raise ValueError(
            f"source {source!r} is not wired into the panel loader; expected "
            "None (vendor fetch) or 'warehouse' (local bars)"
        )
    start, end = _parse_period(period)

    cache_dir = get_runtime_root() / "cache"
    cache_path = cache_dir / f"{_panel_cache_stem(spec.key, start, end, source)}.pkl"
    # The warehouse is the cache already: re-pickling it would add a second copy
    # that stays stale after the next sync, which is the one way a local store
    # can end up disagreeing with itself. Every warehouse read is a parquet scan
    # measured in milliseconds, so nothing is gained by layering on top of it.
    if use_cache and source is None and cache_path.is_file():
        cached = _read_pickle_cache(cache_path)
        if cached is not None:
            logger.info("universe %s: loaded from cache %s", universe, cache_path)
            return cached

    if source == "warehouse":
        if spec.key != "csi300":
            raise ValueError(
                "source 'warehouse' is not wired into the panel loader for "
                f"universe {universe!r}; expected 'csi300'"
            )
        panel = _load_warehouse_csi300_panel(start, end)
    else:
        panel = spec.load(start, end)

    if not panel or "close" not in panel or panel["close"].empty:
        raise RuntimeError(
            f"universe {universe!r} produced empty panel for {start}..{end}; "
            "check network / token / date range"
        )

    if use_cache and source is None:
        _write_pickle_cache(cache_dir, cache_path, panel)

    return panel


def _panel_cache_stem(universe: str, start: str, end: str, source: str | None) -> str:
    """Return the pickle cache stem, namespaced by source only when one is given.

    The vendor path keeps its historical name so existing caches stay valid; the
    warehouse path cannot share it, because two panels whose prices are anchored
    to different data would otherwise overwrite each other at random. ``-`` rather
    than ``:`` as the separator: the cache directory is on the user's disk, and
    Windows rejects a colon in a filename.
    """
    if source is None:
        return f"{universe}_{start}_{end}"
    return f"{universe}-{source}_{start}_{end}"


def _sha256_path(cache_path: Path) -> Path:
    return cache_path.with_suffix(cache_path.suffix + ".sha256")


def _cache_hmac_key(cache_dir: Path) -> bytes:
    """Return the secret backing the cache sidecar HMAC.

    Priority: ``API_AUTH_KEY`` (UTF-8) when configured, else a persisted
    machine-local 32-byte random key. The fallback is required because an empty
    HMAC key would let any local attacker forge a matching sidecar for a
    malicious pickle — defeating the whole point of the tag.
    """
    configured = get_env_config().api.api_auth_key.strip()
    if configured:
        return configured.encode("utf-8")

    key_path = cache_dir / ".hmac_key"
    try:
        return bytes.fromhex(key_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pass

    key = secrets.token_bytes(32)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        # O_EXCL + mode 0600 from creation: a concurrent writer can't race us
        # into a world-readable key, and we never widen perms after the fact.
        fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, key.hex().encode("utf-8"))
        finally:
            os.close(fd)
    except FileExistsError:
        try:
            return bytes.fromhex(key_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return key
    except OSError as exc:
        logger.warning("hmac key persist failed (%s); using ephemeral key", exc)
    return key


def _cache_mac(key: bytes, blob: bytes) -> str:
    """Keyed HMAC-SHA256 authentication tag (hex) for a cache blob."""
    return hmac.new(key, blob, hashlib.sha256).hexdigest()


def _read_pickle_cache(cache_path: Path) -> dict[str, pd.DataFrame] | None:
    """Load a pickle cache, authenticating its keyed HMAC sidecar. None on failure.

    The HMAC is verified before ``pickle.loads`` so a locally-tampered blob whose
    sidecar was forged without the secret is rejected, never deserialized.
    """
    import pickle

    sidecar = _sha256_path(cache_path)
    try:
        blob = cache_path.read_bytes()
    except OSError as exc:
        logger.warning("cache read failed (%s); refetching", exc)
        return None

    if not sidecar.is_file():
        logger.warning(
            "cache sidecar %s missing; refusing stale cache and refetching",
            sidecar.name,
        )
        return None
    try:
        expected = sidecar.read_text(encoding="utf-8").strip()
    except OSError as exc:
        logger.warning("cache sidecar read failed (%s); refetching", exc)
        return None
    actual = _cache_mac(_cache_hmac_key(cache_path.parent), blob)
    if not _hashes_equal(expected, actual):
        logger.warning(
            "cache integrity mismatch for %s (expected %s..., got %s...); refetching",
            cache_path.name, expected[:12], actual[:12],
        )
        return None

    try:
        cached = pickle.loads(blob)  # noqa: S301 — local cache, HMAC-authenticated above
    except Exception as exc:  # noqa: BLE001 — degrade to fresh fetch
        logger.warning("cache unpickle failed (%s); refetching", exc)
        return None
    if not isinstance(cached, dict) or "close" not in cached:
        logger.warning("cache %s has unexpected shape; refetching", cache_path.name)
        return None
    return cached


def _write_pickle_cache(
    cache_dir: Path, cache_path: Path, panel: dict[str, Any]
) -> None:
    """Pickle ``panel`` + write its keyed HMAC sidecar. Failures are non-fatal."""
    import pickle

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        blob = pickle.dumps(panel, protocol=pickle.HIGHEST_PROTOCOL)
        cache_path.write_bytes(blob)
        _sha256_path(cache_path).write_text(
            _cache_mac(_cache_hmac_key(cache_dir), blob), encoding="utf-8"
        )
    except Exception as exc:  # noqa: BLE001 — cache miss is non-fatal
        logger.warning("cache write failed: %s", exc)


def _hashes_equal(a: str, b: str) -> bool:
    """Constant-time comparison of two hex authentication tags."""
    return hmac.compare_digest(a.strip().lower(), b.strip().lower())


# ---------------------------------------------------------------------------
# Warehouse csi300 panel (fork extension)
# ---------------------------------------------------------------------------


def _assemble_csi300_panel(
    fetched: dict[str, pd.DataFrame],
    *,
    membership: pd.DataFrame | None,
    constituent_source: str,
    constituent_source_date: str | None,
    codes: list[str],
    dropped: list[str],
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, pd.DataFrame]:
    """Turn per-code frames into the wide csi300 panel, with its honesty metadata.

    Shared by the warehouse path and the vendor-panel test harness so the two
    cannot drift apart in the two places that decide whether a bench is trustworthy:
    how vwap is derived and which names are allowed into each date's
    cross-section. One definition is also what makes acceptance criterion 5
    ("the warehouse panel equals the vendor panel value for value") testable.

    Args:
        fetched: ``{code: frame}`` with a ``trade_date`` index and
            open/high/low/close/volume(/amount), already corporate-action
            adjusted to this window's anchor.
        membership: date x symbol point-in-time roster, or ``None`` when the
            roster was degraded to a static list.
        constituent_source: Verbatim roster provenance.
        constituent_source_date: Latest roster snapshot, if known.
        codes: Every name the roster claimed for the window.
        dropped: Names with no usable adjustment factors, hence absent.
        extra_meta: Provenance keys the caller wants carried (warehouse root...).

    Returns:
        ``dict[field -> wide DataFrame]`` plus the ``_meta`` blob.
    """
    panel = wide_from_fetched(fetched, include_amount=True)
    # CN equity vwap: Tushare ``amount`` is in 千元, ``volume`` in 手. True VWAP
    # = (amount * 1000 CNY) / (volume * 100 shares). Matches
    # ``src.factors.base.vwap(EQUITY_CN)``. The warehouse stores both columns
    # verbatim under those canonical units, so the same formula holds there.
    if "amount" in panel and "volume" in panel:
        from src.factors.base import safe_div

        panel["vwap"] = safe_div(
            panel["amount"] * 1000.0, panel["volume"] * 100.0 + 1.0
        )

    # Restrict each date's cross-section to the names that were index members on
    # that date. Without this the panel carries today's roster back through the
    # whole window, so a name is only present because it survived to the end —
    # every IC is then measured on a set selected with hindsight.
    if membership is not None:
        mask = (
            membership.reindex(columns=panel["close"].columns)
            .reindex(index=panel["close"].index.union(membership.index))
            .ffill()
            .reindex(panel["close"].index)
            .bfill()
            .fillna(False)
            .astype(bool)
        )
        for key, frame in panel.items():
            if isinstance(frame, pd.DataFrame):
                panel[key] = frame.where(mask)

    panel["_meta"] = {
        "universe": "csi300",
        # True only on the degraded path: the hand-picked fallback is a
        # survivor-selected static roster with no point-in-time membership.
        "survivorship_bias": membership is None,
        "pit_membership": membership is not None,
        "degraded": constituent_source != "tushare index_weight",
        "constituent_source": constituent_source,
        "constituent_source_date": constituent_source_date,
        "constituent_count": len(codes),
        # Prices are corporate-action adjusted; raw pro.daily is not.
        "price_adjustment": "qfq",
        "dropped_unadjustable": len(dropped),
        # Sector labels attach later, outside the pickled price panel (see
        # _attach_sector_column); null/0.0 until then, and they stay that way
        # when the loader degrades or the coverage gate refuses the tag.
        "sector_source": None,
        "sector_coverage": 0.0,
        **(extra_meta or {}),
    }
    return panel


def _load_warehouse_csi300_panel(start: str, end: str) -> dict[str, pd.DataFrame]:
    """Build the csi300 panel from locally stored bars — no network, no token.

    This is the research-facing read end of :mod:`backtest.warehouse`. The point
    of the whole store is here: a bench can be re-run years later, offline, and
    land on the same numbers, because the bars it priced are on disk with their
    provenance and adjustment factors rather than whatever an endpoint returned
    that day.

    Names come from the stored point-in-time roster intersected with what
    actually has bars, and the mask is applied by the shared assembler, so an
    offline panel does not quietly become a survivor-selected one. When no
    roster was ever stored (the vendor roster call had failed during the sync)
    the panel is assembled unmasked and says so: ``survivorship_bias=true``.

    Args:
        start: Window start, ``YYYY-MM-DD``.
        end: Window end, ``YYYY-MM-DD``; also the qfq anchor, so levels are
            scaled the same way the vendor path scales them for that window.

    Returns:
        The panel dict, same contract as the vendor csi300 loader.

    Raises:
        RuntimeError: The warehouse is disabled, empty, or has no daily bars for
            any roster member in the window.
    """
    from backtest.warehouse import loader as warehouse_loader
    from backtest.warehouse import store as warehouse_store

    reason = warehouse_loader.disabled_reason()
    if reason:
        raise RuntimeError(f"warehouse panel cannot be built: {reason}")

    membership, roster_meta = warehouse_store.read_universe_roster("csi300")
    stored = set(warehouse_store.stored_symbols())
    if membership is not None:
        members = {str(code) for code in membership.columns}
        codes = sorted(stored & members)
    else:
        codes = sorted(stored)
    if not codes:
        if membership is not None:
            raise RuntimeError(
                "warehouse panel: none of the stored symbols is a csi300 member; "
                "sync the index names themselves with 'python -m backtest.warehouse "
                "sync --universe csi300 --since <YYYY-MM-DD>'"
            )
        raise RuntimeError(
            "warehouse panel: no bars are stored yet; run 'python -m "
            "backtest.warehouse sync --universe csi300 --since <YYYY-MM-DD>'"
        )

    # adjust="qfq": raw prices plus per-row factors are what the store holds,
    # and the read side does the arithmetic, anchored to this window's end.
    fetched = warehouse_store.read_bars(codes, interval="1D", start=start, end=end)
    dropped = sorted(set(codes) - set(fetched))
    if not fetched:
        raise RuntimeError(
            f"warehouse panel: {len(codes)} stored member(s) produced no bar in "
            f"{start}..{end}; check the window against 'python -m "
            "backtest.warehouse list'"
        )
    if dropped:
        logger.warning(
            "warehouse csi300: %d/%d member(s) contributed no usable bar "
            "(no stored rows, or no adjustment factor): %s",
            len(dropped),
            len(codes),
            ", ".join(dropped[:10]) + ("..." if len(dropped) > 10 else ""),
        )

    return _assemble_csi300_panel(
        fetched,
        membership=membership,
        constituent_source=str(roster_meta.get("constituent_source") or "warehouse: no stored roster"),
        constituent_source_date=roster_meta.get("constituent_source_date"),
        codes=codes,
        dropped=dropped,
        extra_meta={
            # The run card must be able to name the store the bars came from,
            # not merely that a store was involved.
            "data_source": "warehouse",
            "warehouse_root": str(warehouse_loader.bars_dir(None)),
            "stored_symbols": len(stored),
        },
    )


# ---------------------------------------------------------------------------
# Per-alpha IC bench
# ---------------------------------------------------------------------------


# Cap for the tool-level bench horizon parameter: 252 bars ≈ one trading year.
# Beyond that a typical bench period leaves almost no non-overlapping IC
# samples, so the t-stat stops meaning anything.
_MAX_HORIZON = 252


def _validate_horizon(value: Any) -> int:
    """Validate the bench ``horizon`` parameter (integer, 1.._MAX_HORIZON).

    ``None`` is treated as "not supplied" and defaults to 1, matching how
    ``run_alpha_bench`` tolerates absent optional kwargs.
    """
    if value is None:
        return 1
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"horizon must be an integer between 1 and {_MAX_HORIZON}, got {value!r}"
        )
    if not 1 <= value <= _MAX_HORIZON:
        raise ValueError(
            f"horizon must be an integer between 1 and {_MAX_HORIZON}, got {value}"
        )
    return value


def _compute_forward_returns(panel: dict[str, pd.DataFrame], horizon: int = 1) -> pd.DataFrame:
    """Forward simple returns over ``horizon`` bars, aligned to the factor timestamp.

    ``horizon=1`` keeps the historical next-bar formula byte-for-byte. For
    ``horizon=h > 1`` the return at row t is ``close[t+h]/close[t] - 1``,
    sampled non-overlapping and end-anchored (see the inline comment) so the
    naive-iid t-stat downstream stays honest.
    """
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError(f"horizon must be an integer >= 1, got {horizon!r}")
    close = panel.get("close")
    if close is None:
        raise ValueError("panel missing 'close' — cannot derive forward returns")
    if horizon == 1:
        # Next-period return aligned to current row (use t+1 close, shift back).
        fwd = close.pct_change(fill_method=None).shift(-1)
        return fwd
    # h-bar return aligned to row t: close[t+h]/close[t] - 1. Deliberately no
    # pct_change/ffill anywhere: a NaN close at t or t+h must yield a NaN
    # return, so halted names never bridge a return across a missing bar.
    fwd = (close.shift(-horizon) / close) - 1
    # Sample non-overlapping windows anchored to the END of the frame: keep
    # row t iff (n_rows - 1 - t) % h == 0, so the most recent complete window
    # is always sampled. Overlapping h-bar windows share h-1 bars of price
    # data, which autocorrelates consecutive ICs and inflates the naive-iid
    # t-stat by ~sqrt(h); keeping every h-th row removes that dominant
    # mechanical inflation, so the existing t_stat/categorise math is a
    # defensible approximation (standard monthly-IC practice). Residual
    # autocorrelation from persistent factor exposures is not modeled.
    n_rows = len(fwd.index)
    if n_rows:
        positions = np.arange(n_rows)
        drop = ((n_rows - 1 - positions) % horizon) != 0
        if drop.any():
            fwd.iloc[drop] = np.nan
    return fwd


def _bench_one_alpha(
    registry: Any,
    alpha_id: str,
    panel: dict[str, pd.DataFrame],
    return_df: pd.DataFrame,
) -> dict[str, Any]:
    """Compute IC stats for one alpha. Returns a dict, may raise SkipAlpha / RegistryError."""
    from src.factors.factor_analysis_core import evaluate_alpha

    row = evaluate_alpha(registry, alpha_id, panel, return_df)
    row["zoo"] = registry.get(alpha_id).zoo
    return row


def _select_alpha_ids(
    registry: Any, *, alpha_id: str | None, zoo: str | None
) -> list[str]:
    if alpha_id and zoo:
        raise ValueError("alpha_id and zoo are mutually exclusive")
    if alpha_id:
        registry.get(alpha_id)  # raises KeyError if unknown
        return [alpha_id]
    if zoo:
        return registry.list(zoo=zoo)
    return registry.list()


# ---------------------------------------------------------------------------
# HTML rendering
# ---------------------------------------------------------------------------

_CSP = (
    "<meta http-equiv=\"Content-Security-Policy\" "
    "content=\"default-src 'none'; style-src 'unsafe-inline'; script-src 'none'\">"
)

_REPORT_CSS = """
body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; margin: 2em;
       color: #222; background: #fafafa; }
h1, h2 { color: #111; }
table { border-collapse: collapse; width: 100%; background: #fff; }
th, td { padding: .5em .75em; border-bottom: 1px solid #e5e5e5; text-align: left; }
th { background: #f0f0f0; }
.meta { color: #666; font-size: .9em; margin-bottom: 1.5em; }
.formula { font-family: monospace; background: #f4f4f4; padding: .25em .5em; }
.skipped { color: #a33; font-size: .9em; }
.bias-warning { background: #fff4e5; border: 1px solid #e0a800; border-left-width: 4px;
       color: #7a4d00; padding: .75em 1em; margin-bottom: 1.5em; font-size: .95em; }
"""

_JINJA_TEMPLATE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
{{ csp | safe }}
<title>Alpha Bench Report</title>
<style>{{ css }}</style>
</head><body>
<h1>Alpha Bench Report</h1>
<div class="meta">
  Generated {{ generated_at }} &middot; Universe {{ universe }} &middot;
  Period {{ period }} &middot; {{ n_alphas_tested }} tested, {{ n_skipped }} skipped
</div>
{% if meta and meta.survivorship_bias %}
<div class="bias-warning">
  <strong>Survivorship bias:</strong> universe membership is the current constituent
  list{% if meta.constituent_source %} ({{ meta.constituent_source }}{% if meta.constituent_source_date %}, as of {{ meta.constituent_source_date }}{% endif %}){% endif %},
  so delisted and removed names are absent. IC statistics in this report are biased upward.
</div>
{% endif %}

<h2>Top {{ top|length }} by IR</h2>
<table>
<tr><th>#</th><th>Alpha ID</th><th>Zoo</th><th>Theme</th>
    <th>IC mean</th><th>IC std</th><th>IR</th><th>IC+ ratio</th><th>N</th></tr>
{% for row in top %}
<tr>
  <td>{{ loop.index }}</td>
  <td>{{ row.id }}</td>
  <td>{{ row.zoo }}</td>
  <td>{{ row.theme | join(", ") }}</td>
  <td>{{ "%.4f"|format(row.ic_mean) }}</td>
  <td>{{ "%.4f"|format(row.ic_std) }}</td>
  <td>{{ "%.4f"|format(row.ir) }}</td>
  <td>{{ "%.4f"|format(row.ic_positive_ratio) }}</td>
  <td>{{ row.ic_count }}</td>
</tr>
{% endfor %}
</table>

{% if strict %}
<h2>Strict gate</h2>
<div class="meta">
  Alpha t-stats against the same-universe random control. The strict gate
  decides on these, not on IC.
</div>
<table>
<tr><th>Alpha ID</th><th>alpha_t full</th><th>alpha_t train</th>
    <th>alpha_t test</th><th>random IC mean</th><th>Category</th></tr>
{% for row in top %}
<tr>
  <td>{{ row.id }}</td>
  <td>{{ "%.4f"|format(row.get('alpha_t_full')) if row.get('alpha_t_full') is not none else "n/a" }}</td>
  <td>{{ "%.4f"|format(row.get('alpha_t_train')) if row.get('alpha_t_train') is not none else "n/a" }}</td>
  <td>{{ "%.4f"|format(row.get('alpha_t_test')) if row.get('alpha_t_test') is not none else "n/a" }}</td>
  <td>{{ "%.6f"|format(row.get('random_ic_mean')) if row.get('random_ic_mean') is not none else "n/a" }}</td>
  <td>{{ row.category }}</td>
</tr>
{% endfor %}
</table>
{% endif %}

<h2>Formulas</h2>
<table>
<tr><th>Alpha ID</th><th>Formula (LaTeX source)</th></tr>
{% for row in top %}
<tr><td>{{ row.id }}</td><td class="formula">{{ row.formula_latex }}</td></tr>
{% endfor %}
</table>

{% if failures %}
<h2 class="skipped">Skipped / Failed ({{ failures|length }} shown)</h2>
<table>
<tr><th>Alpha ID</th><th>Reason</th></tr>
{% for f in failures %}
<tr><td>{{ f.alpha_id }}</td><td>{{ f.reason }}</td></tr>
{% endfor %}
</table>
{% endif %}
</body></html>
"""


def _render_html(context: dict[str, Any]) -> str:
    """Render with Jinja2 autoescape if available; else manual ``html.escape``."""
    try:
        from jinja2 import Environment, select_autoescape

        env = Environment(autoescape=select_autoescape(["html", "xml"]))
        report = env.from_string(_JINJA_TEMPLATE).render(**context)
    except ImportError:
        report = _render_html_manual(context)
    replay = (context.get("meta") or {}).get("cost_replay")
    if replay:
        section = (
            f"<h2>Daily in-sample cost replay · {_esc(replay['alpha_id'])}</h2>"
            f"<p>Gross {replay['gross_return']:.2%} · Net {replay['net_return']:.2%}</p>"
            f"<pre>{_esc(json.dumps(replay, indent=2, allow_nan=False))}</pre>"
        )
        report = report.replace("</body>", section + "</body>")
    return report


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _render_html_manual(ctx: dict[str, Any]) -> str:
    """Hand-rolled fallback. Every interpolated value goes through html.escape."""
    parts: list[str] = [
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">",
        _CSP,
        f"<title>Alpha Bench Report</title><style>{_REPORT_CSS}</style></head><body>",
        "<h1>Alpha Bench Report</h1>",
        "<div class=\"meta\">Generated ",
        _esc(ctx["generated_at"]),
        " &middot; Universe ",
        _esc(ctx["universe"]),
        " &middot; Period ",
        _esc(ctx["period"]),
        f" &middot; {int(ctx['n_alphas_tested'])} tested, {int(ctx['n_skipped'])} skipped",
        "</div>",
    ]
    _meta = ctx.get("meta") or {}
    if _meta.get("survivorship_bias"):
        source = _meta.get("constituent_source")
        as_of = _meta.get("constituent_source_date")
        provenance = ""
        if source:
            provenance = f" ({_esc(source)}"
            provenance += f", as of {_esc(as_of)})" if as_of else ")"
        parts.append(
            "<div class=\"bias-warning\"><strong>Survivorship bias:</strong> universe "
            f"membership is the current constituent list{provenance}, so delisted and "
            "removed names are absent. IC statistics in this report are biased upward."
            "</div>"
        )
    parts += [
        f"<h2>Top {len(ctx['top'])} by IR</h2><table>",
        "<tr><th>#</th><th>Alpha ID</th><th>Zoo</th><th>Theme</th>"
        "<th>IC mean</th><th>IC std</th><th>IR</th><th>IC+ ratio</th><th>N</th></tr>",
    ]
    for i, row in enumerate(ctx["top"], start=1):
        ic_mean = _esc(f"{row['ic_mean']:.4f}")
        ic_std = _esc(f"{row['ic_std']:.4f}")
        ir = _esc(f"{row['ir']:.4f}")
        ic_pos = _esc(f"{row['ic_positive_ratio']:.4f}")
        parts.append(
            f"<tr><td>{i}</td>"
            f"<td>{_esc(row['id'])}</td>"
            f"<td>{_esc(row['zoo'])}</td>"
            f"<td>{_esc(', '.join(row['theme']))}</td>"
            f"<td>{ic_mean}</td>"
            f"<td>{ic_std}</td>"
            f"<td>{ir}</td>"
            f"<td>{ic_pos}</td>"
            f"<td>{_esc(row['ic_count'])}</td></tr>"
        )
    parts.append("</table>")
    if ctx.get("strict"):
        parts.append(
            "<h2>Strict gate</h2>"
            "<div class=\"meta\">Alpha t-stats against the same-universe random "
            "control. The strict gate decides on these, not on IC.</div><table>"
            "<tr><th>Alpha ID</th><th>alpha_t full</th><th>alpha_t train</th>"
            "<th>alpha_t test</th><th>random IC mean</th><th>Category</th></tr>"
        )

        def _fmt(value: Any, places: int = 4) -> str:
            return "n/a" if value is None else _esc(f"{value:.{places}f}")

        for row in ctx["top"]:
            parts.append(
                f"<tr><td>{_esc(row['id'])}</td>"
                f"<td>{_fmt(row.get('alpha_t_full'))}</td>"
                f"<td>{_fmt(row.get('alpha_t_train'))}</td>"
                f"<td>{_fmt(row.get('alpha_t_test'))}</td>"
                f"<td>{_fmt(row.get('random_ic_mean'), 6)}</td>"
                f"<td>{_esc(row.get('category'))}</td></tr>"
            )
        parts.append("</table>")
    parts.append("<h2>Formulas</h2><table>")
    parts.append("<tr><th>Alpha ID</th><th>Formula (LaTeX source)</th></tr>")
    for row in ctx["top"]:
        parts.append(
            f"<tr><td>{_esc(row['id'])}</td>"
            f"<td class=\"formula\">{_esc(row['formula_latex'])}</td></tr>"
        )
    parts.append("</table>")
    failures = ctx.get("failures") or []
    if failures:
        parts.append(
            f"<h2 class=\"skipped\">Skipped / Failed ({len(failures)} shown)</h2><table>"
        )
        parts.append("<tr><th>Alpha ID</th><th>Reason</th></tr>")
        for f in failures:
            parts.append(
                f"<tr><td>{_esc(f['alpha_id'])}</td><td>{_esc(f['reason'])}</td></tr>"
            )
        parts.append("</table>")
    parts.append("</body></html>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _default_output_dir() -> Path:
    return get_runtime_root() / "reports"


def resolve_report_dir(output_dir: str, run_dir: str | None, *, roots: FileRoots) -> Path:
    """Resolve a caller-chosen report directory inside the authorized write roots.

    Args:
        output_dir: Relative (to ``run_dir``) or absolute report directory.
        run_dir: The run directory of the call, if it has one.
        roots: File roots authorized by the host; the report roots
            ``~/.vibe-trading/reports`` are added unless writes are confined.

    Returns:
        The resolved report directory.

    Raises:
        ValueError: The directory is outside ``run_dir`` and every allowed root.
    """
    report_roots = (roots.home / ".vibe-trading" / "reports", roots.runtime_root / "reports")
    return resolve_output_dir(output_dir, run_dir, roots=roots, tool_roots=report_roots)


def run_alpha_bench(**kwargs: Any) -> dict[str, Any]:
    """Run the bench and return a parsed envelope (dict, not JSON string)."""
    universe = kwargs.get("universe")
    period = kwargs.get("period")
    if not universe or not isinstance(universe, str):
        return {"status": "error", "error": "universe is required (string)"}
    if not period or not isinstance(period, str):
        return {"status": "error", "error": "period is required (string)"}

    research_mode = kwargs.get("research_mode", "explore")
    research_stage = kwargs.get("research_stage", "single_factor_evaluation")
    if research_mode not in RESEARCH_MODES:
        return {
            "status": "error",
            "error": f"research mode must be one of {RESEARCH_MODES}",
        }
    if research_stage not in RESEARCH_STAGES:
        return {
            "status": "error",
            "error": f"research stage must be one of {RESEARCH_STAGES}",
        }

    try:
        _parse_period(period)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    top_raw = kwargs.get("top")
    if top_raw is None:
        top_n = 20
    else:
        try:
            if isinstance(top_raw, bool) or (isinstance(top_raw, float) and not top_raw.is_integer()):
                raise ValueError
            top_n = int(top_raw)
        except (TypeError, ValueError, OverflowError):
            return {"status": "error", "error": "top must be an integer > 0"}
        if top_n <= 0:
            return {"status": "error", "error": "top must be > 0"}

    try:
        horizon = _validate_horizon(kwargs.get("horizon", 1))
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    output_dir_raw = kwargs.get("output_dir") or str(_default_output_dir())
    output_dir = Path(output_dir_raw).expanduser().resolve()

    try:
        from src.factors.registry import (
            get_default_registry,
        )
    except Exception as exc:
        return {"status": "error", "error": f"registry import failed: {exc}"}

    try:
        registry = get_default_registry()
    except Exception as exc:
        logger.exception("Registry construction failed")
        return {"status": "error", "error": f"registry init failed: {exc}"}

    try:
        alpha_ids = _select_alpha_ids(
            registry, alpha_id=kwargs.get("alpha_id"), zoo=kwargs.get("zoo")
        )
    except (KeyError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}

    if not alpha_ids:
        return {
            "status": "error",
            "error": "no alphas matched the selection (registry empty or filters too narrow)",
        }

    alpha_ids, universe_excluded = split_supported_alphas(registry, alpha_ids, universe)
    if not alpha_ids:
        return {
            "status": "error",
            "error": fundamental_exclusion_error(len(universe_excluded), universe),
            "universe_excluded": universe_excluded,
        }
    if universe_excluded:
        logger.info(
            "alpha_bench: %d alpha(s) excluded on %s — fund:* inputs need %s: %s",
            len(universe_excluded),
            universe,
            fundamental_source_note(),
            ", ".join(universe_excluded[:10]),
        )

    # Load panel — the universe loader attaches the membership appropriate to
    # the market and fetches OHLCV (plus amount and vwap where available).
    try:
        scenario = None
        if kwargs.get("costs") is not None:
            from src.factors.cost_replay import CostScenario

            scenario = CostScenario.model_validate(kwargs["costs"])
        panel, return_df = bench_core.prepare_panel(
            registry, alpha_ids, universe, period, horizon, load=_load_universe_panel,
            enrich=enrich_panel, parse_period=_parse_period, returns=_compute_forward_returns,
        )
    except (ValueError, NotImplementedError, RuntimeError) as exc:
        return {
            "status": "error",
            "error": str(exc),
            "n_alphas_tested": 0,
            "n_skipped": 0,
            "selected_alphas": alpha_ids[:50],
            "selected_total": len(alpha_ids),
        }

    results, skipped = bench_core.evaluate_series(
        alpha_ids, lambda aid: _bench_one_alpha(registry, aid, panel, return_df),
    )
    failures = [{"alpha_id": row["id"], "reason": row["reason"]} for row in skipped]
    results.sort(key=lambda r: r["ir"], reverse=True)
    top = results[:top_n]

    output_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report_path = output_dir / f"alpha_bench_{ts}_{secrets.token_hex(16)}.html"

    try:
        universe_meta = bench_core.evidence_metadata(
            registry, alpha_ids, panel, universe, period, mode=research_mode, stage=research_stage,
            zoo=kwargs.get("zoo"), horizon=horizon, method="rank_ic",
        )
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    if scenario is not None:
        from src.factors.cost_replay import replay_leader

        try:
            universe_meta["cost_replay"] = replay_leader(
                registry, top, panel, universe, scenario
            )
        except (KeyError, RuntimeError, ValueError) as exc:
            return {"status": "error", "error": f"Cost replay failed: {exc}"}

    context = {
        "csp": _CSP,
        "css": _REPORT_CSS,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "universe": universe,
        "period": period,
        "n_alphas_tested": len(results),
        "n_skipped": len(failures),
        "top": top,
        "failures": failures[:10],
        "meta": universe_meta,
    }

    try:
        report_html = _render_html(context)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        report_fd = os.open(report_path, flags, 0o666)
        with os.fdopen(report_fd, "w", encoding="utf-8") as report_file:
            report_file.write(report_html)
    except OSError as exc:
        return {"status": "error", "error": f"failed to write report: {exc}"}

    envelope: dict[str, Any] = {
        "status": "ok",
        "report_path": str(report_path),
        "n_alphas_tested": len(results),
        "n_skipped": len(failures),
        "horizon": horizon,
        "forward_return_sampling": "non_overlapping" if horizon > 1 else "daily",
        "top": top,
        "meta": universe_meta,
    }
    if universe_excluded:
        envelope["universe_excluded"] = universe_excluded
    return envelope


class AlphaBenchTool(FileBoundTool, BaseTool):
    """Bench one alpha or a whole zoo on a universe and emit an HTML IC report."""

    name = "alpha_bench"
    description = (
        "Benchmark one alpha (alpha_id) or a whole zoo (zoo) on a universe over a "
        "period: IC mean/std/IR/positive-ratio per alpha, plus an HTML report. "
        "Returns aggregate stats only, no per-stock per-date payloads."
    )
    catalog_summary = "Benchmark one alpha or a whole zoo by IC/IR and write an HTML report; for a named subset use alpha_compare."
    parameters = {
        "type": "object",
        "properties": {
            "alpha_id": {
                "type": "string",
                "description": "One alpha to bench; exclusive with zoo.",
            },
            "zoo": {
                "type": "string",
                "description": "Bench every alpha in this zoo; exclusive with alpha_id.",
            },
            "universe": {
                "type": "string",
                "description": (
                    f"{' | '.join(panel_universe_keys())}. {', '.join(single_asset_keys())} is "
                    "single-asset and is rejected before data loading. Alphas requiring "
                    f"{FUNDAMENTAL_PREFIX}* SEC filings need {', '.join(fundamental_keys())}; "
                    "elsewhere they are excluded."
                ),
            },
            "period": {
                "type": "string",
                "description": "YYYY-YYYY or YYYY-MM-DD/YYYY-MM-DD.",
            },
            "top": {
                "type": "integer",
                "default": 20,
                "description": "Report the top-N alphas by IR.",
            },
            "horizon": {
                "type": "integer",
                "default": 1,
                "description": (
                    "Forward-return horizon in bars, 1-252; 1 = next bar. h>1 uses h-bar "
                    "returns with non-overlapping end-anchored IC rows; 21 ≈ monthly, "
                    "conventional for fundamental factors."
                ),
            },
            "research_stage": {
                "type": "string",
                "enum": list(RESEARCH_STAGES),
                "default": "single_factor_evaluation",
                "description": "Stage recorded in the factor-research contract.",
            },
            "research_mode": {
                "type": "string",
                "enum": list(RESEARCH_MODES),
                "default": "explore",
                "description": "Declared research mode; metadata only, does not enforce locked evaluation.",
            },
            "costs": {
                "type": "object",
                "description": "Optional daily in-sample cost replay of the IR leader. Give capital and annual borrow_rate as decimal.",
                "properties": {
                    "capital": {"type": "number", "description": "Initial local currency capital."},
                    "locates": {"type": "array", "items": {"type": "object"}, "description": "Dated short availability and annual rates. See alpha-zoo."},
                    "borrow_rate": {"type": "number", "description": "Annual short borrow rate, e.g. 0.03."},
                    "slippage_bps": {"type": "number", "description": "Spread and fees per traded unit (bps)."},
                    "max_participation": {"type": "number", "description": "ADV participation ceiling as a fraction."},
                    "impact_coefficient": {"type": "number", "description": "Linear impact coefficient."},
                    "adv_days": {"type": "integer", "description": "Trailing daily volume window."},
                    "periods_per_year": {"type": "integer", "description": "Trading days per year for borrowing."},
                },
                "required": ["capital", "borrow_rate"],
                "additionalProperties": False,
            },
            "output_dir": {
                "type": "string",
                "description": (
                    "HTML report directory, relative to run_dir; must stay inside run_dir, "
                    "~/.vibe-trading/reports/ or the write roots. Default ~/.vibe-trading/reports/."
                ),
            },
        },
        "required": ["universe", "period"],
    }
    repeatable = True
    is_readonly = False

    def execute(self, **kwargs: Any) -> str:
        """Run the bench with its report held to the authorized write roots.

        Args:
            **kwargs: The parameters above, plus the injected run_dir.

        Returns:
            The bench envelope as JSON, or an ``outside_write_roots`` error
            naming the allowed roots when output_dir resolves outside them.
            A confined child without output_dir writes into its workspace.
        """
        if kwargs.get("output_dir"):
            try:
                output_dir = resolve_report_dir(str(kwargs["output_dir"]), kwargs.get("run_dir"), roots=self.roots)
            except ValueError as exc:
                return json.dumps(
                    {"status": "error", "error_code": OUTSIDE_WRITE_ROOTS, "error": str(exc)}, ensure_ascii=False,
                )
            kwargs = {**kwargs, "output_dir": str(output_dir)}
        elif self.roots.confined_writes is not None:
            kwargs = {**kwargs, "output_dir": str(self.roots.confined_writes)}
        envelope = run_alpha_bench(**kwargs)
        return json.dumps(envelope, ensure_ascii=False)
