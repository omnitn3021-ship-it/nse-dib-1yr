# DIB Radar — 1-year edition (NSE Daily Double Inside Bar, F&O stocks)

A second, fully separate website that serves **1 year of history** for NSE F&O stocks.
The original 3-month site (`/Users/om/nse_dib_website`, port 8765) is untouched.

- **1-year site URL (your phone, same WiFi):** `http://192.168.1.8:8766`
- Desktop: `http://127.0.0.1:8766`
- Original 3-month site: `http://192.168.1.8:8765`

## What it contains

- All F&O underlyings from `fo_mktlots.csv` (218 individual stocks; indices, SME and BL excluded).
- Sessions downloaded from the official NSE Bhavcopy CM archive for every trading date
  2025-12-01 through the latest published session (currently through 2026-12-24).
- Strict DIB rules applied on 3 consecutive NSE sessions (Mother → IB1 → IB2) with
  `IB1.High < Mother.High`, `IB1.Low > Mother.Low`, `IB2.High < IB1.High`,
  `IB2.Low > IB1.Low`. No equality, gaps, interpolation or look-ahead.
- Watchlists per session date (next-session watchlists included), formation history,
  zero-stock dates, data-quality report, and corporate-action (split/bonus/dividend)
  verification flags.
- 18 field formation detail rows and CSV downloads (32 columns, matching `dib_formations.csv`).

Current build: 265 sessions (2025-12-01 → 2026-12-24), 248 historical + 1 next watchlist
date, 459 formations, 193 unique F&O stocks, 73 zero-stock watchlist dates.

## Layout

- `dib_engine.py` — engine (window length configurable via `DIB_WINDOW_MONTHS`, default 12 in this copy).
- `server.py` — HTTP server (`python3 server.py --port 8766 --host 0.0.0.0`).
- `seed_1yr.py` — one-time seeder (idempotent; re-runs skip already stored sessions).
- `data/` — `dib.db`, `data.json`, `static/data.js` (generated dataset).
- `static/` — UI (index.html, app.js, styles.css).

## Commands

```bash
# start (binds all interfaces so the phone on the same WiFi can reach it)
python3 server.py --port 8766 --host 0.0.0.0

# health
curl http://127.0.0.1:8766/healthz
```

The scheduler checks for new Bhavcopy files at 16:00 IST each trading day; the dataset
auto-refreshes after the next session completes.

## Notes

- Corporate actions are fetched from the NSE MCP `get_corporate_actions` endpoint
  (cached in `ca_fetch`). The cache copied from the original site covers the later
  window; older formations are marked UNVERIFIED rather than guessed.
- Data gaps (e.g. ICICILIFE) are reported, never interpolated.
