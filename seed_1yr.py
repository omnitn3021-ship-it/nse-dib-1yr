#!/usr/bin/env python3
"""Seed the 1-year DIB Radar database directly from official NSE Bhavcopy archives.

- Reference tables (equity_master, fo_symbols), the NSE MCP corporate-action cache
  (ca_fetch) and the stored NSE holiday list are copied from the existing 3-month
  database (read-only attach) so both sites share the same validated reference data.
- Every weekday from START_DATE through END_DATE is requested from the official NSE
  CM Bhavcopy archive. 404 = non-trading day (holiday) and is skipped. Each downloaded
  session is stored in full (mainboard EQ/BE rows) and the session calendar built from it.
- Resumable: sessions already present in the new DB are not downloaded again.

Usage:
    python3 seed_1yr.py [--start 2025-12-01] [--end 2026-12-24] [--rebuild-only]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import dib_engine as eng

SOURCE_DB = Path("/Users/om/nse_dib_website/data/dib.db")


def copy_reference_from_old(conn: sqlite3.Connection) -> None:
    old = sqlite3.connect(f"file:{SOURCE_DB}?mode=ro", uri=True)
    old.row_factory = sqlite3.Row
    try:
        with conn:
            # equity master
            n_eq = conn.execute("SELECT COUNT(*) FROM equity_master").fetchone()[0]
            if n_eq == 0:
                rows = old.execute("SELECT symbol, name, series, isin, date_listing FROM equity_master").fetchall()
                conn.executemany(
                    "INSERT INTO equity_master(symbol,name,series,isin,date_listing) VALUES(?,?,?,?,?)",
                    [tuple(r) for r in rows],
                )
                print(f"equity_master copied: {len(rows)} rows")
            # F&O universe
            n_fo = conn.execute("SELECT COUNT(*) FROM fo_symbols").fetchone()[0]
            if n_fo == 0:
                rows = old.execute("SELECT symbol, underlying FROM fo_symbols").fetchall()
                conn.executemany(
                    "INSERT INTO fo_symbols(symbol,underlying) VALUES(?,?)",
                    [tuple(r) for r in rows],
                )
                print(f"fo_symbols copied: {len(rows)} rows")
            # corporate-action cache (official NSE MCP responses)
            n_ca = conn.execute("SELECT COUNT(*) FROM ca_fetch").fetchone()[0]
            if n_ca == 0:
                rows = old.execute(
                    "SELECT symbol, from_date, to_date, ok, error, payload, fetched_at FROM ca_fetch"
                ).fetchall()
                conn.executemany(
                    "INSERT INTO ca_fetch(symbol, from_date, to_date, ok, error, payload, fetched_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    [tuple(r) for r in rows],
                )
                print(f"ca_fetch copied: {len(rows)} rows")
            # holidays
            row = old.execute("SELECT value FROM meta WHERE key='market_holidays'").fetchone()
            if row and not eng.get_meta(conn, "market_holidays", None):
                eng.set_meta(conn, "market_holidays", json.loads(row["value"]))
                print("market_holidays copied:", len(eng.get_holidays(conn)))
        eng.set_meta(conn, "equity_master_count", conn.execute("SELECT COUNT(*) FROM equity_master").fetchone()[0])
        eng.set_meta(conn, "fo_count", conn.execute("SELECT COUNT(*) FROM fo_symbols").fetchone()[0])
        eng.set_meta(conn, "fo_updated_at", eng.now_iso())
    finally:
        old.close()


def download_range(conn: sqlite3.Connection, start: date, end: date) -> None:
    have = {r[0] for r in conn.execute("SELECT date FROM sessions")}
    d = start
    ok = skipped = failed = 0
    non_trading = []
    t0 = time.time()
    pending = []
    for d in [start + timedelta(days=i) for i in range((end - start).days + 1)]:
        ds = d.isoformat()
        if ds in have:
            continue
        # All calendar days are checked: NSE occasionally holds special weekend sessions
        # (e.g. Budget-day Sunday 2026-02-01 and Diwali Laxmi Pujan Sunday 2026-11-08).
        pending.append(d)
    print(f"calendar days to probe: {len(pending)}  (already in DB: {len(have)})", flush=True)
    for i, d in enumerate(pending, 1):
        ds = d.isoformat()
        res = None
        for attempt in range(3):
            res = eng.download_bhavcopy(conn, ds, timeout=45)
            if res.get("ok") or res.get("status") == "not_published":
                break
            print(f"  [{ds}] attempt {attempt + 1}: {res.get('status')} {res.get('error') or res.get('http') or ''}", flush=True)
            time.sleep(2.0 * (attempt + 1))
        if res.get("ok"):
            trade_date = res["trade_date"]
            rows = res["rows"]
            if trade_date != ds:
                print(f"  [{ds}] WARN trade_date {trade_date} != requested", flush=True)
            eng.store_session(conn, trade_date, rows, source="nse_bhavcopy_archive")
            ok += 1
            have.add(trade_date)
        elif res.get("status") == "not_published":
            skipped += 1
            non_trading.append(ds)
        else:
            failed += 1
            print(f"  [{ds}] FAILED: { {k: v for k, v in res.items() if k != 'rows'} }", flush=True)
        if i % 25 == 0 or i == len(pending):
            el = time.time() - t0
            print(f"  progress {i}/{len(pending)}  ok={ok} not_trading={skipped} failed={failed}  elapsed={el:.0f}s", flush=True)
    print(f"download done: ok={ok} not_trading={skipped} failed={failed} elapsed={time.time() - t0:.0f}s")
    if non_trading:
        print("non-trading weekdays (no Bhavcopy published):", non_trading)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2025-12-01")
    ap.add_argument("--end", default="2026-12-24")
    ap.add_argument("--rebuild-only", action="store_true")
    args = ap.parse_args()

    print("DATA_DIR:", eng.DATA_DIR)
    print("DB_PATH:", eng.DB_PATH)
    conn = eng.connect()
    eng.init_schema(conn)
    copy_reference_from_old(conn)

    if not args.rebuild_only:
        download_range(conn, date.fromisoformat(args.start), date.fromisoformat(args.end))

    # integrity summary
    n_sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    first, last = conn.execute("SELECT MIN(date), MAX(date) FROM sessions").fetchone()
    n_prices = conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
    print(f"sessions={n_sessions} first={first} last={last} price_rows={n_prices}")
    missing_fo = conn.execute(
        "SELECT COUNT(*) FROM fo_symbols f WHERE NOT EXISTS (SELECT 1 FROM prices p WHERE p.symbol=f.symbol)"
    ).fetchone()[0]
    print("F&O symbols without any price row:", missing_fo)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
