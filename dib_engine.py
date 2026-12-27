"""Core engine for the NSE Daily Double Inside Bar (F&O) dashboard.

- SQLite price store seeded from official NSE Bhavcopy archives
- Strict 3-candle Daily Double Inside Bar scan on completed daily candles
- F&O stock universe from NSE official fo_mktlots.csv intersected with EQUITY_L.csv
- Corporate-action verification via NSE Historical MCP get_corporate_actions
- Live Bhavcopy fetch + dataset rebuild for the web UI
"""
from __future__ import annotations

import calendar as _calendar
import csv
import io
import json
import math
import os
import sqlite3
import threading
import time
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

try:
    from zoneinfo import ZoneInfo

    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone(timedelta(hours=5, minutes=30), name="IST")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DIB_DATA_DIR", str(BASE_DIR / "data")))
REF_DIR = DATA_DIR / "reference"
STATIC_DIR = BASE_DIR / "static"
DB_PATH = Path(os.environ.get("DIB_DB_PATH", str(DATA_DIR / "dib.db")))
# History window (months back from the latest completed session). This 1-year edition uses 12.
WINDOW_MONTHS = max(1, int(os.environ.get("DIB_WINDOW_MONTHS", "12")))
HOLIDAY_URL = "https://www.nseindia.com/api/holiday-master?type=trading"
FO_URL = "https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv"
EQUITY_L_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
BHAV_URL = (
    "https://nsearchives.nseindia.com/content/cm/"
    "BhavCopy_NSE_CM_0_0_0_{yyyymmdd}_F_0000.csv.zip"
)
MCP_URL = "https://mcp.nseindia.in/bhavcopy/cm/mcp"

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ARCHIVE_HEADERS = {"User-Agent": BROWSER_UA, "Accept": "*/*"}
NSE_WEB_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}
MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "User-Agent": BROWSER_UA,
    "Origin": "https://mcp.nseindia.in",
    "Referer": "https://mcp.nseindia.in/",
}

CA_FROM_DEFAULT = "2026-08-20"
CA_TO_DEFAULT = "2026-12-31"
DISTORTING_TYPES = {"SPLIT", "BONUS"}
DISTORTING_WORDS = (
    "SPLIT",
    "BONUS",
    "DEMERGER",
    "CAPITAL REDUCTION",
    "SUB-DIVISION",
    "SUB DIVISION",
)


# ---------------------------------------------------------------------------
# Time / date helpers
# ---------------------------------------------------------------------------
def now_ist() -> datetime:
    return datetime.now(IST)


def now_iso() -> str:
    return now_ist().replace(microsecond=0).isoformat()


def today_ist_str() -> str:
    return now_ist().date().isoformat()


def parse_date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def add_months(d: date, months: int) -> date:
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    day = min(d.day, _calendar.monthrange(y, m)[1])
    return date(y, m, day)


def fmt_date(s: str) -> str:
    """2026-12-28 -> 28 Dec 2026"""
    if not s:
        return ""
    try:
        d = parse_date(s)
        return f"{d.day} {d.strftime('%b %Y')}"
    except Exception:
        return s


def fmt_long(s: str) -> str:
    """2026-12-28 -> 28 December 2026"""
    if not s:
        return ""
    try:
        d = parse_date(s)
        return f"{d.day} {d.strftime('%B %Y')}"
    except Exception:
        return s


def fmt_weekday_long(s: str) -> str:
    """2026-12-28 -> Monday, 28 December 2026"""
    if not s:
        return ""
    try:
        d = parse_date(s)
        return f"{d.strftime('%A')}, {d.day} {d.strftime('%B %Y')}"
    except Exception:
        return s


def fmt_datetime_ist(dt: datetime | None = None) -> str:
    dt = dt or now_ist()
    return dt.astimezone(IST).strftime("%d %b %Y, %H:%M IST")


# ---------------------------------------------------------------------------
# DB schema / helpers
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    series TEXT NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL DEFAULT 0,
    prev_close REAL,
    PRIMARY KEY (symbol, date)
);
CREATE INDEX IF NOT EXISTS idx_prices_date ON prices(date);

CREATE TABLE IF NOT EXISTS sessions (
    date TEXT PRIMARY KEY,
    source TEXT,
    rows INTEGER,
    fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS equity_master (
    symbol TEXT PRIMARY KEY,
    name TEXT,
    series TEXT,
    isin TEXT,
    date_listing TEXT
);

CREATE TABLE IF NOT EXISTS fo_symbols (
    symbol TEXT PRIMARY KEY,
    underlying TEXT
);

CREATE TABLE IF NOT EXISTS ca_fetch (
    symbol TEXT NOT NULL,
    from_date TEXT NOT NULL,
    to_date TEXT NOT NULL,
    ok INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    payload TEXT,
    fetched_at TEXT,
    PRIMARY KEY (symbol, from_date, to_date)
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = str(db_path or DB_PATH)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def get_meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row["value"])
    except Exception:
        return row["value"]


def set_meta(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )
    conn.commit()


def get_holidays(conn: sqlite3.Connection) -> dict[str, str]:
    raw = get_meta(conn, "market_holidays", []) or []
    out = {}
    for item in raw:
        if isinstance(item, dict) and item.get("date"):
            out[item["date"]] = item.get("description", "")
    return out


def refresh_holidays(conn: sqlite3.Connection, timeout: int = 20) -> dict:
    """Fetch NSE trading holidays and merge into stored list (never drops old dates)."""
    try:
        r = requests.get(HOLIDAY_URL, headers=NSE_WEB_HEADERS, timeout=timeout)
        r.raise_for_status()
        j = r.json()
        cm = j.get("CM") or []
        fresh = {}
        for item in cm:
            try:
                d = datetime.strptime(str(item.get("tradingDate", "")).strip(), "%d-%b-%Y").date().isoformat()
            except Exception:
                continue
            fresh[d] = item.get("description") or ""
        if not fresh:
            raise RuntimeError("NSE holiday API returned no CM holidays")
        existing = {h["date"]: h for h in (get_meta(conn, "market_holidays", []) or []) if isinstance(h, dict)}
        for d, desc in fresh.items():
            existing[d] = {"date": d, "description": desc}
        merged = sorted(existing.values(), key=lambda x: x["date"])
        set_meta(conn, "market_holidays", merged)
        set_meta(conn, "holidays_updated_at", now_iso())
        return {"ok": True, "count": len(merged), "fresh": len(fresh)}
    except Exception as e:
        return {"ok": False, "error": str(e)[:240], "count": len(get_holidays(conn))}


def is_trading_day(conn: sqlite3.Connection, d: date) -> bool:
    if d.weekday() >= 5:
        return False
    return d.isoformat() not in get_holidays(conn)


def next_trading_day(conn: sqlite3.Connection, d_str: str) -> str:
    d = parse_date(d_str) + timedelta(days=1)
    for _ in range(40):
        if is_trading_day(conn, d):
            return d.isoformat()
        d += timedelta(days=1)
    return d.isoformat()


def trading_days_between(conn: sqlite3.Connection, start: str, end: str) -> list[str]:
    d = parse_date(start)
    e = parse_date(end)
    out = []
    while d <= e:
        if is_trading_day(conn, d):
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# Reference data: F&O stock list + equity master + holidays
# ---------------------------------------------------------------------------
def _write_bytes_if_valid(path: Path, content: bytes, min_size: int = 500) -> bool:
    if content and len(content) >= min_size:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return True
    return False


def _http_get(url: str, headers: dict, timeout: int = 30):
    return requests.get(url, headers=headers, timeout=timeout)


def parse_equity_l(path: Path) -> list[dict]:
    out = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        rdr = csv.DictReader(f)
        for raw in rdr:
            row = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
            sym = row.get("SYMBOL", "")
            name = row.get("NAME OF COMPANY", "")
            if not sym or sym.upper() == "SYMBOL":
                continue
            out.append(
                {
                    "symbol": sym,
                    "name": name,
                    "series": row.get("SERIES", ""),
                    "isin": row.get("ISIN NUMBER", ""),
                    "date_listing": row.get("DATE OF LISTING", ""),
                }
            )
    return out


def parse_fo_mktlots(path: Path) -> dict[str, str]:
    """Return symbol -> underlying for individual stock derivatives (excludes indices)."""
    mapping = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    for r in rows[1:]:
        if len(r) < 2:
            continue
        underlying = (r[0] or "").strip()
        symbol = (r[1] or "").strip()
        if not symbol or symbol.lower() == "symbol":
            continue
        if "derivatives on individual" in underlying.lower():
            continue
        mapping[symbol] = underlying
    return mapping


def refresh_reference(conn: sqlite3.Connection, fetch: bool = True, timeout: int = 30) -> dict:
    """Refresh EQUITY_L.csv, fo_mktlots.csv and load equity_master / fo_symbols tables.

    Falls back to previously saved reference files if the network fails.
    """
    REF_DIR.mkdir(parents=True, exist_ok=True)
    fo_path = REF_DIR / "fo_mktlots.csv"
    eq_path = REF_DIR / "EQUITY_L.csv"
    result = {"ok": True, "downloaded": [], "errors": []}
    if fetch:
        for url, path, min_size in (
            (EQUITY_L_URL, eq_path, 10000),
            (FO_URL, fo_path, 10000),
        ):
            try:
                r = _http_get(url, ARCHIVE_HEADERS, timeout=timeout)
                if r.status_code == 200 and _write_bytes_if_valid(path, r.content, min_size):
                    result["downloaded"].append(path.name)
                else:
                    result["errors"].append(f"{path.name}: HTTP {r.status_code} ({len(r.content)} bytes)")
            except Exception as e:
                result["errors"].append(f"{path.name}: {str(e)[:160]}")
    if not eq_path.exists() or not fo_path.exists():
        result["ok"] = False
        result["errors"].append("reference files missing")
        return result

    try:
        equity_rows = parse_equity_l(eq_path)
        fo_map = parse_fo_mktlots(fo_path)
        master = {r["symbol"]: r for r in equity_rows}
        fo_map = {s: u for s, u in fo_map.items() if s in master}
        if len(equity_rows) < 1000 or len(fo_map) < 50:
            raise RuntimeError(f"unexpected reference sizes: equity={len(equity_rows)} fo={len(fo_map)}")
        with conn:
            conn.executemany(
                "INSERT INTO equity_master(symbol, name, series, isin, date_listing) "
                "VALUES(:symbol, :name, :series, :isin, :date_listing) "
                "ON CONFLICT(symbol) DO UPDATE SET name=excluded.name, series=excluded.series, "
                "isin=excluded.isin, date_listing=excluded.date_listing",
                equity_rows,
            )
            conn.execute("DELETE FROM fo_symbols")
            conn.executemany(
                "INSERT INTO fo_symbols(symbol, underlying) VALUES(?, ?)",
                sorted(fo_map.items()),
            )
        set_meta(conn, "fo_updated_at", now_iso())
        set_meta(conn, "equity_master_count", len(equity_rows))
        set_meta(conn, "fo_count", len(fo_map))
        result.update({"equity_rows": len(equity_rows), "fo_symbols": len(fo_map)})
    except Exception as e:
        result["ok"] = False
        result["errors"].append(str(e)[:240])
    return result


# ---------------------------------------------------------------------------
# Bhavcopy download / parse / store
# ---------------------------------------------------------------------------
def _valid_ohlc(o: float, h: float, l: float, c: float) -> bool:
    if not all(isinstance(x, (int, float)) and math.isfinite(x) and x > 0 for x in (o, h, l, c)):
        return False
    if h < l:
        return False
    eps = 1e-7
    if o > h * (1 + eps) or o < l * (1 - eps) or c > h * (1 + eps) or c < l * (1 - eps):
        return False
    return True


def _fnum(v, default=None):
    try:
        if v is None or str(v).strip() == "":
            return default
        x = float(str(v).replace(",", "").strip())
        return x if math.isfinite(x) else default
    except Exception:
        return default


def download_bhavcopy(conn: sqlite3.Connection, target_date: str, timeout: int = 60) -> dict:
    """Download one daily Bhavcopy zip and parse mainboard EQ/BE rows for our equity master."""
    ds = target_date.replace("-", "")
    url = BHAV_URL.format(yyyymmdd=ds)
    last = None
    for attempt in range(3):
        try:
            r = requests.get(url, headers=ARCHIVE_HEADERS, timeout=timeout)
            if r.status_code == 404:
                return {"ok": False, "status": "not_published", "http": 404, "date": target_date}
            if r.status_code != 200:
                last = f"HTTP {r.status_code}"
                time.sleep(1.5 * (attempt + 1))
                continue
            try:
                z = zipfile.ZipFile(io.BytesIO(r.content))
                names = [n for n in z.namelist() if n.lower().endswith(".csv")]
                if not names:
                    return {"ok": False, "status": "no_csv", "date": target_date}
                text = z.read(names[0]).decode("utf-8-sig", errors="replace")
            except Exception as e:
                return {"ok": False, "status": "bad_zip", "error": str(e)[:200], "date": target_date}

            rdr = csv.DictReader(io.StringIO(text))
            total = 0
            trade_dates = Counter()
            chosen: dict[str, dict] = {}
            master_syms = {row["symbol"] for row in conn.execute("SELECT symbol FROM equity_master")}
            priority = {"EQ": 0, "BE": 1}
            for raw in rdr:
                total += 1
                td = (raw.get("TradDt") or "").strip()
                if td:
                    trade_dates[td] += 1
                sym = (raw.get("TckrSymb") or "").strip()
                if not sym or sym not in master_syms:
                    continue
                series = (raw.get("SctySrs") or "").strip().upper()
                if series not in priority:
                    continue  # BL / SM / ST / etc. are not mainboard EQ/BE candles
                o = _fnum(raw.get("OpnPric"))
                h = _fnum(raw.get("HghPric"))
                l = _fnum(raw.get("LwPric"))
                c = _fnum(raw.get("ClsPric"))
                if not _valid_ohlc(o, h, l, c):
                    continue
                vol = _fnum(raw.get("TtlTradgVol"), 0.0) or 0.0
                row = {
                    "symbol": sym,
                    "date": td or target_date,
                    "series": series,
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": vol,
                    "prev_close": _fnum(raw.get("PrvsClsgPric")),
                }
                prev = chosen.get(sym)
                if prev is None or priority[series] < priority.get(prev["series"], 99):
                    chosen[sym] = row
            if not trade_dates:
                return {"ok": False, "status": "empty_csv", "date": target_date}
            trade_date = trade_dates.most_common(1)[0][0]
            rows = sorted(chosen.values(), key=lambda x: x["symbol"])
            if len(rows) < 500:
                return {
                    "ok": False,
                    "status": "too_few_rows",
                    "date": target_date,
                    "trade_date": trade_date,
                    "rows": len(rows),
                    "total_csv_rows": total,
                }
            return {
                "ok": True,
                "status": "ok",
                "date": target_date,
                "trade_date": trade_date,
                "rows": rows,
                "total_csv_rows": total,
                "url": url,
            }
        except Exception as e:
            last = repr(e)
            time.sleep(1.5 * (attempt + 1))
    return {"ok": False, "status": "error", "error": str(last)[:200], "date": target_date}


def store_session(conn: sqlite3.Connection, trade_date: str, rows: list[dict], source: str = "nse_bhavcopy") -> None:
    with conn:
        conn.execute("DELETE FROM prices WHERE date=?", (trade_date,))
        conn.executemany(
            "INSERT INTO prices(symbol, date, series, open, high, low, close, volume, prev_close) "
            "VALUES(:symbol, :date, :series, :open, :high, :low, :close, :volume, :prev_close)",
            rows,
        )
        conn.execute(
            "INSERT INTO sessions(date, source, rows, fetched_at) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(date) DO UPDATE SET source=excluded.source, rows=excluded.rows, "
            "fetched_at=excluded.fetched_at",
            (trade_date, source, len(rows), now_iso()),
        )


def insert_reference_rows_for_date(conn: sqlite3.Connection, trade_date: str) -> int:
    return conn.execute("SELECT COUNT(*) c FROM prices WHERE date=?", (trade_date,)).fetchone()["c"]


# ---------------------------------------------------------------------------
# MCP corporate actions
# ---------------------------------------------------------------------------
class MCPError(RuntimeError):
    pass


def fetch_corporate_actions(symbol: str, from_date: str, to_date: str, timeout: int = 60, retries: int = 4):
    last = None
    payload = {
        "jsonrpc": "2.0",
        "id": 11,
        "method": "tools/call",
        "params": {
            "name": "get_corporate_actions",
            "arguments": {"symbol": symbol, "fromDate": from_date, "toDate": to_date},
        },
    }
    for attempt in range(retries):
        s = None
        try:
            s = requests.Session()
            s.headers.update(MCP_HEADERS)
            init_payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "nse-dib-web", "version": "1.0"},
                },
            }
            s.post(MCP_URL, json=init_payload, timeout=30)
            r = s.post(MCP_URL, json=payload, timeout=timeout)
            if r.status_code == 200:
                j = r.json()
                if "error" in j:
                    raise MCPError("MCP error: " + str(j["error"])[:200])
                res = j.get("result", {})
                txt = ""
                if res.get("content"):
                    txt = res["content"][0].get("text", "")
                if res.get("isError"):
                    raise MCPError("MCP tool error: " + txt[:200])
                parsed = json.loads(txt)
                if parsed.get("error"):
                    raise MCPError("MCP result error: " + str(parsed.get("error"))[:200])
                if parsed.get("warning"):
                    raise MCPError("MCP warning: " + str(parsed.get("warning"))[:200])
                actions = parsed.get("actions")
                if actions is None:
                    raise MCPError("MCP response has no actions field")
                return actions, parsed
            last = f"HTTP {r.status_code}: {r.text[:160]}"
        except Exception as e:
            last = str(e)[:240]
        time.sleep(min(2.0 * (attempt + 1), 10.0))
    raise MCPError(f"get_corporate_actions failed for {symbol}: {last}")


def ensure_ca_coverage(conn: sqlite3.Connection, cands: list[dict], fetch: bool = True, progress=None) -> dict:
    """Make sure CA cache covers [min pattern date, max watchlist date] for every candidate symbol."""
    needed = {}
    for c in cands:
        need = needed.setdefault(c["symbol"], [c["mother_date"], c["watchlist_date"]])
        if c["mother_date"] < need[0]:
            need[0] = c["mother_date"]
        if c["watchlist_date"] > need[1]:
            need[1] = c["watchlist_date"]

    stats = {"symbols_needed": len(needed), "fetched": 0, "failed": 0, "errors": [], "covered": 0}
    if not needed:
        return stats

    cached = defaultdict(list)
    for row in conn.execute("SELECT symbol, from_date, to_date, payload FROM ca_fetch WHERE ok=1"):
        cached[row["symbol"]].append(row)

    today = now_ist().date()
    for i, (sym, (mn, mx)) in enumerate(sorted(needed.items())):
        recs = cached.get(sym, [])
        covered = any(r["from_date"] <= mn and r["to_date"] >= mx for r in recs)
        if covered:
            stats["covered"] += 1
            continue
        if not fetch:
            continue
        from_date = mn
        to_date = max(mx, (today + timedelta(days=365)).isoformat())
        if progress:
            progress(f"Checking corporate actions for {sym} ({i + 1}/{len(needed)})")
        try:
            actions, parsed = fetch_corporate_actions(sym, from_date, to_date)
            with conn:
                conn.execute(
                    "INSERT INTO ca_fetch(symbol, from_date, to_date, ok, error, payload, fetched_at) "
                    "VALUES(?, ?, ?, 1, NULL, ?, ?) "
                    "ON CONFLICT(symbol, from_date, to_date) DO UPDATE SET ok=1, error=NULL, "
                    "payload=excluded.payload, fetched_at=excluded.fetched_at",
                    (sym, from_date, to_date, json.dumps(actions, ensure_ascii=False), now_iso()),
                )
            cached[sym].append(
                {"symbol": sym, "from_date": from_date, "to_date": to_date,
                 "payload": json.dumps(actions, ensure_ascii=False)}
            )
            stats["fetched"] += 1
            stats["covered"] += 1
        except Exception as e:
            stats["failed"] += 1
            err = str(e)[:240]
            stats["errors"].append({"symbol": sym, "error": err})
            with conn:
                conn.execute(
                    "INSERT INTO ca_fetch(symbol, from_date, to_date, ok, error, payload, fetched_at) "
                    "VALUES(?, ?, ?, 0, ?, NULL, ?) "
                    "ON CONFLICT(symbol, from_date, to_date) DO UPDATE SET ok=0, error=excluded.error, "
                    "fetched_at=excluded.fetched_at",
                    (sym, from_date, to_date, err, now_iso()),
                )
        time.sleep(0.12)
    return stats


def _is_distorting(action: dict) -> bool:
    at = str(action.get("actionType") or "").upper()
    purpose = str(action.get("purpose") or "").upper()
    return at in DISTORTING_TYPES or any(w in purpose for w in DISTORTING_WORDS)


def _action_desc(a: dict) -> str:
    return (
        f"{a.get('exDate')} {a.get('actionType')}: {a.get('purpose')} "
        f"(adjustmentFactor={a.get('adjustmentFactor')})"
    )


def apply_ca_rules(conn: sqlite3.Connection, cands: list[dict]) -> dict:
    """Apply split/bonus corporate-action rules to candidate formations.

    - Exclude a formation only if a price-adjusting CA (split/bonus/demerger etc.) has
      ex-date on IB1 or IB2.
    - Retain & note other CAs on any pattern/watchlist date.
    - Mark VERIFIED only when a cached CA fetch record covers the formation dates.
    """
    cached = defaultdict(list)
    for row in conn.execute("SELECT symbol, from_date, to_date, payload FROM ca_fetch WHERE ok=1"):
        try:
            actions = json.loads(row["payload"] or "[]")
        except Exception:
            actions = []
        cached[row["symbol"]].append(
            {"from_date": row["from_date"], "to_date": row["to_date"], "actions": actions}
        )

    valid, excluded, flags = [], [], []
    seen_flag_keys = set()
    verified = 0

    for c in cands:
        sym = c["symbol"]
        records = cached.get(sym, [])
        needed_from = c["mother_date"]
        needed_to = c["watchlist_date"]
        covering = [r for r in records if r["from_date"] <= needed_from and r["to_date"] >= needed_to]
        status = "VERIFIED" if covering else "UNVERIFIED"

        # Union of actions from all cached fetches for this symbol (deduped)
        acts = []
        seen_actions = set()
        for r in records:
            for a in r["actions"]:
                key = (
                    a.get("exDate"), str(a.get("actionType") or "").upper(),
                    a.get("purpose"), a.get("adjustmentFactor"),
                )
                if key in seen_actions:
                    continue
                seen_actions.add(key)
                acts.append(a)

        notes = []
        dist_actions = []
        ib_other = []
        m_actions = []
        wl_actions = []
        for a in acts:
            ex = a.get("exDate")
            if ex == c["ib1_date"]:
                role = "IB1"
            elif ex == c["ib2_date"]:
                role = "IB2"
            elif ex == c["mother_date"]:
                role = "M"
            elif ex == c["watchlist_date"]:
                role = "Watchlist"
            else:
                continue
            dist = _is_distorting(a)
            if role in ("IB1", "IB2"):
                if dist:
                    dist_actions.append(role + ": " + _action_desc(a))
                    treatment = "Excluded (price-adjusting CA on inside-bar ex-date)"
                else:
                    ib_other.append(role + ": " + _action_desc(a))
                    treatment = "Retained (non-price-adjusting CA on inside-bar day; noted)"
            elif role == "M":
                m_actions.append(_action_desc(a))
                treatment = (
                    "Retained (price-adjusting CA on Mother day; M, IB1, IB2 all post-adjustment)"
                    if dist
                    else "Retained (CA on Mother day; noted)"
                )
            else:
                wl_actions.append(_action_desc(a))
                treatment = (
                    "Retained (price-adjusting CA on watchlist day; pattern candles are "
                    "pre-adjustment and internally consistent; flagged)"
                    if dist
                    else "Retained (CA on watchlist day; noted)"
                )
            key = (c["watchlist_date"], sym, role, ex, a.get("actionType"), a.get("purpose"))
            if key not in seen_flag_keys:
                seen_flag_keys.add(key)
                flags.append(
                    {
                        "watchlist_date": c["watchlist_date"],
                        "formation_date": c["formation_date"],
                        "symbol": sym,
                        "company_name": c["company_name"],
                        "role": role,
                        "ex_date": ex,
                        "action_type": a.get("actionType"),
                        "adjustment_factor": a.get("adjustmentFactor"),
                        "purpose": a.get("purpose"),
                        "treatment": treatment,
                    }
                )

        if status == "VERIFIED":
            verified += 1
        else:
            notes.append("CA_UNVERIFIED: corporate-action lookup not available for these dates")
        if dist_actions:
            notes.append("EXCLUDED - split/bonus/price-adjusting CA on IB day: " + "; ".join(dist_actions))
        if ib_other:
            notes.append("CA on IB day (retained): " + "; ".join(ib_other))
        if m_actions:
            notes.append("CA on Mother day (retained): " + "; ".join(m_actions))
        if wl_actions:
            notes.append("CA on watchlist day (retained): " + "; ".join(wl_actions))

        c2 = dict(c)
        c2["ca_status"] = status
        c2["ca_notes"] = "; ".join(notes)
        if dist_actions:
            c2["exclusion_reason"] = (
                "Split/bonus/price-adjusting corporate action on IB1 or IB2 ex-date: "
                + "; ".join(dist_actions)
            )
            excluded.append(c2)
        else:
            valid.append(c2)

    valid.sort(key=lambda x: (x["watchlist_date"], x["symbol"]))
    excluded.sort(key=lambda x: (x["watchlist_date"], x["symbol"]))
    flags.sort(key=lambda x: (x["ex_date"] or "", x["watchlist_date"], x["symbol"], x["role"]))
    return {
        "valid": valid,
        "excluded": excluded,
        "flags": flags,
        "ca_verified_formations": verified,
        "ca_unverified_formations": len(cands) - verified,
    }


# ---------------------------------------------------------------------------
# Price loading / raw pattern scan
# ---------------------------------------------------------------------------
def load_prices_and_sessions(conn: sqlite3.Connection):
    sessions = [r["date"] for r in conn.execute("SELECT date FROM sessions ORDER BY date")]
    by_symbol: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in conn.execute(
        "SELECT symbol, date, series, open, high, low, close, volume, prev_close FROM prices"
    ):
        if _valid_ohlc(float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])):
            by_symbol[r["symbol"]][r["date"]] = {
                "series": r["series"],
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": float(r["volume"] or 0),
            }
    return sessions, by_symbol


def scan_raw(conn: sqlite3.Connection) -> dict:
    sessions, prices = load_prices_and_sessions(conn)
    fo_rows = list(conn.execute("SELECT symbol, underlying FROM fo_symbols ORDER BY symbol"))
    fo_symbols = [r["symbol"] for r in fo_rows]
    master = {
        r["symbol"]: {"name": r["name"], "series": r["series"], "isin": r["isin"]}
        for r in conn.execute("SELECT symbol, name, series, isin FROM equity_master")
    }
    if not sessions:
        return {
            "cands": [], "sessions": [], "latest": None, "window_start": None,
            "hist_watchlist_dates": [], "watchlist_dates": [], "formation_dates": [],
            "next_session": None, "fo_symbols": fo_symbols, "prices": prices, "master": master,
        }
    cal_idx = {d: i for i, d in enumerate(sessions)}
    latest = sessions[-1]
    latest_date = parse_date(latest)
    window_start = add_months(latest_date, -WINDOW_MONTHS).isoformat()
    hist_wl = [d for d in sessions if window_start <= d <= latest]
    next_session = next_trading_day(conn, latest)
    watchlist_dates = hist_wl + [next_session]
    # formation date for each watchlist date, and inverse lookup
    prev_map = {sessions[i]: sessions[i - 1] for i in range(1, len(sessions))}
    formation_by_wl = {}
    wl_for_formation = {}
    for w in watchlist_dates:
        if w == next_session:
            fd = latest
        else:
            fd = prev_map.get(w)
        if fd:
            formation_by_wl[w] = fd
            wl_for_formation[fd] = w
    formation_dates = sorted(wl_for_formation)
    formation_set = set(formation_dates)
    watchlist_set = set(watchlist_dates)

    cands = []
    for sym in fo_symbols:
        sdata = prices.get(sym, {})
        if len(sdata) < 3:
            continue
        name = (master.get(sym) or {}).get("name") or sym
        for k, d2 in enumerate(sessions):
            if k < 2 or d2 not in formation_set:
                continue
            dM, d1 = sessions[k - 2], sessions[k - 1]
            if dM not in sdata or d1 not in sdata or d2 not in sdata:
                continue
            M, I1, I2 = sdata[dM], sdata[d1], sdata[d2]
            mh, ml = M["high"], M["low"]
            h1, l1 = I1["high"], I1["low"]
            h2, l2 = I2["high"], I2["low"]
            # Strict Double Inside Bar: no equality, no gaps
            if not (h1 < mh and l1 > ml and h2 < h1 and l2 > l1):
                continue
            wd = wl_for_formation.get(d2)
            if wd is None or wd not in watchlist_set:
                continue
            mr = mh - ml
            r1 = h1 - l1
            r2 = h2 - l2
            cands.append(
                {
                    "watchlist_date": wd,
                    "formation_date": d2,
                    "symbol": sym,
                    "company_name": name,
                    "series": I2["series"],
                    "mother_date": dM,
                    "mother_open": M["open"],
                    "mother_high": mh,
                    "mother_low": ml,
                    "mother_close": M["close"],
                    "mother_volume": M["volume"],
                    "ib1_date": d1,
                    "ib1_open": I1["open"],
                    "ib1_high": h1,
                    "ib1_low": l1,
                    "ib1_close": I1["close"],
                    "ib1_volume": I1["volume"],
                    "ib2_date": d2,
                    "ib2_open": I2["open"],
                    "ib2_high": h2,
                    "ib2_low": l2,
                    "ib2_close": I2["close"],
                    "ib2_volume": I2["volume"],
                    "mother_range": round(mr, 4),
                    "ib1_range": round(r1, 4),
                    "ib2_range": round(r2, 4),
                    "ib1_contraction_pct": (mr - r1) / mr * 100.0,
                    "ib2_contraction_pct": (r1 - r2) / r1 * 100.0,
                    "ib1_range_pct_of_mother": r1 / mr * 100.0,
                    "ib2_range_pct_of_ib1": r2 / r1 * 100.0,
                }
            )
    cands.sort(key=lambda x: (x["watchlist_date"], x["symbol"]))
    return {
        "cands": cands,
        "sessions": sessions,
        "latest": latest,
        "window_start": window_start,
        "hist_watchlist_dates": hist_wl,
        "watchlist_dates": watchlist_dates,
        "formation_dates": formation_dates,
        "formation_by_wl": formation_by_wl,
        "wl_for_formation": wl_for_formation,
        "next_session": next_session,
        "fo_symbols": fo_symbols,
        "prices": prices,
        "master": master,
    }


# ---------------------------------------------------------------------------
# Dataset assembly
# ---------------------------------------------------------------------------
def _clean_formation(c: dict) -> dict:
    """Round derived numbers, keep raw prices/volumes intact."""
    keep_keys = [
        "symbol", "company_name", "formation_date", "watchlist_date", "series",
        "mother_date", "mother_open", "mother_high", "mother_low", "mother_close", "mother_volume",
        "ib1_date", "ib1_open", "ib1_high", "ib1_low", "ib1_close", "ib1_volume",
        "ib2_date", "ib2_open", "ib2_high", "ib2_low", "ib2_close", "ib2_volume",
        "mother_range", "ib1_range", "ib2_range",
        "ib1_contraction_pct", "ib2_contraction_pct",
        "ib1_range_pct_of_mother", "ib2_range_pct_of_ib1",
        "ca_status", "ca_notes",
    ]
    out = {}
    for k in keep_keys:
        v = c.get(k)
        if k in (
            "ib1_contraction_pct", "ib2_contraction_pct",
            "ib1_range_pct_of_mother", "ib2_range_pct_of_ib1",
            "mother_range", "ib1_range", "ib2_range",
        ) and isinstance(v, (int, float)):
            out[k] = round(float(v), 4)
        elif k.endswith("_volume") and isinstance(v, (int, float)):
            out[k] = int(round(float(v)))
        elif isinstance(v, float):
            out[k] = round(v, 4)
        else:
            out[k] = v
    if c.get("exclusion_reason"):
        out["exclusion_reason"] = c["exclusion_reason"]
    return out


def assemble_dataset(conn: sqlite3.Connection, fetch_ca: bool = False, progress=None) -> dict:
    raw = scan_raw(conn)
    cands = raw["cands"]
    ca_stats = {"symbols_needed": 0, "fetched": 0, "failed": 0, "errors": [], "covered": 0}
    if cands:
        ca_stats = ensure_ca_coverage(conn, cands, fetch=fetch_ca, progress=progress)
        if fetch_ca:
            # scan_raw results are still valid; only CA cache changed
            pass
    ca = apply_ca_rules(conn, cands)
    valid = ca["valid"]
    excluded = ca["excluded"]
    flags = ca["flags"]

    sessions = raw["sessions"]
    latest = raw["latest"]
    hist_wl = raw["hist_watchlist_dates"]
    watchlist_dates = raw["watchlist_dates"]
    formation_by_wl = raw.get("formation_by_wl", {})
    next_session = raw["next_session"]
    fo_symbols = raw["fo_symbols"]
    prices = raw["prices"]
    master = raw["master"]

    by_wl = defaultdict(list)
    for c in valid:
        by_wl[c["watchlist_date"]].append(c)
    for wd in watchlist_dates:
        by_wl[wd].sort(key=lambda x: x["symbol"])

    counts = {wd: len(by_wl.get(wd, [])) for wd in watchlist_dates}
    zero_dates = [wd for wd in watchlist_dates if counts[wd] == 0]
    current_rows = by_wl.get(next_session, [])
    watchlists = []
    for wd in watchlist_dates:
        rows = by_wl.get(wd, [])
        watchlists.append(
            {
                "date": wd,
                "formationDate": formation_by_wl.get(wd),
                "count": len(rows),
                "symbols": [c["symbol"] for c in rows],
                "rows": [_clean_formation(c) for c in rows],
            }
        )

    # Quality / coverage stats for F&O universe
    formation_dates = raw["formation_dates"]
    formation_set = set(formation_dates)
    quality = []
    plus3 = 0
    missing_symbols = []
    for sym in fo_symbols:
        sdata = prices.get(sym, {})
        vd = set(sdata.keys())
        if len(vd) >= 3:
            plus3 += 1
        miss = [d for d in sorted(formation_set) if d not in vd]
        if len(vd) < 3:
            missing_symbols.append({"symbol": sym, "name": (master.get(sym) or {}).get("name") or sym,
                                    "candles": len(vd), "missingFormationSessions": len(miss)})
        elif miss:
            quality.append(
                {
                    "symbol": sym,
                    "name": (master.get(sym) or {}).get("name") or sym,
                    "candles": len(vd),
                    "missingFormationSessions": len(miss),
                    "missingDates": miss,
                    "firstCandle": min(vd),
                }
            )

    version = int(get_meta(conn, "dataset_version", 0) or 0) + 1
    existing_version = get_meta(conn, "current_dataset_meta", None)
    generated = now_ist()
    meta = {
        "version": version,
        "generatedAt": generated.replace(microsecond=0).isoformat(),
        "generatedAtIst": fmt_datetime_ist(generated),
        "dataThrough": latest,
        "dataThroughLabel": fmt_long(latest),
        "dataThroughWeekday": fmt_weekday_long(latest) if latest else "",
        "nextSession": next_session,
        "nextSessionLabel": fmt_long(next_session) if next_session else "",
        "nextSessionWeekday": fmt_weekday_long(next_session) if next_session else "",
        "windowStart": raw["window_start"],
        "windowStartLabel": fmt_long(raw["window_start"]) if raw.get("window_start") else "",
        "windowMonths": WINDOW_MONTHS,
        "historyWatchlistCount": len(hist_wl),
        "watchlistCount": len(watchlist_dates),
        "formationSessions": len(formation_dates),
        "formationWindowStart": formation_dates[0] if formation_dates else None,
        "formationWindowEnd": formation_dates[-1] if formation_dates else None,
        "sessionsTotal": len(sessions),
        "sessionsStart": sessions[0] if sessions else None,
        "sessionsEnd": latest,
        "sessionsStartLabel": fmt_long(sessions[0]) if sessions else "",
        "universeCount": len(fo_symbols),
        "symbolsWithData": plus3,
        "symbolsScanned": plus3,
        "totalFormations": len(valid),
        "uniqueStocks": len({c["symbol"] for c in valid}),
        "zeroStockDates": zero_dates,
        "zeroStockCount": len(zero_dates),
        "nextCount": len(current_rows),
        "caVerifiedFormations": ca["ca_verified_formations"],
        "caUnverifiedFormations": ca["ca_unverified_formations"],
        "caExcluded": len(excluded),
        "caFlagsCount": len(flags),
        "excludedCount": len(excluded),
        "caLastFetch": ca_stats,
        "qualityGaps": quality,
        "qualityInsufficient": missing_symbols,
        "heldBackForCa": False,
        "updateSchedule": "16:00 IST on NSE trading days",
        "universeFilter": "NSE F&O stocks only",
        "sources": [
            "NSE official Bhavcopy archives (daily OHLCV)",
            "NSE official fo_mktlots.csv (F&O stock underlyings)",
            "NSE official EQUITY_L.csv (equity master: names, ISIN, listing date)",
            "NSE Historical MCP get_corporate_actions (split/bonus verification)",
            "NSE holiday-master API (trading holidays)",
        ],
        "disclaimer": "Rules-based historical scan for information only. Not investment advice or a recommendation to trade any security.",
    }

    current = {
        "date": next_session,
        "formationDate": latest,
        "label": fmt_long(next_session) if next_session else "",
        "formationLabel": fmt_long(latest) if latest else "",
        "count": len(current_rows),
        "symbols": [c["symbol"] for c in current_rows],
        "rows": [_clean_formation(c) for c in current_rows],
    }

    dataset = {
        "meta": meta,
        "current": current,
        "watchlists": watchlists,
        "formations": [_clean_formation(c) for c in valid],
        "excluded": [_clean_formation(c) for c in excluded],
        "flags": flags,
        "stats": {
            "countsByDate": counts,
            "histogram": [{"date": wd, "count": counts[wd], "formationDate": formation_by_wl.get(wd)} for wd in watchlist_dates],
            "strongestDay": max(counts.items(), key=lambda kv: kv[1]) if counts else None,
            "zeroDates": zero_dates,
        },
        "quality": {
            "gaps": [
                {k: v for k, v in q.items() if k != "missingDates"} | {"missingDatesCount": len(q["missingDates"])}
                for q in quality
            ],
            "insufficient": missing_symbols,
        },
    }
    # persist version + last build info
    set_meta(conn, "dataset_version", version)
    set_meta(conn, "current_dataset_meta", {k: v for k, v in meta.items() if k not in ("qualityGaps", "qualityInsufficient")})
    dataset["universe"] = [
        {"symbol": sym, "name": (master.get(sym) or {}).get("name") or sym}
        for sym in sorted(fo_symbols)
    ]
    return dataset


def write_dataset(dataset: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    json_text = json.dumps(dataset, ensure_ascii=False, separators=(",", ":"))
    (DATA_DIR / "data.json").write_text(json_text, encoding="utf-8")
    (STATIC_DIR / "data.js").write_text("window.__DIB_DATA__ = " + json_text + ";\n", encoding="utf-8")
    (DATA_DIR / "last_build.json").write_text(
        json.dumps(dataset["meta"], ensure_ascii=False, indent=1), encoding="utf-8"
    )


def rebuild_dataset(conn: sqlite3.Connection, fetch_ca: bool = False, write: bool = True, progress=None) -> dict:
    dataset = assemble_dataset(conn, fetch_ca=fetch_ca, progress=progress)
    if write:
        write_dataset(dataset)
    return dataset


def load_dataset_file() -> dict | None:
    p = DATA_DIR / "data.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Update pipeline
# ---------------------------------------------------------------------------
def update_for_date(conn: sqlite3.Connection, target_date: str, progress=None, refresh_refs: bool = True) -> dict:
    """Fetch one Bhavcopy date, store it and rebuild the dataset.

    Returns dict: ok, status, date, trade_date, rows, sessions, dataset/errors.
    """
    def pg(msg):
        if progress:
            progress(msg)

    result = {"ok": False, "status": "init", "date": target_date, "warnings": [], "errors": []}
    if refresh_refs:
        pg("Refreshing NSE holiday calendar")
        h = refresh_holidays(conn)
        if not h.get("ok"):
            result["warnings"].append("holidays: " + str(h.get("error")))
        pg("Refreshing F&O stock list and equity master")
        ref = refresh_reference(conn, fetch=True)
        if not ref.get("ok"):
            result["warnings"].append("reference: " + "; ".join(ref.get("errors", []))[:300])
        result["reference"] = ref

    pg(f"Downloading NSE Bhavcopy for {fmt_long(target_date)}")
    dl = download_bhavcopy(conn, target_date)
    result["download"] = {k: v for k, v in dl.items() if k != "rows"}
    if not dl.get("ok"):
        result.update({"ok": False, "status": dl.get("status", "download_failed"), "detail": dl})
        if dl.get("status") == "not_published":
            return result
        result["errors"].append(str(dl)[:300])
        return result

    trade_date = dl["trade_date"]
    if trade_date != target_date:
        result["warnings"].append(f"Bhavcopy trade date {trade_date} != requested {target_date}")
    rows = dl["rows"]
    pg(f"Storing {len(rows):,} mainboard EQ/BE rows for {trade_date}")
    store_session(conn, trade_date, rows)
    result["trade_date"] = trade_date
    result["rows"] = len(rows)

    pg("Scanning Double Inside Bar formations and checking corporate actions")
    dataset = assemble_dataset(conn, fetch_ca=True, progress=progress)
    write_dataset(dataset)
    result.update(
        {
            "ok": True,
            "status": "updated",
            "datasetVersion": dataset["meta"]["version"],
            "latestSession": dataset["meta"]["dataThrough"],
            "nextSession": dataset["meta"]["nextSession"],
            "nextCount": dataset["meta"]["nextCount"],
            "totalFormations": dataset["meta"]["totalFormations"],
            "caUnverified": dataset["meta"]["caUnverifiedFormations"],
            "caFailedFetches": dataset["meta"]["caLastFetch"].get("failed", 0),
        }
    )
    return result


def catch_up(conn: sqlite3.Connection, now: datetime | None = None, progress=None, force_today: bool = False) -> dict:
    """Process any completed trading sessions missing from the DB.

    A session becomes eligible after 16:00 IST on that date. Today's session is only attempted
    at/after 16:00 IST (or when force_today=True is passed with allow_before_close).
    """
    now = now or now_ist()
    today = now.date()
    latest_row = conn.execute("SELECT MAX(date) m FROM sessions").fetchone()
    latest = latest_row["m"] if latest_row else None
    if not latest:
        return {"ok": False, "status": "no_sessions", "processed": [], "errors": ["No sessions in DB"]}
    start = (parse_date(latest) + timedelta(days=1)).isoformat()
    candidates = trading_days_between(conn, start, today.isoformat())
    eligible = []
    for d in candidates:
        d_date = parse_date(d)
        if d_date < today or (now.hour, now.minute) >= (16, 0):
            eligible.append(d)
    if not eligible:
        return {
            "ok": True, "status": "up_to_date", "processed": [], "latestSession": latest,
            "today": today.isoformat(),
        }
    processed = []
    errors = []
    not_published = []
    for d in eligible[-12:]:  # safety cap
        res = update_for_date(conn, d, progress=progress)
        if res.get("ok"):
            processed.append({"date": d, "trade_date": res.get("trade_date"), "rows": res.get("rows")})
        elif res.get("status") == "not_published":
            not_published.append(d)
            break
        else:
            errors.append({"date": d, "status": res.get("status"), "detail": res.get("errors")})
            break
    latest_after = conn.execute("SELECT MAX(date) m FROM sessions").fetchone()["m"]
    if processed and not errors:
        status = "updated"
        ok = True
    elif errors:
        status = "error"
        ok = False
    elif not_published:
        status = "waiting_for_bhavcopy"
        ok = False
    else:
        status = "up_to_date"
        ok = True
    return {
        "ok": ok,
        "status": status,
        "processed": processed,
        "not_published": not_published,
        "errors": errors,
        "latestSession": latest_after,
    }


# ---------------------------------------------------------------------------
# Scheduler timing helpers
# ---------------------------------------------------------------------------
def next_scheduled_update(conn: sqlite3.Connection, now: datetime | None = None) -> datetime:
    """Next 16:00 IST on an NSE trading day after `now` (or today 16:00 if still ahead)."""
    now = (now or now_ist()).astimezone(IST)
    d = now.date()
    for _ in range(40):
        if is_trading_day(conn, d):
            target = datetime(d.year, d.month, d.day, 16, 0, 0, tzinfo=IST)
            if target > now:
                return target
        d += timedelta(days=1)
    return now + timedelta(days=1)


if __name__ == "__main__":
    # Convenience CLI: python dib_engine.py [rebuild|catchup]
    cmd = os.sys.argv[1] if len(os.sys.argv) > 1 else "rebuild"
    conn = connect()
    init_schema(conn)
    if cmd == "rebuild":
        ds = rebuild_dataset(conn, fetch_ca=False)
        print("rebuilt:", ds["meta"]["generatedAtIst"], "latest", ds["meta"]["dataThrough"], "formations", ds["meta"]["totalFormations"], "nextCount", ds["meta"]["nextCount"])
    elif cmd == "catchup":
        r = catch_up(conn, progress=print)
        print(json.dumps(r, indent=1, default=str))
    else:
        print("usage: python dib_engine.py [rebuild|catchup]")
