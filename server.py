#!/usr/bin/env python3
"""DIB Radar web server (standard library only).

Run:
    python3 server.py                 # http://127.0.0.1:8765
    python3 server.py --port 8080
    python3 server.py --no-scheduler  # UI + manual Refresh only (no 4 PM background job)

The server also owns the live updater: it checks NSE Bhavcopy at 16:00 IST on NSE
trading days, retries until the file is published, rebuilds the dataset, and serves
the refreshed dashboard.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import dib_engine as eng
from dib_scheduler import UpdateManager, _env_bool

STATIC_DIR = eng.STATIC_DIR
DATA_DIR = eng.DATA_DIR

STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/data.js": ("data.js", "application/javascript; charset=utf-8"),
}
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
}


class DibHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, manager: UpdateManager):
        self.manager = manager
        super().__init__(addr, handler)


class DibHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DIBRadar/1.0"
    sys_version = ""

    # ------------------------------------------------------------- utilities
    def log_message(self, fmt, *args):  # pragma: no cover - operational logging
        try:
            stamp = eng.now_ist().strftime("%d-%b-%Y %H:%M:%S")
            sys.stderr.write(f"[{stamp} IST] {fmt % args}\n")
        except Exception:
            pass

    def _send(self, status: int, body: bytes, content_type: str, extra_headers: dict | None = None, head: bool = False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        self.send_header("Cache-Control", "no-store, max-age=0")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if not head and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_json(self, status: int, payload, head: bool = False, extra_headers: dict | None = None):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra_headers, head=head)

    def _send_file(self, path: Path, content_type: str | None = None, head: bool = False):
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            self._send_json(404, {"ok": False, "error": "File not found"}, head=head)
            return
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)[:200]}, head=head)
            return
        ctype = content_type or CONTENT_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        self._send(200, data, ctype, head=head)

    @property
    def manager(self) -> UpdateManager:
        return self.server.manager  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ GET
    def do_GET(self):  # noqa: N802
        self._dispatch_get(head=False)

    def do_HEAD(self):  # noqa: N802
        self._dispatch_get(head=True)

    def _dispatch_get(self, head: bool = False):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        # Normalise duplicate slashes (not query strings)
        if path != "/" and path.endswith("/"):
            path = path.rstrip("/")

        if path in STATIC_ROUTES:
            name, ctype = STATIC_ROUTES[path]
            self._send_file(STATIC_DIR / name, ctype, head=head)
            return
        if path == "/data/data.json" or path == "/api/data":
            self._send_file(DATA_DIR / "data.json", "application/json; charset=utf-8", head=head)
            return
        if path == "/data/last_build.json":
            self._send_file(DATA_DIR / "last_build.json", "application/json; charset=utf-8", head=head)
            return
        if path == "/api/status":
            self._send_json(200, self.manager.public_status(), head=head)
            return
        if path == "/healthz":
            st = self.manager.public_status()
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "dib-radar",
                    "status": st.get("status"),
                    "dataThrough": st.get("dataThrough"),
                    "nextSession": st.get("nextSession"),
                    "datasetVersion": st.get("datasetVersion"),
                },
                head=head,
            )
            return
        if path == "/robots.txt":
            self._send(200, b"User-agent: *\nDisallow: /\n", "text/plain; charset=utf-8", head=head)
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon", head=head)
            return

        # Fallback for any other safe static asset name in static/ (e.g. future images)
        if path.startswith("/static/"):
            rel = path[len("/static/"):]
            if rel and "/" not in rel and "\\" not in rel and ".." not in rel:
                candidate = STATIC_DIR / rel
                if candidate.is_file():
                    self._send_file(candidate, head=head)
                    return

        self._send_json(404, {"ok": False, "error": "Not found"}, head=head)

    # ----------------------------------------------------------------- POST
    def do_POST(self):  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        # Drain any tiny body so keep-alive connections stay in sync.
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            length = 0
        if length > 0:
            try:
                self.rfile.read(min(length, 65536))
            except Exception:
                pass

        if path != "/api/refresh":
            self._send_json(404, {"ok": False, "error": "Not found"})
            return

        # Manual refresh is serialised and rate-limited inside UpdateManager.
        result = self.manager.run_update("manual")
        status = result.get("status")
        http_status = {
            "updated": 200,
            "up_to_date": 200,
            "waiting_for_bhavcopy": 202,
            "already_running": 409,
            "rate_limited": 429,
            "error": 502,
        }.get(status, 200)
        self._send_json(http_status, result)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="DIB Radar — NSE Daily Double Inside Bar dashboard + live updater")
    ap.add_argument("--host", default=os.environ.get("DIB_HOST", "127.0.0.1"),
                    help="bind address (default 127.0.0.1; use 0.0.0.0 behind a reverse proxy)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("DIB_PORT", "8765")),
                    help="port (default 8765)")
    ap.add_argument("--no-scheduler", action="store_true",
                    default=not _env_bool("DIB_SCHEDULER", True),
                    help="disable the automatic 16:00 IST trading-day scheduler")
    ap.add_argument("--no-startup-catchup", action="store_true",
                    default=not _env_bool("DIB_STARTUP_CATCHUP", True),
                    help="do not check for missing sessions at server startup")
    ap.add_argument("--retry-seconds", type=int, default=None,
                    help="seconds between Bhavcopy retries after 16:00 IST (default 180)")
    ap.add_argument("--retry-window-minutes", type=int, default=None,
                    help="how long to keep retrying a pending Bhavcopy (default 270)")
    return ap


def ensure_ready() -> None:
    missing = []
    if not eng.DB_PATH.exists():
        missing.append(str(eng.DB_PATH))
    if not (DATA_DIR / "data.json").exists():
        missing.append(str(DATA_DIR / "data.json"))
    if missing:
        raise SystemExit(
            "Data is not initialised yet:\n  "
            + "\n  ".join(missing)
            + "\nRun:  python3 init_data.py\n"
        )


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    ensure_ready()
    eng.DATA_DIR.mkdir(parents=True, exist_ok=True)

    scheduler_enabled = not args.no_scheduler
    startup_catchup = (not args.no_startup_catchup) and scheduler_enabled
    manager = UpdateManager(
        scheduler_enabled=scheduler_enabled,
        startup_catchup=startup_catchup,
        retry_seconds=args.retry_seconds,
        retry_window_minutes=args.retry_window_minutes,
    )
    manager.start()

    try:
        httpd = DibHTTPServer((args.host, args.port), DibHandler, manager)
    except OSError as e:
        manager.stop()
        print(f"Could not bind {args.host}:{args.port}: {e}", file=sys.stderr)
        return 2

    st = manager.public_status()
    shown_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{shown_host}:{args.port}/"
    print("")
    print("  DIB Radar — NSE Daily Double Inside Bar (F&O watchlist)")
    print(f"  Local URL:        {url}")
    print(f"  Data through:     {eng.fmt_long(st.get('dataThrough') or '')}  (dataset v{st.get('datasetVersion')})")
    print(f"  Next session:     {eng.fmt_long(st.get('nextSession') or '')}  — {st.get('nextCount', 0)} F&O stock(s)")
    if scheduler_enabled:
        print(f"  Auto-update:      ON — {st.get('schedule')}")
        if st.get("nextScheduledIst"):
            print(f"  Next scheduled:   {st.get('nextScheduledIst')}")
        print(f"  Bhavcopy retries: every {manager.retry_seconds}s for up to {manager.retry_window_minutes} min after 16:00 IST")
    else:
        print("  Auto-update:      OFF (manual Refresh / POST /api/refresh only)")
    if args.host in ("0.0.0.0", "::"):
        print("  WARNING: /api/refresh is unauthenticated. Put authentication/reverse proxy in front before public use.")
    print("  Press Ctrl+C to stop.")
    print("")

    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nStopping DIB Radar…")
    finally:
        manager.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
