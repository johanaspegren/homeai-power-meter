"""NexBlue Cloud OpenAPI client with automatic token management and backfill."""

from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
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


def _try_parse_json(raw: str) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _extract_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("data", "items", "list", "chargers", "load_balancers", "results"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


class NexBlueError(RuntimeError):
    """Raised on NexBlue API errors."""


class NexBlueClient:
    """Thread-safe client for the NexBlue Third-Party OpenAPI."""

    def __init__(
        self,
        username: str,
        password: str,
        account_type: int = 0,
        timeout: int = 15,
    ) -> None:
        self.username = username
        self.password = password
        self.account_type = account_type
        self.timeout = timeout

        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._expires_at: float = 0.0

    def _http(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        url = f"{BASE_URL}{path}"
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            if query:
                url = f"{url}?{query}"

        headers = {
            "Accept": "application/json",
            "User-Agent": "power-meter-dashboard/0.2",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"

        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, _try_parse_json(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            return exc.code, _try_parse_json(raw)
        except urllib.error.URLError as exc:
            raise NexBlueError(f"Network error calling {path}: {exc.reason}") from exc

    def _store_tokens(self, payload: Any) -> str:
        if not isinstance(payload, dict):
            raise NexBlueError("Unexpected auth response payload")
        source = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        token = source.get("access_token")
        if not isinstance(token, str) or not token:
            raise NexBlueError("Authentication succeeded without access_token")
        refresh = source.get("refresh_token")
        expires_in = source.get("expires_in", 3600)
        try:
            ttl = max(60, int(expires_in) - 120)
        except (TypeError, ValueError):
            ttl = 3000

        self._access_token = token
        if isinstance(refresh, str) and refresh:
            self._refresh_token = refresh
        self._expires_at = time.time() + ttl
        return token

    def authenticate(self, force_login: bool = False) -> str:
        with self._lock:
            now = time.time()
            if not force_login and self._access_token and now < self._expires_at:
                return self._access_token

            if not force_login and self._refresh_token:
                status, payload = self._http(
                    "POST",
                    "/openapi/account/refresh_token",
                    body={"refresh_token": self._refresh_token},
                )
                if 200 <= status < 300:
                    try:
                        return self._store_tokens(payload)
                    except NexBlueError:
                        pass

            status, payload = self._http(
                "POST",
                "/openapi/account/login",
                body={
                    "username": self.username,
                    "password": self.password,
                    "account_type": self.account_type,
                },
            )
            if status < 200 or status >= 300:
                raise NexBlueError(f"Login failed (HTTP {status}): {payload}")
            return self._store_tokens(payload)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        token = self.authenticate()
        status, payload = self._http(method, path, token=token, params=params, body=body)
        if status == 401:
            token = self.authenticate(force_login=True)
            status, payload = self._http(method, path, token=token, params=params, body=body)
        if status < 200 or status >= 300:
            raise NexBlueError(f"{method} {path} failed (HTTP {status}): {payload}")
        return payload

    def list_chargers(self) -> list[dict[str, Any]]:
        return _extract_list(self.request("GET", "/openapi/chargers"))

    def get_charger_info(self, serial_number: str) -> dict[str, Any]:
        payload = self.request("GET", f"/openapi/chargers/{urllib.parse.quote(serial_number)}")
        return payload if isinstance(payload, dict) else {}

    def get_charger_status(self, serial_number: str) -> dict[str, Any]:
        payload = self.request("GET", f"/openapi/chargers/{urllib.parse.quote(serial_number)}/cmd/status")
        return payload if isinstance(payload, dict) else {}

    def list_load_balancers(self) -> list[dict[str, Any]]:
        return _extract_list(self.request("GET", "/openapi/load_balancers"))

    def get_power_levels(
        self,
        serial_number: str,
        from_dt: dt.datetime,
        to_dt: dt.datetime,
    ) -> list[dict[str, Any]]:
        from_iso = from_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        to_iso = to_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = self.request(
            "GET",
            f"/openapi/load_balancers/{urllib.parse.quote(serial_number)}/statistics/power_levels",
            params={"from_date": from_iso, "to_date": to_iso},
        )
        return _extract_list(payload)

    def get_power_levels_chunked(
        self,
        serial_number: str,
        hours: int,
        chunk_hours: int = 24,
    ) -> list[dict[str, Any]]:
        """Fetch historical power_levels in safe time chunks."""
        now = dt.datetime.now(dt.timezone.utc)
        start = now - dt.timedelta(hours=max(1, hours))
        cursor = start
        seen: dict[str, dict[str, Any]] = {}

        while cursor < now:
            chunk_end = min(now, cursor + dt.timedelta(hours=chunk_hours))
            samples = self.get_power_levels(serial_number, cursor, chunk_end)
            for sample in samples:
                ts = sample.get("timestamp")
                if isinstance(ts, str):
                    seen[ts] = sample
            cursor = chunk_end

        return [seen[k] for k in sorted(seen.keys())]

    def get_energy_usage(
        self,
        serial_number: str,
        from_dt: dt.datetime,
        to_dt: dt.datetime,
        tz: str = "Europe/Stockholm",
        granularity: str = "hour",
    ) -> Any:
        from_iso = from_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        to_iso = to_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return self.request(
            "GET",
            f"/openapi/load_balancers/{urllib.parse.quote(serial_number)}/statistics/energy_usage",
            params={
                "from_date": from_iso,
                "to_date": to_iso,
                "tz": tz,
                "granularity": granularity,
            },
        )
