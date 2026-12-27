"""One-time seed of the website database from the verified Bhavcopy scan files.

Usage:
    python init_data.py [--source /path/to/nse_dib] [--reset]

Seeds:
- data/reference/fo_mktlots.csv, EQUITY_L.csv
- data/dib.db: prices (all 2,619 mainboard equity symbols), sessions, equity_master,
  fo_symbols, ca_fetch (1,655 NSE MCP corporate-action responses), meta
- data/data.json + static/data.js
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import time
from collections import defaultdict
from datetime import date
from pathlib import Path

import dib_engine as eng

DEFAULT_SOURCE = "/private/var/folders/fl/599s69vd29z0h1r8w1xgbf600000gn/T/opencode/nse_dib"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default=os.environ.get("DIB_SOURCE_DIR", DEFAULT_SOURCE))
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()
    src = Path(args.source)
    if not src.exists():
        raise SystemExit(f"Source directory not found: {src}")

    eng.DATA_DIR.mkdir(parents=True, exist_ok=True)
    eng.REF_DIR.mkdir(parents=True, exist_ok=True)
    eng.STATIC_DIR.mkdir(parents=True, exist_ok=True)

    # Reset DB if requested
    for p in (eng.DB_PATH, Path(str(eng.DB_PATH) + "-wal"), Path(str(eng.DB_PATH) + "-shm")):
        if p.exists() and args.reset:
            p.unlink()
    if not args.reset and eng.DB_PATH.exists():
        # Re-initialising is safe: tables are recreated IF NOT EXISTS and rows upserted.
        pass

    # Copy reference files
    for name in ("fo_mktlots.csv", "EQUITY_L.csv"):
        s = src / name
        if not s.exists():
            raise SystemExit(f"Missing reference file: {s}")
        shutil.copy2(s, eng.REF_DIR / name)
    print("copied reference files ->", eng.REF_DIR)

    conn = eng.connect()
    eng.init_schema(conn)
    # Clean tables for deterministic re-seed
    with conn:
        conn.execute("DELETE FROM prices")
        conn.execute("DELETE FROM sessions")
        conn.execute("DELETE FROM equity_master")
        conn.execute("DELETE FROM fo_symbols")
        conn.execute("DELETE FROM ca_fetch")
        conn.execute("DELETE FROM meta WHERE key IN ('dataset_version','current_dataset_meta','fo_updated_at','equity_master_count','fo_count')")

    # 1) Equity master + F&O list from reference files
    eq_rows = eng.parse_equity_l(eng.REF_DIR / "EQUITY_L.csv")
    fo_map_all = eng.parse_fo_mktlots(eng.REF_DIR / "fo_mktlots.csv")
    fo_json = set(json.load(open(src / "fo_symbols.json")))
    master_syms = {r["symbol"] for r in eq_rows}
    fo_map = {s: u for s, u in fo_map_all.items() if s in master_syms}
    missing_fo = sorted(fo_json - set(fo_map))
    print(f"EQUITY_L rows={len(eq_rows):,}  fo_mktlots stocks={len(fo_map)}  fo_symbols.json={len(fo_json)}  missing={missing_fo}")
    with conn:
        conn.executemany(
            "INSERT INTO equity_master(symbol,name,series,isin,date_listing) VALUES(:symbol,:name,:series,:isin,:date_listing)",
            eq_rows,
        )
        conn.executemany(
            "INSERT INTO fo_symbols(symbol,underlying) VALUES(?,?)",
            sorted((s, fo_map.get(s, "")) for s in fo_json),
        )
    # If fo_symbols.json contains symbol not in parsed fo list, ensure it still has an underlying entry
    if missing_fo:
        with conn:
            for s in missing_fo:
                conn.execute(
                    "INSERT OR IGNORE INTO fo_symbols(symbol,underlying) VALUES(?,?)",
                    (s, fo_map_all.get(s, s)),
                )
    eng.set_meta(conn, "equity_master_count", len(eq_rows))
    eng.set_meta(conn, "fo_count", len(fo_json))
    eng.set_meta(conn, "fo_updated_at", eng.now_iso())

    # 2) Prices (all mainboard EQ/BE rows in history_bhavcopy_records.jsonl)
    t0 = time.time()
    price_rows = []
    n_rec = 0
    with open(src / "history_bhavcopy_records.jsonl") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            n_rec += 1
            for row in rec["chunks"]["A"]["data"]:
                if row.get("series") not in ("EQ", "BE"):
                    continue
                try:
                    o = float(row["open"]); h = float(row["high"]); l = float(row["low"]); c = float(row["close"])
                except Exception:
                    continue
                if not eng._valid_ohlc(o, h, l, c):
                    continue
                price_rows.append(
                    (rec["symbol"], row["date"], row["series"], o, h, l, c,
                     float(row.get("volume") or 0), None)
                )
    print(f"loaded {len(price_rows):,} valid mainboard price rows from {n_rec:,} symbol records")
    for i in range(0, len(price_rows), 5000):
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO prices(symbol,date,series,open,high,low,close,volume,prev_close) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                price_rows[i:i + 5000],
            )

    # 3) Sessions from calendar.json
    calendar = json.load(open(src / "calendar.json"))
    row_counts = {r["date"]: r["c"] for r in conn.execute("SELECT date, COUNT(*) c FROM prices GROUP BY date")}
    with conn:
        of = eng.now_iso()
        conn.executemany(
            "INSERT OR REPLACE INTO sessions(date, source, rows, fetched_at) VALUES(?,?,?,?)",
            [(d, "nse_bhavcopy_seed", row_counts.get(d, 0), of) for d in calendar],
        )
    # Make sure any extra dates present in prices are also sessions (should not happen)
    for d in sorted(row_counts):
        if d not in calendar:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO sessions(date, source, rows, fetched_at) VALUES(?,?,?,?)",
                    (d, "nse_bhavcopy_seed", row_counts[d], of),
                )

    # 4) Corporate actions cache from corporate_actions.jsonl
    ca_n = 0
    with open(src / "corporate_actions.jsonl") as f:
        with conn:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get("http_error") or rec.get("mcp_isError") or rec.get("parse_error"):
                    continue
                res = rec.get("result")
                if not isinstance(res, dict) or res.get("error") or res.get("warning"):
                    continue
                actions = res.get("actions")
                if actions is None:
                    continue
                from_d = res.get("from") or eng.CA_FROM_DEFAULT
                to_d = res.get("to") or eng.CA_TO_DEFAULT
                fetched_at = rec.get("fetched_at") or eng.now_iso()
                conn.execute(
                    "INSERT INTO ca_fetch(symbol, from_date, to_date, ok, error, payload, fetched_at) "
                    "VALUES(?,?,?,1,NULL,?,?) "
                    "ON CONFLICT(symbol, from_date, to_date) DO UPDATE SET ok=1, error=NULL, "
                    "payload=excluded.payload, fetched_at=excluded.fetched_at",
                    (rec["symbol"], from_d, to_d, json.dumps(actions, ensure_ascii=False), fetched_at),
                )
                ca_n += 1
    print(f"seeded ca_fetch rows={ca_n}")

    # 5) Holidays
    h = eng.refresh_holidays(conn)
    if not h.get("ok"):
        # fallback: known NSE equity (CM) holidays for 2026 from the official holiday-master response
        fallback = [
            ("2026-01-15", "Municipal Corporation Election - Maharashtra"),
            ("2026-01-26", "Republic Day"),
            ("2026-02-15", "Mahashivratri"),
            ("2026-03-03", "Holi"),
            ("2026-03-21", "Id-Ul-Fitr (Ramadan Eid)"),
            ("2026-03-26", "Shri Ram Navami"),
            ("2026-03-31", "Shri Mahavir Jayanti"),
            ("2026-04-03", "Good Friday"),
            ("2026-04-14", "Dr. Baba Saheb Ambedkar Jayanti"),
            ("2026-05-01", "Maharashtra Day"),
            ("2026-05-28", "Bakri Id"),
            ("2026-06-26", "Muharram"),
            ("2026-08-15", "Independence Day"),
            ("2026-09-14", "Ganesh Chaturthi"),
            ("2026-10-02", "Mahatma Gandhi Jayanti"),
            ("2026-10-20", "Dussehra"),
            ("2026-11-08", "Diwali Laxmi Pujan (special session held)"),
            ("2026-11-10", "Diwali-Balipratipada"),
            ("2026-11-24", "Prakash Gurpurb Sri Guru Nanak Dev"),
            ("2026-12-25", "Christmas"),
        ]
        eng.set_meta(conn, "market_holidays", [{"date": d, "description": desc} for d, desc in fallback])
        print("holiday API failed; used fallback list:", h.get("error"))
    else:
        print("holidays refreshed:", h)

    # 6) Build initial dataset
    ds = eng.rebuild_dataset(conn, fetch_ca=False)
    m = ds["meta"]
    print(
        json.dumps(
            {
                "version": m["version"],
                "dataThrough": m["dataThrough"],
                "nextSession": m["nextSession"],
                "universeCount": m["universeCount"],
                "sessionsTotal": m["sessionsTotal"],
                "historyWatchlistCount": m["historyWatchlistCount"],
                "watchlistCount": m["watchlistCount"],
                "totalFormations": m["totalFormations"],
                "uniqueStocks": m["uniqueStocks"],
                "nextCount": m["nextCount"],
                "zeroStockCount": m["zeroStockCount"],
                "caVerified": m["caVerifiedFormations"],
                "caUnverified": m["caUnverifiedFormations"],
                "caExcluded": m["caExcluded"],
                "qualityGaps": [(q["symbol"], q["missingFormationSessions"]) for q in m["qualityGaps"]],
                "qualityInsufficient": m["qualityInsufficient"],
            },
            indent=1,
            ensure_ascii=False,
        )
    )
    print("elapsed", round(time.time() - t0, 1), "s")
    conn.close()


if __name__ == "__main__":
    main()
