"""Background update manager for the DIB Radar website.

Responsibilities
----------------
- Run the NSE Bhavcopy catch-up / rebuild pipeline in a worker thread.
- Trigger automatically at 16:00 IST on every NSE trading day.
- If the day's Bhavcopy is not published yet (common just after 16:00), retry every
  few minutes until it appears or the retry window closes.
- Serialise scheduled and manual refreshes so they never overlap.
- Expose a JSON-friendly status object for /api/status and /api/refresh.

No external scheduler (cron, launchd) is required: run server.py and keep it running.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import dib_engine as eng


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except Exception:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() not in ("0", "false", "no", "off", "")


def _ist_iso(dt: datetime) -> str:
    return dt.astimezone(eng.IST).replace(microsecond=0).isoformat()


class UpdateManager:
    def __init__(
        self,
        scheduler_enabled: bool = True,
        startup_catchup: bool = True,
        retry_seconds: int | None = None,
        retry_window_minutes: int | None = None,
        manual_cooldown: int | None = None,
    ):
        self.scheduler_enabled = bool(scheduler_enabled)
        self.startup_catchup = bool(startup_catchup)
        self.retry_seconds = max(15, int(retry_seconds if retry_seconds is not None else _env_int("DIB_RETRY_SECONDS", 180)))
        self.retry_window_minutes = max(5, int(retry_window_minutes if retry_window_minutes is not None else _env_int("DIB_RETRY_WINDOW_MINUTES", 270)))
        self.manual_cooldown = max(0, int(manual_cooldown if manual_cooldown is not None else _env_int("DIB_MANUAL_COOLDOWN", 4)))

        self.state_file = eng.DATA_DIR / "update_status.json"
        self._state_lock = threading.RLock()
        self._update_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_manual_monotonic = 0.0
        self.state: dict = self._load_initial_state()

    # ------------------------------------------------------------------ state
    def _dataset_meta(self) -> dict:
        ds = eng.load_dataset_file() or {}
        return ds.get("meta") or {}

    def _meta_fields(self) -> dict:
        m = self._dataset_meta()
        return {
            "dataThrough": m.get("dataThrough"),
            "dataThroughLabel": m.get("dataThroughLabel"),
            "dataThroughWeekday": m.get("dataThroughWeekday"),
            "nextSession": m.get("nextSession"),
            "nextSessionLabel": m.get("nextSessionLabel"),
            "datasetVersion": m.get("version"),
            "nextCount": m.get("nextCount"),
            "totalFormations": m.get("totalFormations"),
            "watchlistCount": m.get("watchlistCount"),
            "historyWatchlistCount": m.get("historyWatchlistCount"),
            "zeroStockCount": m.get("zeroStockCount"),
            "universeCount": m.get("universeCount"),
        }

    def _load_initial_state(self) -> dict:
        saved: dict = {}
        try:
            if self.state_file.exists():
                saved = json.loads(self.state_file.read_text(encoding="utf-8"))
                if not isinstance(saved, dict):
                    saved = {}
        except Exception:
            saved = {}
        meta = self._meta_fields()
        last_status = saved.get("status")
        if last_status not in ("up_to_date", "updated", "waiting_for_bhavcopy", "error"):
            last_status = "idle"
        state = {
            "status": last_status,
            "message": saved.get("message") if last_status != "idle" else "Live data loaded. Waiting for the next scheduled check.",
            "lastCheckedAt": saved.get("lastCheckedAt"),
            "lastCheckedIst": saved.get("lastCheckedIst"),
            "lastUpdatedAt": saved.get("lastUpdatedAt"),
            "lastUpdatedIst": saved.get("lastUpdatedIst"),
            "lastAttemptAt": saved.get("lastAttemptAt"),
            "lastAttemptIst": saved.get("lastAttemptIst"),
            "nextScheduledAt": None,
            "nextScheduledIst": None,
            "retryAtAt": None,
            "retryAtIst": None,
            "scheduleEnabled": self.scheduler_enabled,
            "schedule": "16:00 IST on NSE trading days (Mon-Fri, excluding NSE holidays)",
            "retrySeconds": self.retry_seconds,
            "reason": None,
            "refreshing": False,
        }
        state.update(meta)
        if not state.get("lastCheckedAt"):
            state["lastCheckedAt"] = saved.get("lastUpdatedAt")
            state["lastCheckedIst"] = saved.get("lastUpdatedIst")
        return state

    def _set_state(self, save: bool = False, **updates) -> None:
        with self._state_lock:
            self.state.update(updates)
            if save:
                self._persist_locked()

    def _persist_locked(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {k: v for k, v in self.state.items() if k != "refreshing"}
            tmp = self.state_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except Exception:
            pass

    def public_status(self) -> dict:
        with self._state_lock:
            st = dict(self.state)
        st["refreshing"] = bool(self._update_lock.locked())
        st["serverTimeIst"] = eng.fmt_datetime_ist()
        return st

    # -------------------------------------------------------------- scheduling
    def _next_scheduled_dt(self, now: datetime | None = None) -> datetime | None:
        conn = None
        try:
            conn = eng.connect()
            eng.init_schema(conn)
            return eng.next_scheduled_update(conn, now or eng.now_ist())
        except Exception:
            return None
        finally:
            if conn is not None:
                conn.close()

    def _apply_schedule_fields(self, now: datetime | None = None, save: bool = True) -> None:
        nd = self._next_scheduled_dt(now)
        self._set_state(
            save=save,
            nextScheduledAt=_ist_iso(nd) if nd else None,
            nextScheduledIst=eng.fmt_datetime_ist(nd) if nd else None,
            retryAtAt=None,
            retryAtIst=None,
        )

    def _wait_until(self, target: datetime) -> bool:
        """Sleep until target IST. Returns False if stop was requested."""
        while not self._stop_event.is_set():
            remaining = (target - eng.now_ist()).total_seconds()
            if remaining <= 0:
                return True
            self._stop_event.wait(min(remaining, 15.0))
        return False

    # ------------------------------------------------------------------ update
    def run_update(self, reason: str = "manual") -> dict:
        """Run one update pass (serialised). Returns the public status + result."""
        manual = reason == "manual"
        if manual and self.manual_cooldown:
            with self._state_lock:
                elapsed = time.monotonic() - self._last_manual_monotonic
                if self._last_manual_monotonic and elapsed < self.manual_cooldown:
                    wait = max(1, int(round(self.manual_cooldown - elapsed)))
                    st = self.public_status()
                    st.update({
                        "ok": False,
                        "status": "rate_limited",
                        "message": f"Please wait {wait}s before refreshing again.",
                    })
                    return st
                self._last_manual_monotonic = time.monotonic()

        if not self._update_lock.acquire(blocking=False):
            st = self.public_status()
            st.update({
                "ok": False,
                "status": "already_running",
                "message": "An update is already in progress. Please wait for it to finish.",
            })
            return st
        try:
            return self._run_locked(reason)
        finally:
            self._update_lock.release()

    def _run_locked(self, reason: str) -> dict:
        result = self._execute(reason)
        now = eng.now_ist()
        nd = self._next_scheduled_dt(now)
        self._set_state(
            save=True,
            refreshing=False,
            nextScheduledAt=_ist_iso(nd) if nd else None,
            nextScheduledIst=eng.fmt_datetime_ist(nd) if nd else None,
        )
        out = self.public_status()
        out["ok"] = bool(result.get("ok"))
        out["message"] = self.state.get("message") or out.get("message")
        out["result"] = result
        out["processed"] = result.get("processed") or []
        out["notPublished"] = result.get("not_published") or []
        out["errors"] = result.get("errors") or []
        return out

    def _execute(self, reason: str) -> dict:
        started = eng.now_ist()
        started_iso = _ist_iso(started)
        with self._state_lock:
            self.state.update({
                "status": "updating",
                "message": "Checking NSE holiday calendar, F&O list and latest Bhavcopy…",
                "lastAttemptAt": started_iso,
                "lastAttemptIst": eng.fmt_datetime_ist(started),
                "reason": reason,
                "retryAtAt": None,
                "retryAtIst": None,
                "refreshing": True,
            })
            self._persist_locked()

        last_progress = {"at": 0.0}

        def progress(msg: str) -> None:
            # Throttle state updates; progress lines come from network steps.
            t = time.monotonic()
            if t - last_progress["at"] >= 0.35:
                last_progress["at"] = t
                with self._state_lock:
                    self.state["message"] = msg

        res: dict = {}
        try:
            conn = eng.connect()
            eng.init_schema(conn)
            try:
                res = eng.catch_up(conn, progress=progress)
            finally:
                conn.close()
        except Exception as e:  # pragma: no cover - defensive
            res = {
                "ok": False,
                "status": "error",
                "processed": [],
                "not_published": [],
                "errors": [{"date": None, "status": "exception", "detail": f"{type(e).__name__}: {e}"}],
            }

        done = eng.now_ist()
        done_iso = _ist_iso(done)
        done_ist = eng.fmt_datetime_ist(done)
        meta = self._meta_fields()
        rstatus = res.get("status")
        processed = res.get("processed") or []
        errors = res.get("errors") or []
        not_pub = res.get("not_published") or []
        data_label = meta.get("dataThroughLabel") or eng.fmt_long(meta.get("dataThrough") or "")

        update_fields: dict = {
            "lastCheckedAt": done_iso,
            "lastCheckedIst": done_ist,
            "lastAttemptAt": started_iso,
            "lastAttemptIst": eng.fmt_datetime_ist(started),
            "reason": reason,
        }
        update_fields.update(meta)

        if rstatus == "updated":
            nxt = meta.get("nextSessionLabel") or eng.fmt_long(meta.get("nextSession") or "")
            update_fields.update({
                "status": "updated",
                "message": (
                    f"Updated with NSE Bhavcopy through {data_label}. "
                    f"Next-session watchlist for {nxt}: {meta.get('nextCount', 0)} F&O stock"
                    f"{'' if meta.get('nextCount') == 1 else 's'}."
                ),
                "lastUpdatedAt": done_iso,
                "lastUpdatedIst": done_ist,
            })
        elif rstatus == "up_to_date":
            update_fields.update({
                "status": "up_to_date",
                "message": (
                    f"Already up to date — data through {data_label}. "
                    "No newer completed NSE trading session is available yet."
                ),
            })
        elif rstatus == "waiting_for_bhavcopy":
            target = not_pub[0] if not_pub else meta.get("dataThrough")
            target_label = eng.fmt_long(target)
            if processed:
                dates = ", ".join(eng.fmt_long(p.get("date")) for p in processed)
                message = (
                    f"Processed NSE Bhavcopy for {dates}. The file for {target_label} is not published yet; "
                    f"retrying automatically every {max(1, self.retry_seconds // 60)} minute"
                    f"{'' if self.retry_seconds < 120 else 's'} after 4:00 PM IST."
                )
                update_fields["lastUpdatedAt"] = done_iso
                update_fields["lastUpdatedIst"] = done_ist
            else:
                message = (
                    f"NSE Bhavcopy for {target_label} is not published yet. This is normal just after 4:00 PM IST; "
                    f"retrying automatically every {max(1, self.retry_seconds // 60)} minute"
                    f"{'' if self.retry_seconds < 120 else 's'} until it appears."
                )
            update_fields.update({"status": "waiting_for_bhavcopy", "message": message})
        else:
            detail = ""
            if errors:
                err0 = errors[0]
                detail = f" ({err0.get('status') or 'error'}: {str(err0.get('detail') or '')[:180]})"
            update_fields.update({
                "status": "error",
                "message": (
                    "Could not refresh from NSE" + detail + ". The last valid dataset is unchanged and will be served."
                ),
            })

        update_fields["refreshing"] = False
        self._set_state(save=True, **update_fields)
        return res

    # --------------------------------------------------------------- scheduler
    def start(self) -> None:
        # Make sure the holiday calendar is available for schedule display.
        self._apply_schedule_fields(save=False)
        if self.scheduler_enabled:
            self._thread = threading.Thread(target=self._scheduler_loop, name="dib-scheduler", daemon=True)
            self._thread.start()
        else:
            with self._state_lock:
                if self.state.get("status") == "idle":
                    self.state["message"] = "Live data loaded. Automatic updates are disabled; use Refresh to check NSE."
                self.state["scheduleEnabled"] = False
                self._persist_locked()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=6.0)

    def _retry_deadline(self, trigger: datetime) -> datetime:
        t = trigger.astimezone(eng.IST)
        deadline = t + timedelta(minutes=self.retry_window_minutes)
        # Never retry past 23:45 IST on the same calendar day.
        day_end = t.replace(hour=23, minute=45, second=0, microsecond=0)
        return min(deadline, day_end)

    def _run_slot(self, reason: str) -> dict:
        """Run a scheduled/startup pass, waiting out a manual refresh that is already running.

        At 16:00 IST a user may have just clicked Refresh; rather than skipping the slot
        (and its Bhavcopy retry window), wait for the in-flight pass and then run/verify.
        """
        res = self.run_update(reason)
        waited = 0.0
        while res.get("status") == "already_running" and not self._stop_event.is_set() and waited < 600.0:
            self._stop_event.wait(5.0)
            waited += 5.0
            res = self.run_update(reason)
        return res

    def _retry_loop(self, initial_res: dict, trigger: datetime | None = None) -> dict:
        """Retry a waiting/failed Bhavcopy update until the slot's retry deadline.

        Used after both the 16:00 IST scheduled slot and a startup catch-up (e.g. the
        server was restarted at 16:05 IST before NSE published the file).
        """
        res = initial_res
        if res.get("status") not in ("waiting_for_bhavcopy", "error"):
            return res
        deadline = self._retry_deadline(trigger or eng.now_ist())
        while not self._stop_event.is_set() and eng.now_ist() < deadline:
            retry_at = eng.now_ist() + timedelta(seconds=self.retry_seconds)
            if retry_at >= deadline:
                break
            self._set_state(
                save=True,
                retryAtAt=_ist_iso(retry_at),
                retryAtIst=eng.fmt_datetime_ist(retry_at),
            )
            if not self._wait_until(retry_at):
                break
            res = self.run_update("retry")
            if res.get("status") == "already_running":
                res = self._run_slot("retry")
            if res.get("status") not in ("waiting_for_bhavcopy", "error"):
                break

        self._set_state(save=True, retryAtAt=None, retryAtIst=None)
        # If retries ended without success, record a clear message; the next scheduled
        # slot (and startup catch-up) covers any leftover session.
        if not self._stop_event.is_set() and res.get("status") in ("waiting_for_bhavcopy", "error"):
            with self._state_lock:
                base_msg = self.state.get("message") or "Update pending."
                if "Automatic retries paused" not in base_msg:
                    self.state["message"] = base_msg + " Automatic retries paused until the next scheduled check."
                self._persist_locked()
        return res

    def _scheduler_loop(self) -> None:
        try:
            if self.startup_catchup and not self._stop_event.is_set():
                res = self._run_slot("startup")
                if res.get("status") in ("waiting_for_bhavcopy", "error"):
                    # E.g. restarted just after 16:00 IST while Bhavcopy is still pending:
                    # keep retrying inside this slot's window instead of waiting a whole day.
                    self._retry_loop(res, eng.now_ist())
        except Exception:
            pass

        while not self._stop_event.is_set():
            nd = self._next_scheduled_dt()
            if nd is None:
                self._stop_event.wait(30)
                continue
            with self._state_lock:
                self.state.update({
                    "nextScheduledAt": _ist_iso(nd),
                    "nextScheduledIst": eng.fmt_datetime_ist(nd),
                    "retryAtAt": None,
                    "retryAtIst": None,
                })
                self._persist_locked()
            if not self._wait_until(nd):
                break

            # 16:00 IST on a trading day.
            res = self._run_slot("scheduled")
            self._retry_loop(res, eng.now_ist())


if __name__ == "__main__":
    # Tiny manual harness: python3 dib_scheduler.py
    mgr = UpdateManager(scheduler_enabled=False, startup_catchup=False)
    print(json.dumps(mgr.run_update("manual"), indent=1, ensure_ascii=False, default=str))
