"""Smart pattern analysis for NexBlue 3-phase power & EV charger time-series."""

from __future__ import annotations

import datetime as dt
import math
import statistics
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


CHARGING_STATE_LABELS = {
    0: "Idle",
    1: "Connected",
    2: "Charging",
    3: "Finished",
    4: "Error",
    5: "Load Balancing",
    6: "Delayed",
    7: "Offline",
}


def charging_state_label(code: int | None) -> str:
    if code is None:
        return "Unknown"
    return CHARGING_STATE_LABELS.get(int(code), f"State {code}")


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = (len(sorted_vals) - 1) * p
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return sorted_vals[lo]
    frac = idx - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _get_tz(tz_id: str) -> dt.tzinfo:
    try:
        return ZoneInfo(tz_id)
    except ZoneInfoNotFoundError:
        return dt.timezone.utc


def _dominant_phase(dl1: float, dl2: float, dl3: float) -> str:
    deltas = [("L1", abs(dl1)), ("L2", abs(dl2)), ("L3", abs(dl3))]
    deltas.sort(key=lambda x: x[1], reverse=True)
    top_val = deltas[0][1]
    if top_val < 0.3:
        return "Unknown"
    active = [name for name, val in deltas if val >= top_val * 0.45 and val >= 0.8]
    if len(active) == 3:
        return "3-Phase"
    if len(active) == 2:
        return "+".join(sorted(active))
    return deltas[0][0]


def integrate_energy_kwh(samples: list[dict[str, Any]], max_gap_s: int = 600) -> float:
    """Trapezoidal integration of kW over timestamps, ignoring large telemetry gaps."""
    if len(samples) < 2:
        return 0.0
    total_kwh = 0.0
    for prev, curr in zip(samples, samples[1:]):
        dt_s = curr["ts_epoch"] - prev["ts_epoch"]
        if 0 < dt_s <= max_gap_s:
            avg_kw = 0.5 * (prev["power_kw"] + curr["power_kw"])
            total_kwh += avg_kw * (dt_s / 3600.0)
    return round(total_kwh, 3)


def detect_step_events(
    samples: list[dict[str, Any]],
    threshold_kw: float = 0.35,
    max_gap_s: int = 180,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Detect sudden load changes (appliance ON/OFF) and cluster recurring signatures."""
    if len(samples) < 3:
        return [], []

    events: list[dict[str, Any]] = []
    for prev, curr in zip(samples, samples[1:]):
        dt_s = curr["ts_epoch"] - prev["ts_epoch"]
        if dt_s <= 0 or dt_s > max_gap_s:
            continue
        dp = curr["power_kw"] - prev["power_kw"]
        if abs(dp) < threshold_kw:
            continue
        dl1 = curr["l1_a"] - prev["l1_a"]
        dl2 = curr["l2_a"] - prev["l2_a"]
        dl3 = curr["l3_a"] - prev["l3_a"]
        phase = _dominant_phase(dl1, dl2, dl3)
        events.append(
            {
                "ts_epoch": curr["ts_epoch"],
                "timestamp": curr["timestamp"],
                "direction": "on" if dp > 0 else "off",
                "delta_kw": round(dp, 3),
                "abs_kw": round(abs(dp), 3),
                "phase": phase,
                "from_kw": round(prev["power_kw"], 3),
                "to_kw": round(curr["power_kw"], 3),
                "delta_amps": {
                    "l1": round(dl1, 2),
                    "l2": round(dl2, 2),
                    "l3": round(dl3, 2),
                },
            }
        )

    # Cluster ON events by (phase, quantized magnitude bucket) to spot recurring loads
    clusters: dict[tuple[str, float], list[dict[str, Any]]] = {}
    on_events = [e for e in events if e["direction"] == "on"]
    off_events = [e for e in events if e["direction"] == "off"]

    for ev in on_events:
        # Quantize step size to nearest 0.25 kW bucket (or 0.5 kW for large loads)
        step = 0.5 if ev["abs_kw"] >= 2.0 else 0.25
        bucket = round(ev["abs_kw"] / step) * step
        key = (ev["phase"], round(bucket, 2))
        clusters.setdefault(key, []).append(ev)

    signatures: list[dict[str, Any]] = []
    for (phase, _bucket), group in clusters.items():
        group.sort(key=lambda e: e["ts_epoch"])
        avg_kw = statistics.fmean(e["abs_kw"] for e in group)

        # Estimate typical ON duration by matching next similar OFF event on same phase
        durations_min: list[float] = []
        for on_ev in group:
            for off_ev in off_events:
                if off_ev["ts_epoch"] <= on_ev["ts_epoch"]:
                    continue
                if off_ev["phase"] != phase:
                    continue
                # Similar magnitude within 35%
                if abs(off_ev["abs_kw"] - on_ev["abs_kw"]) <= max(0.25, on_ev["abs_kw"] * 0.35):
                    dur_min = (off_ev["ts_epoch"] - on_ev["ts_epoch"]) / 60.0
                    if 0.5 <= dur_min <= 360:
                        durations_min.append(dur_min)
                    break

        # Estimate repeat interval between ON events
        intervals_min: list[float] = []
        for a, b in zip(group, group[1:]):
            gap_min = (b["ts_epoch"] - a["ts_epoch"]) / 60.0
            if gap_min >= 2.0:
                intervals_min.append(gap_min)

        # Rough heuristic label for curiosity/readability
        hint = _guess_load_hint(avg_kw, phase, durations_min, intervals_min)
        signatures.append(
            {
                "phase": phase,
                "avg_delta_kw": round(avg_kw, 2),
                "occurrences": len(group),
                "avg_duration_min": round(statistics.fmean(durations_min), 1) if durations_min else None,
                "avg_cycle_min": round(statistics.fmean(intervals_min), 1) if intervals_min else None,
                "last_seen": group[-1]["timestamp"],
                "hint": hint,
            }
        )

    signatures.sort(key=lambda s: (s["occurrences"], s["avg_delta_kw"]), reverse=True)
    return events[-25:][::-1], signatures[:8]


def _guess_load_hint(
    avg_kw: float,
    phase: str,
    durations_min: list[float],
    intervals_min: list[float],
) -> str:
    avg_dur = statistics.fmean(durations_min) if durations_min else None
    avg_cyc = statistics.fmean(intervals_min) if intervals_min else None

    if phase == "3-Phase" and avg_kw >= 3.0:
        return "EV charger or 3-phase heat pump / boiler"
    if avg_kw >= 1.5 and avg_dur is not None and avg_dur <= 15:
        return "High-draw resistive heater (kettle / oven / dryer / water heater)"
    if 0.35 <= avg_kw <= 1.2 and avg_cyc is not None and 10 <= avg_cyc <= 90:
        return "Thermostatic cycling load (fridge / freezer / floor heating / pump)"
    if avg_kw >= 1.2:
        return "Medium-to-large single-phase appliance"
    return "Recurring single-phase load"


def merge_charger_into_series(
    zen_samples: list[dict[str, Any]],
    charger_samples: list[dict[str, Any]],
    max_points: int = 360,
) -> list[dict[str, Any]]:
    """Align charger power to zen timeline and downsample smoothly if needed."""
    if not zen_samples:
        return []

    # Build aligned rows using nearest preceding charger sample within 5 min
    c_idx = 0
    c_len = len(charger_samples)
    merged: list[dict[str, Any]] = []
    for z in zen_samples:
        z_ts = z["ts_epoch"]
        while c_idx + 1 < c_len and charger_samples[c_idx + 1]["ts_epoch"] <= z_ts:
            c_idx += 1
        charger_kw = 0.0
        if c_len > 0 and abs(charger_samples[c_idx]["ts_epoch"] - z_ts) <= 300:
            charger_kw = float(charger_samples[c_idx]["power_kw"])

        total_kw = float(z["power_kw"])
        house_kw = max(0.0, total_kw - charger_kw)
        merged.append(
            {
                "ts_epoch": z_ts,
                "timestamp": z["timestamp"],
                "power_kw": round(total_kw, 3),
                "charger_kw": round(charger_kw, 3),
                "house_kw": round(house_kw, 3),
                "l1_a": round(float(z["l1_a"]), 2),
                "l2_a": round(float(z["l2_a"]), 2),
                "l3_a": round(float(z["l3_a"]), 2),
            }
        )

    if len(merged) <= max_points:
        return merged

    # Bucket-average downsampling while preserving peaks nicely
    bucket_size = math.ceil(len(merged) / max_points)
    downsampled: list[dict[str, Any]] = []
    for i in range(0, len(merged), bucket_size):
        chunk = merged[i : i + bucket_size]
        mid = chunk[len(chunk) // 2]
        downsampled.append(
            {
                "ts_epoch": mid["ts_epoch"],
                "timestamp": mid["timestamp"],
                "power_kw": round(statistics.fmean(p["power_kw"] for p in chunk), 3),
                "peak_kw": round(max(p["power_kw"] for p in chunk), 3),
                "charger_kw": round(statistics.fmean(p["charger_kw"] for p in chunk), 3),
                "house_kw": round(statistics.fmean(p["house_kw"] for p in chunk), 3),
                "l1_a": round(statistics.fmean(p["l1_a"] for p in chunk), 2),
                "l2_a": round(statistics.fmean(p["l2_a"] for p in chunk), 2),
                "l3_a": round(statistics.fmean(p["l3_a"] for p in chunk), 2),
            }
        )
    return downsampled


def analyze_patterns(
    zen_samples: list[dict[str, Any]],
    charger_samples: list[dict[str, Any]],
    *,
    main_fuse_a: float = 16.0,
    tz_id: str = "Europe/Stockholm",
) -> dict[str, Any]:
    """Compute comprehensive pattern analytics over a window of Zen + Charger samples."""
    if not zen_samples:
        return {
            "sample_count": 0,
            "span_hours": 0.0,
            "energy_kwh": 0.0,
            "baseload_kw": 0.0,
            "avg_kw": 0.0,
            "peak_kw": 0.0,
            "peak_timestamp": None,
            "phase_analysis": None,
            "hourly_profile": [],
            "weekday_profile": [],
            "recent_events": [],
            "load_signatures": [],
            "insights": [
                {
                    "severity": "info",
                    "title": "Waiting for telemetry",
                    "detail": "No NexBlue Zen samples recorded in this time window yet.",
                }
            ],
        }

    tz = _get_tz(tz_id)
    powers = [float(s["power_kw"]) for s in zen_samples]
    sorted_powers = sorted(powers)

    avg_kw = statistics.fmean(powers)
    baseload_kw = _percentile(sorted_powers, 0.10)
    p95_kw = _percentile(sorted_powers, 0.95)
    peak_sample = max(zen_samples, key=lambda s: float(s["power_kw"]))
    peak_kw = float(peak_sample["power_kw"])
    energy_kwh = integrate_energy_kwh(zen_samples)
    span_hours = max(0.0, (zen_samples[-1]["ts_epoch"] - zen_samples[0]["ts_epoch"]) / 3600.0)

    # Phase balance & fuse headroom
    l1_vals = [float(s["l1_a"]) for s in zen_samples]
    l2_vals = [float(s["l2_a"]) for s in zen_samples]
    l3_vals = [float(s["l3_a"]) for s in zen_samples]

    phase_means = [statistics.fmean(l1_vals), statistics.fmean(l2_vals), statistics.fmean(l3_vals)]
    phase_peaks = [max(l1_vals), max(l2_vals), max(l3_vals)]
    phase_p95 = [
        _percentile(sorted(l1_vals), 0.95),
        _percentile(sorted(l2_vals), 0.95),
        _percentile(sorted(l3_vals), 0.95),
    ]
    total_mean_a = sum(phase_means)
    phase_shares = [
        round((m / total_mean_a) * 100.0, 1) if total_mean_a > 0.05 else 33.3
        for m in phase_means
    ]

    dominant_idx = max(range(3), key=lambda i: phase_means[i])
    hottest_peak_idx = max(range(3), key=lambda i: phase_peaks[i])
    dominant_share = phase_shares[dominant_idx]
    max_phase_peak = phase_peaks[hottest_peak_idx]
    fuse_utilization_pct = round((max_phase_peak / main_fuse_a) * 100.0, 1) if main_fuse_a > 0 else 0.0

    # Imbalance score 0..100 (0 = perfectly equal 33.3% each, 100 = all load on one phase)
    imbalance_score = round(min(100.0, max(0.0, (dominant_share - 33.33) / 66.67 * 100.0)), 1)

    phase_analysis = {
        "main_fuse_a": main_fuse_a,
        "phases": [
            {
                "name": f"L{i + 1}",
                "avg_a": round(phase_means[i], 2),
                "p95_a": round(phase_p95[i], 2),
                "peak_a": round(phase_peaks[i], 2),
                "share_pct": phase_shares[i],
                "peak_fuse_pct": round((phase_peaks[i] / main_fuse_a) * 100.0, 1) if main_fuse_a > 0 else 0.0,
                "headroom_a": round(max(0.0, main_fuse_a - phase_peaks[i]), 2),
            }
            for i in range(3)
        ],
        "dominant_phase": f"L{dominant_idx + 1}",
        "dominant_share_pct": dominant_share,
        "hottest_phase": f"L{hottest_peak_idx + 1}",
        "max_phase_peak_a": round(max_phase_peak, 2),
        "fuse_utilization_pct": fuse_utilization_pct,
        "imbalance_score": imbalance_score,
    }

    # Hourly profile (0..23 in local time)
    hourly_buckets: dict[int, list[float]] = {h: [] for h in range(24)}
    weekday_buckets: dict[int, list[float]] = {d: [] for d in range(7)}
    for s in zen_samples:
        local_dt = dt.datetime.fromtimestamp(s["ts_epoch"], tz=dt.timezone.utc).astimezone(tz)
        hourly_buckets[local_dt.hour].append(float(s["power_kw"]))
        weekday_buckets[local_dt.weekday()].append(float(s["power_kw"]))

    hourly_profile = []
    for h in range(24):
        vals = hourly_buckets[h]
        hourly_profile.append(
            {
                "hour": h,
                "label": f"{h:02d}:00",
                "avg_kw": round(statistics.fmean(vals), 3) if vals else None,
                "peak_kw": round(max(vals), 3) if vals else None,
                "min_kw": round(min(vals), 3) if vals else None,
                "count": len(vals),
            }
        )

    day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    weekday_profile = []
    for d in range(7):
        vals = weekday_buckets[d]
        weekday_profile.append(
            {
                "day": d,
                "label": day_names[d],
                "avg_kw": round(statistics.fmean(vals), 3) if vals else None,
                "peak_kw": round(max(vals), 3) if vals else None,
                "count": len(vals),
            }
        )

    # Step events & recurring signatures
    recent_events, load_signatures = detect_step_events(zen_samples)

    # EV charger summary in this window
    charger_energy_kwh = integrate_energy_kwh(charger_samples) if len(charger_samples) >= 2 else 0.0
    charger_peak_kw = max((float(c["power_kw"]) for c in charger_samples), default=0.0)

    # Automated insights
    insights: list[dict[str, Any]] = []

    if dominant_share >= 55.0:
        insights.append(
            {
                "severity": "warn",
                "title": f"Heavy phase skew on {phase_analysis['dominant_phase']} ({dominant_share:.0f}%)",
                "detail": (
                    f"{phase_analysis['dominant_phase']} averages {phase_means[dominant_idx]:.1f} A "
                    f"(peak {phase_peaks[dominant_idx]:.1f} A / {main_fuse_a:.0f} A fuse), while the other "
                    f"two phases carry much less. Dynamic load balancing for your Edge 2 will be constrained "
                    f"by {phase_analysis['dominant_phase']} first."
                ),
            }
        )
    else:
        insights.append(
            {
                "severity": "good",
                "title": "Balanced 3-phase load",
                "detail": (
                    f"Phase shares are L1 {phase_shares[0]:.0f}%, L2 {phase_shares[1]:.0f}%, "
                    f"L3 {phase_shares[2]:.0f}% with {main_fuse_a - max_phase_peak:.1f} A peak fuse headroom."
                ),
            }
        )

    if fuse_utilization_pct >= 80.0:
        insights.append(
            {
                "severity": "warn",
                "title": f"High fuse utilization on {phase_analysis['hottest_phase']} ({fuse_utilization_pct:.0f}%)",
                "detail": (
                    f"Peak current reached {max_phase_peak:.1f} A on {phase_analysis['hottest_phase']} "
                    f"(main fuse {main_fuse_a:.0f} A). Only {max(0.0, main_fuse_a - max_phase_peak):.1f} A headroom remained."
                ),
            }
        )

    monthly_baseload_kwh = round(baseload_kw * 24.0 * 30.0, 0)
    insights.append(
        {
            "severity": "info",
            "title": f"Baseload floor: {baseload_kw:.2f} kW",
            "detail": (
                f"10th-percentile standby draw is {baseload_kw:.2f} kW (~{baseload_kw * 24:.1f} kWh/day "
                f"or ~{monthly_baseload_kwh:.0f} kWh/month if constant)."
            ),
        }
    )

    if load_signatures:
        top = load_signatures[0]
        cyc = f" every ~{top['avg_cycle_min']:.0f} min" if top["avg_cycle_min"] else ""
        dur = f" for ~{top['avg_duration_min']:.0f} min" if top["avg_duration_min"] else ""
        insights.append(
            {
                "severity": "info",
                "title": f"Recurring load detected: +{top['avg_delta_kw']:.2f} kW on {top['phase']}",
                "detail": (
                    f"Seen {top['occurrences']}× in this window{dur}{cyc}. "
                    f"Likely: {top['hint']}."
                ),
            }
        )

    populated_hours = [h for h in hourly_profile if h["avg_kw"] is not None]
    if len(populated_hours) >= 4:
        peak_h = max(populated_hours, key=lambda h: h["avg_kw"])
        low_h = min(populated_hours, key=lambda h: h["avg_kw"])
        insights.append(
            {
                "severity": "info",
                "title": f"Peak hour {peak_h['label']} ({peak_h['avg_kw']:.2f} kW avg)",
                "detail": (
                    f"Quietest hour is {low_h['label']} at {low_h['avg_kw']:.2f} kW avg — "
                    f"best window for low-stress EV charging."
                ),
            }
        )

    return {
        "sample_count": len(zen_samples),
        "span_hours": round(span_hours, 2),
        "energy_kwh": energy_kwh,
        "baseload_kw": round(baseload_kw, 3),
        "avg_kw": round(avg_kw, 3),
        "p95_kw": round(p95_kw, 3),
        "peak_kw": round(peak_kw, 3),
        "peak_timestamp": peak_sample["timestamp"],
        "charger_energy_kwh": charger_energy_kwh,
        "charger_peak_kw": round(charger_peak_kw, 3),
        "phase_analysis": phase_analysis,
        "hourly_profile": hourly_profile,
        "weekday_profile": weekday_profile,
        "recent_events": recent_events,
        "load_signatures": load_signatures,
        "insights": insights,
    }
