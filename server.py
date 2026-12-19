#!/usr/bin/env python3
"""Real-time NexBlue Power Meter web server, background collector, and SSE hub."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import mimetypes
import os
import queue
import signal
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from analytics import analyze_patterns, charging_state_label, merge_charger_into_series
from nexblue_client import NexBlueClient, NexBlueError, load_dotenv
from storage import PowerStore

ROOT_DIR = Path(__file__).resolve().parent
WEB_DIR = ROOT_DIR / "web"

RANGE_SECONDS = {
    "1h": 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "7d": 7 * 24 * 3600,
    "30d": 30 * 24 * 3600,
}


class SSEHub:
    """Thread-safe Server-Sent Events pub/sub hub."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: set[queue.Queue[str]] = set()

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=32)
        with self._lock:
            self._clients.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._clients.discard(q)

    def broadcast(self, event: str, data: dict[str, Any]) -> None:
        payload = f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
        with self._lock:
            dead: list[queue.Queue[str]] = []
            for q in self._clients:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._clients.discard(q)

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)


class TelemetryCollector:
    """Background worker polling NexBlue Cloud API and updating SQLite + SSE."""

    def __init__(
        self,
        store: PowerStore,
        hub: SSEHub,
        client: NexBlueClient | None,
        poll_interval_s: int = 30,
        initial_backfill_hours: int = 24,
    ) -> None:
        self.store = store
        self.hub = hub
        self.client = client
        self.poll_interval_s = max(10, poll_interval_s)
        self.initial_backfill_hours = initial_backfill_hours

        self._stop = threading.Event()
        self._wake = threading.Event()
        self._poll_lock = threading.Lock()
        self._backfill_lock = threading.Lock()
        self._thread: threading.Thread | None = None

        self.charger_id: str | None = (store.get_meta("site") or {}).get("charger_id")
        self.meter_id: str | None = store.get_meta("meter_id")
        self.last_poll_at: str | None = None
        self.last_poll_ok: bool | None = None
        self.last_error: str | None = None
        self.backfilling: bool = False
        self.backfill_status: str | None = None

    def start(self) -> None:
        if self.client is None:
            return
        self._thread = threading.Thread(target=self._run_loop, name="nexblue-collector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def trigger_poll(self) -> None:
        self._wake.set()

    def discover_devices(self) -> None:
        if self.client is None:
            return
        chargers = self.client.list_chargers()
        if chargers:
            cid = str(chargers[0].get("serial_number") or chargers[0].get("id") or "")
            if cid:
                self.charger_id = cid
                info = self.client.get_charger_info(cid)
                place = info.get("place_data") or {}
                circuit = info.get("circuit_data") or {}
                self.store.set_meta(
                    "site",
                    {
                        "charger_id": cid,
                        "product_name": info.get("product_name", "NexBlue Edge"),
                        "main_fuse_a": float(place.get("main_fuse", 16)),
                        "circuit_fuse_a": float(circuit.get("fuse", 16)),
                        "tz_id": place.get("tz_id", "Europe/Stockholm"),
                        "currency": place.get("currency", "SEK"),
                        "country": place.get("country", "SE"),
                        "load_balance_switch": bool(place.get("load_balance_switch", 1)),
                        "online": bool(info.get("online", True)),
                    },
                )

        lbs = self.client.list_load_balancers()
        if lbs:
            lb_id = str(lbs[0].get("serial_number") or lbs[0].get("id") or "")
            if lb_id:
                self.meter_id = lb_id
                self.store.set_meta("meter_id", lb_id)

    def poll_once(self) -> dict[str, Any]:
        if self.client is None:
            return {"ok": False, "error": "Running in offline mode (no NexBlue credentials)."}

        with self._poll_lock:
            now = dt.datetime.now(dt.timezone.utc)
            try:
                if not self.charger_id or not self.meter_id:
                    self.discover_devices()

                zen_added = 0
                if self.meter_id:
                    samples = self.client.get_power_levels(
                        self.meter_id,
                        now - dt.timedelta(minutes=20),
                        now,
                    )
                    zen_added = self.store.upsert_zen_samples(self.meter_id, samples)

                if self.charger_id:
                    status = self.client.get_charger_status(self.charger_id)
                    if status:
                        self.store.insert_charger_sample(
                            self.charger_id,
                            status,
                            online=True,
                            sampled_at=now,
                        )

                self.last_poll_at = now.isoformat()
                self.last_poll_ok = True
                self.last_error = None
                result = {"ok": True, "zen_upserted": zen_added, "polled_at": self.last_poll_at}
            except (NexBlueError, OSError, ValueError) as exc:
                self.last_poll_at = now.isoformat()
                self.last_poll_ok = False
                self.last_error = str(exc)
                result = {"ok": False, "error": str(exc), "polled_at": self.last_poll_at}

        self.hub.broadcast("update", {"type": "poll", **result})
        return result

    def start_backfill(self, hours: int = 168) -> bool:
        if self.client is None:
            return False
        if self.backfilling:
            return False
        t = threading.Thread(
            target=self._run_backfill,
            args=(max(1, min(720, hours)),),
            name=f"nexblue-backfill-{hours}h",
            daemon=True,
        )
        t.start()
        return True

    def _run_backfill(self, hours: int) -> None:
        if self.client is None:
            return
        if not self._backfill_lock.acquire(blocking=False):
            return
        self.backfilling = True
        self.backfill_status = f"Fetching last {hours}h..."
        self.hub.broadcast("status", {"backfilling": True, "backfill_status": self.backfill_status})
        try:
            if not self.meter_id:
                self.discover_devices()
            if self.meter_id:
                samples = self.client.get_power_levels_chunked(self.meter_id, hours=hours, chunk_hours=24)
                self.store.upsert_zen_samples(self.meter_id, samples)
                self.backfill_status = f"Loaded {len(samples)} samples ({hours}h)"
            else:
                self.backfill_status = "No load balancer found"
        except Exception as exc:  # noqa: BLE001
            self.backfill_status = f"Backfill error: {exc}"
            self.last_error = str(exc)
        finally:
            self.backfilling = False
            self._backfill_lock.release()
            self.hub.broadcast(
                "update",
                {"type": "backfill", "backfilling": False, "backfill_status": self.backfill_status},
            )

    def _run_loop(self) -> None:
        # Initial poll & automatic 24h backfill if history is sparse
        self.poll_once()
        stats = self.store.get_stats()
        span_s = (
            (stats["zen_newest_epoch"] - stats["zen_oldest_epoch"])
            if stats["zen_oldest_epoch"] and stats["zen_newest_epoch"]
            else 0
        )
        if span_s < 6 * 3600 and self.initial_backfill_hours > 0:
            self.start_backfill(hours=self.initial_backfill_hours)

        while not self._stop.is_set():
            self._wake.wait(timeout=self.poll_interval_s)
            self._wake.clear()
            if self._stop.is_set():
                break
            self.poll_once()


class AppContext:
    def __init__(self, store: PowerStore, hub: SSEHub, collector: TelemetryCollector) -> None:
        self.store = store
        self.hub = hub
        self.collector = collector

    def build_overview(self) -> dict[str, Any]:
        site = self.store.get_meta("site") or {
            "charger_id": self.collector.charger_id,
            "product_name": "NexBlue Edge",
            "main_fuse_a": 16.0,
            "circuit_fuse_a": 16.0,
            "tz_id": "Europe/Stockholm",
            "currency": "SEK",
            "country": "SE",
            "load_balance_switch": True,
        }
        meter_id = self.store.get_meta("meter_id") or self.collector.meter_id
        latest_zen = self.store.get_latest_zen()
        latest_charger = self.store.get_latest_charger()
        stats = self.store.get_stats()

        now_epoch = int(dt.datetime.now(dt.timezone.utc).timestamp())
        cloud_lag_s = (now_epoch - latest_zen["ts_epoch"]) if latest_zen else None

        charger_view = None
        if latest_charger:
            charger_view = {
                **latest_charger,
                "online": bool(latest_charger["online"]),
                "state_label": charging_state_label(latest_charger["charging_state"]),
                "age_s": now_epoch - latest_charger["ts_epoch"],
            }

        # Compute quick 24h reference average for delta badge
        zen_24h = self.store.get_zen_range(now_epoch - 24 * 3600)
        avg_24h_kw = (
            round(sum(s["power_kw"] for s in zen_24h) / len(zen_24h), 3) if zen_24h else None
        )

        # Estimate house-only vs EV power
        total_kw = float(latest_zen["power_kw"]) if latest_zen else 0.0
        ev_kw = float(latest_charger["power_kw"]) if latest_charger else 0.0
        house_kw = max(0.0, total_kw - ev_kw)

        return {
            "server_time_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "site": {**site, "meter_id": meter_id},
            "live": {
                "total_kw": round(total_kw, 3),
                "house_kw": round(house_kw, 3),
                "ev_kw": round(ev_kw, 3),
                "avg_24h_kw": avg_24h_kw,
                "zen": latest_zen,
                "charger": charger_view,
                "cloud_lag_s": cloud_lag_s,
            },
            "storage": stats,
            "collector": {
                "online_mode": self.collector.client is not None,
                "poll_interval_s": self.collector.poll_interval_s,
                "last_poll_at": self.collector.last_poll_at,
                "last_poll_ok": self.collector.last_poll_ok,
                "last_error": self.collector.last_error,
                "backfilling": self.collector.backfilling,
                "backfill_status": self.collector.backfill_status,
                "sse_clients": self.hub.client_count,
            },
        }

    def _window_bounds(self, range_key: str) -> tuple[int, int]:
        seconds = RANGE_SECONDS.get(range_key, 24 * 3600)
        now_epoch = int(dt.datetime.now(dt.timezone.utc).timestamp())
        latest = self.store.get_latest_zen()
        # Anchor to newest sample if running offline with older seeded data
        anchor = now_epoch
        if self.collector.client is None and latest and latest["ts_epoch"] < now_epoch - seconds:
            anchor = latest["ts_epoch"]
        return anchor - seconds, anchor

    def build_timeseries(self, range_key: str) -> dict[str, Any]:
        since_epoch, until_epoch = self._window_bounds(range_key)
        zen = self.store.get_zen_range(since_epoch, until_epoch)
        charger = self.store.get_charger_range(since_epoch, until_epoch)
        max_pts = 480 if range_key in ("1h", "6h") else 360
        series = merge_charger_into_series(zen, charger, max_points=max_pts)
        return {
            "range": range_key,
            "raw_count": len(zen),
            "point_count": len(series),
            "points": series,
        }

    def build_analytics(self, range_key: str) -> dict[str, Any]:
        since_epoch, until_epoch = self._window_bounds(range_key)
        site = self.store.get_meta("site") or {}
        main_fuse_a = float(site.get("main_fuse_a", 16.0))
        tz_id = str(site.get("tz_id", "Europe/Stockholm"))
        zen = self.store.get_zen_range(since_epoch, until_epoch)
        charger = self.store.get_charger_range(since_epoch, until_epoch)
        result = analyze_patterns(zen, charger, main_fuse_a=main_fuse_a, tz_id=tz_id)
        return {"range": range_key, "tz_id": tz_id, **result}


def make_handler(ctx: AppContext):
    class DashboardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep console logs clean
            sys.stdout.write(f"[http] {self.address_string()} - {fmt % args}\n")
            sys.stdout.flush()

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (WEB_DIR / clean).resolve()
            if not str(target).startswith(str(WEB_DIR.resolve())) or not target.is_file():
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
                return
            mime, _ = mimetypes.guess_type(str(target))
            content = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def _serve_sse(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            q = ctx.hub.subscribe()
            try:
                hello = f"event: hello\ndata: {json.dumps({'ok': True})}\n\n".encode("utf-8")
                self.wfile.write(hello)
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=15)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                ctx.hub.unsubscribe(q)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/overview":
                self._send_json(ctx.build_overview())
            elif path == "/api/timeseries":
                range_key = (qs.get("range") or ["24h"])[0]
                self._send_json(ctx.build_timeseries(range_key))
            elif path == "/api/analytics":
                range_key = (qs.get("range") or ["24h"])[0]
                self._send_json(ctx.build_analytics(range_key))
            elif path == "/api/stream":
                self._serve_sse()
            elif path.startswith("/api/"):
                self._send_json({"error": "Unknown API route"}, status=HTTPStatus.NOT_FOUND)
            else:
                self._serve_static(path)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            # Drain optional request body cleanly
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > 0:
                self.rfile.read(min(length, 65536))

            if path == "/api/poll":
                result = ctx.collector.poll_once()
                self._send_json(result)
            elif path == "/api/backfill":
                try:
                    hours = int((qs.get("hours") or ["168"])[0])
                except ValueError:
                    hours = 168
                started = ctx.collector.start_backfill(hours=hours)
                self._send_json(
                    {
                        "started": started,
                        "backfilling": ctx.collector.backfilling,
                        "hours": hours,
                    }
                )
            else:
                self._send_json({"error": "Unknown API route"}, status=HTTPStatus.NOT_FOUND)

    return DashboardHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="NexBlue real-time power dashboard server.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")), help="Bind port (default: 8080)")
    parser.add_argument("--poll-seconds", type=int, default=30, help="Cloud poll interval in seconds (default: 30)")
    parser.add_argument("--db", type=Path, default=ROOT_DIR / "power_meter.db", help="SQLite DB path")
    parser.add_argument("--offline", action="store_true", help="Serve local SQLite data without calling NexBlue Cloud")
    args = parser.parse_args()

    load_dotenv(ROOT_DIR / ".env")

    store = PowerStore(args.db)
    if store.get_stats()["zen_count"] == 0:
        seeded = store.seed_from_dump(ROOT_DIR / "nexblue_dump.json")
        if seeded:
            print(f"[init] Seeded {seeded} initial Zen samples from nexblue_dump.json")

    client: NexBlueClient | None = None
    if not args.offline:
        username = os.environ.get("NEXBLUE_USERNAME", "").strip()
        password = os.environ.get("NEXBLUE_PASSWORD", "").strip()
        account_type = int(os.environ.get("NEXBLUE_ACCOUNT_TYPE", "0"))
        if username and password and username != "your-email@example.com":
            client = NexBlueClient(username, password, account_type=account_type)
            print(f"[init] Live NexBlue collector configured for {username} (poll every {args.poll_seconds}s)")
        else:
            print("[init] Warning: valid NEXBLUE_USERNAME/NEXBLUE_PASSWORD not found in .env — running in offline mode.")

    hub = SSEHub()
    collector = TelemetryCollector(store, hub, client, poll_interval_s=args.poll_seconds)
    ctx = AppContext(store, hub, collector)
    collector.start()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(ctx))
    server.daemon_threads = True

    def shutdown_handler(_signum: int, _frame: Any) -> None:
        print("\n[server] Shutting down...")
        collector.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)

    url = f"http://{args.host}:{args.port}"
    print(f"[server] Power Meter Dashboard running at {url}")
    try:
        server.serve_forever()
    finally:
        collector.stop()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
