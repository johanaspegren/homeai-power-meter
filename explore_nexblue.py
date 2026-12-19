#!/usr/bin/env python3
"""Explore NexBlue Cloud OpenAPI: discover devices and inspect power data.

Zero external dependencies (Python 3 standard library only).
Reads credentials from environment variables or a local .env file,
or prompts interactively if not provided.
"""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

BASE_URL = "https://api.nexblue.com/third_party"


def load_dotenv(path: Path) -> None:
    """Minimal .env loader (does not overwrite existing environment variables)."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def api_request(
    method: str,
    path: str,
    *,
    token: str | None = None,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = 15,
) -> tuple[int, Any]:
    """Perform an HTTP request and return (status_code, parsed_json_or_text)."""
    url = f"{BASE_URL}{path}"
    if params:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        if query:
            url = f"{url}?{query}"

    headers = {
        "Accept": "application/json",
        "User-Agent": "nexblue-explorer/0.1",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, _try_parse_json(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, _try_parse_json(raw)
    except urllib.error.URLError as exc:
        return 0, {"error": f"Connection failed: {exc.reason}"}


def _try_parse_json(raw: str) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def login(username: str, password: str, account_type: int) -> tuple[str, dict[str, Any]]:
    status, payload = api_request(
        "POST",
        "/openapi/account/login",
        body={
            "username": username,
            "password": password,
            "account_type": account_type,
        },
    )
    if status < 200 or status >= 300:
        raise RuntimeError(f"Login failed (HTTP {status}): {json.dumps(payload, indent=2)}")

    token = _extract_token(payload)
    if not token:
        safe_keys = list(payload.keys()) if isinstance(payload, dict) else type(payload).__name__
        raise RuntimeError(f"Login succeeded (HTTP {status}) but no access_token found in keys: {safe_keys}")

    # Return metadata without exposing secrets
    meta = {}
    if isinstance(payload, dict):
        for k in ("token_type", "expires_in", "scope", "account_type"):
            if k in payload:
                meta[k] = payload[k]
    return token, meta


def _extract_token(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("access_token"), str):
        return payload["access_token"]
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("access_token"), str):
        return data["access_token"]
    return None


def _extract_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("data", "items", "list", "chargers", "load_balancers", "locations", "results"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _extract_id(item: dict[str, Any], preferred_keys: tuple[str, ...]) -> str | None:
    for key in preferred_keys:
        val = item.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def fetch_load_balancer_power_levels(token: str, lb_id: str) -> dict[str, Any]:
    """Query recent power_levels samples, trying common time-range parameter formats."""
    now = dt.datetime.now(dt.timezone.utc)
    start = now - dt.timedelta(minutes=30)

    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    start_iso = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_ts = int(now.timestamp())
    start_ts = int(start.timestamp())

    param_variants = [
        {"from_date": start_iso, "to_date": now_iso},
        {"start_time": start_ts, "end_time": now_ts},
        {"from": start_iso, "to": now_iso},
        {},
    ]

    last_result: dict[str, Any] = {}
    for params in param_variants:
        status, payload = api_request(
            "GET",
            f"/openapi/load_balancers/{urllib.parse.quote(lb_id)}/statistics/power_levels",
            token=token,
            params=params,
        )
        last_result = {"http_status": status, "params": params, "response": payload}
        if 200 <= status < 300:
            return last_result
    return last_result


def fetch_load_balancer_energy_usage(token: str, lb_id: str) -> dict[str, Any]:
    """Query today's energy_usage statistics."""
    now = dt.datetime.now(dt.timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    start_iso = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_ts = int(now.timestamp())
    start_ts = int(start.timestamp())

    param_variants = [
        {"from_date": start_iso, "to_date": now_iso},
        {"start_time": start_ts, "end_time": now_ts},
        {"from": start_iso, "to": now_iso},
        {},
    ]

    last_result: dict[str, Any] = {}
    for params in param_variants:
        status, payload = api_request(
            "GET",
            f"/openapi/load_balancers/{urllib.parse.quote(lb_id)}/statistics/energy_usage",
            token=token,
            params=params,
        )
        last_result = {"http_status": status, "params": params, "response": payload}
        if 200 <= status < 300:
            return last_result
    return last_result


def explore(token: str) -> dict[str, Any]:
    report: dict[str, Any] = {
        "fetched_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "locations": None,
        "chargers": None,
        "charger_details": {},
        "load_balancers": None,
        "load_balancer_details": {},
    }

    # 1. Locations
    status, locations_payload = api_request("GET", "/openapi/locations", token=token)
    report["locations"] = {"http_status": status, "response": locations_payload}

    # 2. Chargers
    status, chargers_payload = api_request("GET", "/openapi/chargers", token=token)
    report["chargers"] = {"http_status": status, "response": chargers_payload}

    for charger in _extract_items(chargers_payload):
        cid = _extract_id(charger, ("serial_number", "charger_id", "id"))
        if not cid:
            continue
        detail_status, detail_payload = api_request(
            "GET", f"/openapi/chargers/{urllib.parse.quote(cid)}", token=token
        )
        cmd_status, cmd_payload = api_request(
            "GET", f"/openapi/chargers/{urllib.parse.quote(cid)}/cmd/status", token=token
        )
        report["charger_details"][cid] = {
            "info": {"http_status": detail_status, "response": detail_payload},
            "cmd_status": {"http_status": cmd_status, "response": cmd_payload},
        }

    # 3. Load Balancers (e.g., NexBlue Zen)
    status, lbs_payload = api_request("GET", "/openapi/load_balancers", token=token)
    report["load_balancers"] = {"http_status": status, "response": lbs_payload}

    for lb in _extract_items(lbs_payload):
        lb_id = _extract_id(lb, ("serial_number", "load_balancer_id", "id"))
        if not lb_id:
            continue
        info_status, info_payload = api_request(
            "GET", f"/openapi/load_balancers/{urllib.parse.quote(lb_id)}", token=token
        )
        cmd_status, cmd_payload = api_request(
            "GET", f"/openapi/load_balancers/{urllib.parse.quote(lb_id)}/cmd/status", token=token
        )
        power_levels = fetch_load_balancer_power_levels(token, lb_id)
        energy_usage = fetch_load_balancer_energy_usage(token, lb_id)
        report["load_balancer_details"][lb_id] = {
            "info": {"http_status": info_status, "response": info_payload},
            "cmd_status": {"http_status": cmd_status, "response": cmd_payload},
            "power_levels": power_levels,
            "energy_usage": energy_usage,
        }

    return report


def print_summary(report: dict[str, Any]) -> None:
    print("\n=== SUMMARY ===")

    chargers = _extract_items((report.get("chargers") or {}).get("response"))
    print(f"Chargers found: {len(chargers)}")
    for cid, details in report.get("charger_details", {}).items():
        cmd = details.get("cmd_status", {})
        resp = cmd.get("response")
        if cmd.get("http_status") == 200 and isinstance(resp, dict):
            data = resp.get("data", resp) if isinstance(resp.get("data"), dict) else resp
            print(
                f"  - Charger {cid}: "
                f"state={data.get('charging_state')}, "
                f"power={data.get('power')}, "
                f"currents={data.get('current_list')}, "
                f"voltages={data.get('voltage_list')}, "
                f"energy={data.get('energy')}"
            )
        else:
            print(f"  - Charger {cid}: /cmd/status HTTP {cmd.get('http_status')}")

    lbs = _extract_items((report.get("load_balancers") or {}).get("response"))
    print(f"Load balancers (Zen) found: {len(lbs)}")
    for lb_id, details in report.get("load_balancer_details", {}).items():
        pl = details.get("power_levels", {})
        resp = pl.get("response")
        samples = _extract_items(resp)
        if pl.get("http_status") == 200 and samples:
            latest = samples[-1]
            print(f"  - Load balancer {lb_id}: latest sample = {json.dumps(latest)}")
        else:
            print(f"  - Load balancer {lb_id}: power_levels HTTP {pl.get('http_status')} (samples={len(samples)})")


def main() -> int:
    parser = argparse.ArgumentParser(description="Explore NexBlue Cloud OpenAPI data.")
    parser.add_argument(
        "--save",
        type=Path,
        default=None,
        help="Optional path to save the full JSON dump (no credentials or tokens are written).",
    )
    parser.add_argument(
        "--summary-only",
        action="store_true",
        help="Only print the short summary instead of the full raw JSON responses.",
    )
    args = parser.parse_args()

    load_dotenv(Path(__file__).resolve().parent / ".env")

    username = os.environ.get("NEXBLUE_USERNAME") or input("NexBlue email: ").strip()
    password = os.environ.get("NEXBLUE_PASSWORD") or getpass.getpass("NexBlue password: ")
    account_type = int(os.environ.get("NEXBLUE_ACCOUNT_TYPE", "0"))

    if not username or not password:
        print("Error: username and password are required.", file=sys.stderr)
        return 1

    print(f"Logging in to {BASE_URL} as {username} (account_type={account_type})...")
    try:
        token, meta = login(username, password, account_type)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Authenticated! Token metadata: {json.dumps(meta)}")

    report = explore(token)
    print_summary(report)

    if not args.summary_only:
        print("\n=== RAW API RESPONSES ===")
        print(json.dumps(report, indent=2, ensure_ascii=False))

    if args.save:
        args.save.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"\nSaved full JSON dump to {args.save}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
