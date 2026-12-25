"""Import OHLC history from a CSV so you can replay futures (e.g. NinjaTrader
NQ/MNQ exports) and go further back than MFP's own history.

Heads up, surfaced in the UI: CME futures (NQ) and the MFP NAS100 perp are not
the same price — NQ trades at the futures premium over the index (roughly +150
pts in late 2026, and it drifts). Replaying futures data is great for screen
time and structure; it is not a tick-exact rebuild of your MFP fills.

Accepts the common shapes:
  - NinjaTrader: `yyyyMMdd HHmmss;open;high;low;close;volume`
  - CSV with headers: Date,Time,Open,High,Low,Close[,Volume] or a single
    datetime/timestamp column plus o,h,l,c.
Delimiter (',' ';' tab) and header presence are auto-detected.
"""
from __future__ import annotations
import csv
import io
from datetime import datetime, timezone

from .sim import Candle


def parse_csv(text: str) -> list[Candle]:
    text = text.lstrip("\ufeff")
    sample = text[:4096]
    delim = ";" if sample.count(";") > sample.count(",") else \
            ("\t" if "\t" in sample and sample.count("\t") > sample.count(",") else ",")
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    rows = [r for r in rows if r and any(c.strip() for c in r)]
    if not rows:
        return []
    header = _looks_like_header(rows[0])
    idx = _column_map(rows[0]) if header else None
    out: list[Candle] = []
    for r in rows[1:] if header else rows:
        c = _row_to_candle(r, idx)
        if c:
            out.append(c)
    out.sort(key=lambda c: c.t)
    # drop exact-duplicate timestamps (keep last)
    dedup: dict[int, Candle] = {}
    for c in out:
        dedup[c.t] = c
    return [dedup[t] for t in sorted(dedup)]


def group_by_day(candles: list[Candle]) -> dict:
    days: dict = {}
    for c in candles:
        days.setdefault(c.day, []).append(c)
    return days


def _looks_like_header(row: list[str]) -> bool:
    joined = " ".join(row).lower()
    return any(w in joined for w in ("open", "close", "date", "time", "high"))


def _column_map(header: list[str]) -> dict:
    h = [c.strip().lower() for c in header]
    def find(*names):
        for n in names:
            if n in h:
                return h.index(n)
        return None
    return {
        "datetime": find("datetime", "timestamp", "time") if find("date") is None else None,
        "date": find("date"),
        "time": find("time"),
        "o": find("open", "o"), "h": find("high", "h"),
        "l": find("low", "l"), "c": find("close", "c"),
    }


def _row_to_candle(r: list[str], idx) -> Candle | None:
    try:
        if idx is None:  # positional: dt;o;h;l;c  OR  date;time;o;h;l;c
            if len(r) >= 6 and not _is_number(r[1]):
                t = _parse_dt(r[0] + " " + r[1]); o, h, l, c = r[2], r[3], r[4], r[5]
            else:
                t = _parse_dt(r[0]); o, h, l, c = r[1], r[2], r[3], r[4]
        else:
            if idx.get("date") is not None and idx.get("time") is not None:
                t = _parse_dt(r[idx["date"]] + " " + r[idx["time"]])
            elif idx.get("datetime") is not None:
                t = _parse_dt(r[idx["datetime"]])
            else:
                t = _parse_dt(r[idx["date"]])
            o, h, l, c = r[idx["o"]], r[idx["h"]], r[idx["l"]], r[idx["c"]]
        return Candle(t=t, o=float(o), h=float(h), l=float(l), c=float(c))
    except (ValueError, IndexError, TypeError):
        return None


def _is_number(s: str) -> bool:
    try:
        float(s); return True
    except ValueError:
        return False


def _parse_dt(s: str) -> int:
    s = s.strip().replace("T", " ")
    if s.isdigit():
        v = int(s)
        return int(v / 1000) if v > 1e12 else v
    fmts = ("%Y%m%d %H%M%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
            "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%Y%m%d", "%Y-%m-%d")
    for f in fmts:
        try:
            return int(datetime.strptime(s, f).replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            continue
    raise ValueError(f"unparseable datetime: {s!r}")
