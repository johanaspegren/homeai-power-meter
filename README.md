# NexBlue Power Meter — Real-Time Dashboard & Pattern Analysis

Local web dashboard and SQLite time-series collector for **NexBlue Zen** smart meters and **NexBlue Edge** EV chargers. Zero external Python or JS dependencies (Python 3 standard library + HTML5 Canvas + Server-Sent Events).

## Quick Start

1. Ensure `.env` has your NexBlue app credentials (copied from `.env.example`):
   ```env
   NEXBLUE_USERNAME=your-email@example.com
   NEXBLUE_PASSWORD=your-password
   NEXBLUE_ACCOUNT_TYPE=0
   ```
2. Start the server:
   ```bash
   python3 server.py
   ```
3. Open **http://127.0.0.1:8080** in your browser.

On startup, the server automatically:
- Discovers your NexBlue Zen meter and Edge charger
- Backfills the last **24 hours** of 1-minute samples into `power_meter.db` (click **Backfill 7D** in the UI for a full week)
- Polls every **30 seconds** in the background and streams updates live to the browser via Server-Sent Events (`/api/stream`)

## Options

```bash
python3 server.py --port 8080 --poll-seconds 30
python3 server.py --offline   # Serve local SQLite data without calling NexBlue Cloud
```

## Architecture

- `nexblue_client.py` — NexBlue OpenAPI client with automatic token refresh & chunked backfill
- `storage.py` — Local SQLite time-series database (`power_meter.db`) for Zen & Edge telemetry
- `analytics.py` — Pattern analysis engine (baseload detection, 3-phase balance & fuse headroom, 24h load signature, step-change & cycling appliance detection)
- `server.py` — Multi-threaded HTTP server, background poller, REST API (`/api/overview`, `/api/timeseries`, `/api/analytics`, `/api/poll`, `/api/backfill`), and SSE stream (`/api/stream`)
- `web/` — Real-time dashboard UI (`index.html`, `styles.css`, `app.js`)
