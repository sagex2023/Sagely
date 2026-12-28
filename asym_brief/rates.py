"""Matched-maturity T-bill benchmark.

The honest comparison for any position is what cash would have earned over the SAME horizon,
locked in today. A 90-day collar is compared with the 90-day bill yield, not a long-bond ETF
(TLT has a duration of roughly 16 years and is not a bill proxy) and not a stale average.

`BillCurve` interpolates a short-end curve given as {days_to_maturity: annual_yield}. Build it
from a static override in config.json, from the Treasury par yield curve (`fetch_treasury_curve`,
written to the published CSV format but UNTESTED from the build sandbox), or fall back to a flat rate.
"""
from __future__ import annotations

import csv
import io
import json
import logging
from bisect import bisect_left
from datetime import date
from pathlib import Path

log = logging.getLogger("asym_brief")

# Column name in Treasury's daily par yield curve CSV -> approximate days
TENORS = {"1 Mo": 30, "2 Mo": 60, "3 Mo": 91, "4 Mo": 121, "6 Mo": 182, "1 Yr": 365}


class BillCurve:
    def __init__(self, points: dict[int, float], source: str = "flat"):
        if not points:
            raise ValueError("empty curve")
        self.points = sorted((int(d), float(y)) for d, y in points.items())
        self.source = source

    def at(self, dte: int) -> float:
        """Linear interpolation; flat extrapolation outside the quoted tenors."""
        days = [d for d, _ in self.points]
        if dte <= days[0]:
            return self.points[0][1]
        if dte >= days[-1]:
            return self.points[-1][1]
        i = bisect_left(days, dte)
        (d0, y0), (d1, y1) = self.points[i - 1], self.points[i]
        return y0 + (y1 - y0) * (dte - d0) / (d1 - d0)

    def __call__(self, dte: int) -> float:
        return self.at(dte)


def flat_curve(rate: float) -> BillCurve:
    return BillCurve({30: rate, 365: rate}, source="flat default")


def parse_treasury_csv(text: str) -> dict[int, float]:
    """Parse the most recent row of Treasury's daily par yield curve CSV (yields in percent)."""
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        raise ValueError("no rows")
    latest = rows[0]  # Treasury lists the newest date first
    pts = {}
    for col, days in TENORS.items():
        v = (latest.get(col) or "").strip()
        if v:
            pts[days] = float(v) / 100.0
    if not pts:
        raise ValueError("no recognised tenor columns")
    return pts


def fetch_treasury_curve(year: int | None = None, timeout: int = 60, attempts: int = 2) -> BillCurve:
    import requests

    year = year or date.today().year
    url = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
           f"daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
           f"&field_tdr_date_value={year}&page&_format=csv")
    # treasury.gov is slow (15-20 s is normal), so allow a long read and one retry
    for attempt in range(attempts):
        try:
            r = requests.get(url, timeout=timeout)
            r.raise_for_status()
            break
        except requests.RequestException:
            if attempt == attempts - 1:
                raise
    return BillCurve(parse_treasury_csv(r.text), source="US Treasury par yield curve")


CACHE_PATH = Path("data/last_curve.json")
CACHE_MAX_AGE_DAYS = 14


def _save_cache(curve: BillCurve, path: Path, today: date) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"fetched": today.isoformat(), "points": {str(d): y for d, y in curve.points}}))


def _load_cache(path: Path, today: date) -> BillCurve | None:
    """The last good Treasury curve, if it is recent enough to still be a fair benchmark."""
    try:
        d = json.loads(path.read_text())
        fetched = date.fromisoformat(d["fetched"])
        if (today - fetched).days > CACHE_MAX_AGE_DAYS:
            return None
        return BillCurve({int(k): float(v) for k, v in d["points"].items()},
                         source=f"US Treasury par yield curve (saved {fetched.isoformat()})")
    except Exception:
        return None


def load_curve(cfg: dict, live: bool = False, cache_path: Path = CACHE_PATH, today: date | None = None) -> BillCurve:
    """Static override wins; then live Treasury (saved for later); then the last saved Treasury curve
    (up to 14 days old); then the flat default, which the send gates refuse."""
    today = today or date.today()
    static = cfg.get("bill_curve")
    if static:
        return BillCurve({int(k): float(v) for k, v in static.items()}, source="config override")
    if live:
        try:
            curve = fetch_treasury_curve()
            _save_cache(curve, cache_path, today)
            return curve
        except Exception as exc:
            cached = _load_cache(cache_path, today)
            if cached:
                log.warning("Treasury curve unavailable (%s); using the saved curve from %s", exc, cached.source)
                return cached
            log.warning("Treasury curve unavailable (%s); using flat default", exc)
    return flat_curve(cfg["risk_free_default"])
