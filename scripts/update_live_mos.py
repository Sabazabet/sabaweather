#!/usr/bin/env python3
"""
SabaWeather v5.1.0 — Zero-Double-Counting Day/Night Live MOS (North Iran)
Pure Python standard library (zero external pip dependencies).

Runs on GitHub Actions every 6 hours:
  1. Fetches live METAR observations from the 5 Caspian airports
     (OINR Ramsar, OINN Nowshahr, OIGG Rasht, OINZ Sari, OING Gorgan).
  2. Fetches 24h-lead previous-run forecasts for all 9 global models via
     Open-Meteo Previous Runs API (with batch-to-single fallback & 2-day window).
  3. Subtracts each airport's exact 45-station diurnal seasonal baseline BEFORE
     updating the Day/Night split 1D Kalman filter — guaranteeing ZERO
     double-counting with the frontend's 45-station calibration.
  4. Applies Empirical Bayes shrinkage (n / (n + 12)) to 14-day model skill
     multipliers so small sample sizes never overfit, and activates only when
     sample_count >= 15.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parent.parent
LIVE_CAL_PATH = ROOT / "live-cal.json"
HIST_PATH = ROOT / "scripts" / "mos-history.json"

# Exact 45-station seasonal baseline profiles [DJF, MAM, JJA, SON] matching index.html calProfileOf()
STATIONS = [
    {
        "icao": "OINR", "name": "Ramsar", "lat": 36.9099, "lon": 50.6796, "elev": -21,
        "base_tmax": [1.161, 0.654, 1.612, 1.792],
        "base_tmin": [-0.632, 0.355, 0.326, -0.078],
    },
    {
        "icao": "OINN", "name": "Nowshahr", "lat": 36.6633, "lon": 51.4647, "elev": -19,
        "base_tmax": [0.952, 0.598, 1.482, 1.460],
        "base_tmin": [-0.855, -0.139, -0.366, -0.764],
    },
    {
        "icao": "OIGG", "name": "Rasht", "lat": 37.3250, "lon": 49.6058, "elev": -12,
        "base_tmax": [1.378, 1.144, 1.444, 1.438],
        "base_tmin": [0.130, 0.230, 0.192, 0.188],
    },
    {
        "icao": "OINZ", "name": "Sari", "lat": 36.6358, "lon": 53.1936, "elev": 11,
        "base_tmax": [1.221, 0.614, 0.339, 1.153],
        "base_tmin": [-0.135, 0.806, 0.162, 0.107],
    },
    {
        "icao": "OING", "name": "Gorgan", "lat": 36.9094, "lon": 54.4014, "elev": -7,
        "base_tmax": [0.0, 0.0, 0.0, 0.0],
        "base_tmin": [0.0, 0.0, 0.0, 0.0],
    },
]
STATION_BY_ICAO = {s["icao"]: s for s in STATIONS}

MODELS = [
    "ecmwf_ifs025",
    "ecmwf_aifs025",
    "icon_seamless",
    "ukmo_seamless",
    "meteofrance_arpege_world",
    "gfs_seamless",
    "gem_seamless",
    "jma_gsm",
    "cma_grapes_global",
]

WINDOW_DAYS = 14
MAX_LOG_ENTRIES = 600
MIN_ACTIVE_SAMPLES = 15
SHRINKAGE_PRIOR_N = 12.0
TEHRAN_OFFSET_SEC = 3 * 3600 + 1800  # UTC+03:30
USER_AGENT = "SabaWeather-LiveMOS/5.1.0 (+https://sabazabet.github.io/sabaweather/)"


def season_idx(month: int) -> int:
    if month == 12 or month <= 2:
        return 0  # DJF
    if month <= 5:
        return 1  # MAM
    if month <= 8:
        return 2  # JJA
    return 3      # SON


def station_baseline_bias(icao: str, obs_ts: int) -> tuple[float, str]:
    """Return (diurnal_45station_baseline_bias_C, 'day'|'night') at Tehran local time."""
    teh_dt = dt.datetime.fromtimestamp(obs_ts + TEHRAN_OFFSET_SEC, tz=dt.timezone.utc)
    hr = teh_dt.hour + teh_dt.minute / 60.0
    period = "day" if 8.0 <= hr < 20.0 else "night"
    st = STATION_BY_ICAO.get(icao)
    if not st:
        return 0.0, period
    si = season_idx(teh_dt.month)
    b_max = st["base_tmax"][si]
    b_min = st["base_tmin"][si]
    # Exact same cosine diurnal curve used in index.html omHours()
    f_day = 0.5 * (1.0 - math.cos((hr - 4.0) * math.pi / 12.0))
    return b_min + (b_max - b_min) * f_day, period


def http_get_text(url: str, timeout: int = 18) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_metar_lines(icaos: list[str]) -> dict[str, str]:
    joined = ",".join(icaos)
    urls = [
        f"https://metar.vatsim.net/{joined}",
        f"https://aviationweather.gov/api/data/metar?ids={joined}&format=raw",
    ]
    for url in urls:
        try:
            txt = http_get_text(url, timeout=15)
            out: dict[str, str] = {}
            for ln in txt.splitlines():
                ln = ln.strip()
                if len(ln) >= 4:
                    code = ln[:4].upper()
                    if code in icaos:
                        out[code] = ln
            if out:
                return out
        except Exception as exc:
            print(f"[warn] METAR source failed ({url}): {exc}", file=sys.stderr)
    return {}


def parse_metar_temp(line: str, now_utc: dt.datetime) -> dict | None:
    line = re.sub(r"\s+", " ", line.strip())
    tm_m = re.search(r"\b(\d{2})(\d{2})(\d{2})Z\b", line)
    td_m = re.search(r"(?:^|\s)(M?\d{2})/(M?\d{2})(?:\s|$)", line)
    if not tm_m or not td_m:
        return None
    dd, hh, mm = int(tm_m.group(1)), int(tm_m.group(2)), int(tm_m.group(3))

    best_dt = None
    best_diff = 1e18
    for dm in (-1, 0, 1):
        y = now_utc.year
        m = now_utc.month + dm
        if m < 1:
            m += 12
            y -= 1
        elif m > 12:
            m -= 12
            y += 1
        try:
            cand = dt.datetime(y, m, dd, hh, mm, tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        diff = abs((now_utc - cand).total_seconds())
        if diff < best_diff:
            best_diff = diff
            best_dt = cand

    if best_dt is None:
        return None
    age_min = (now_utc - best_dt).total_seconds() / 60.0
    if age_min < -25 or age_min > 180:
        return None

    def parse_t(tok: str) -> float:
        return -float(tok[1:]) if tok.startswith("M") else float(tok)

    temp = parse_t(td_m.group(1))
    dew = parse_t(td_m.group(2))
    rounded = best_dt.replace(minute=0, second=0, microsecond=0)
    if best_dt.minute >= 30:
        rounded += dt.timedelta(hours=1)
    return {
        "obs_ts": int(best_dt.timestamp()),
        "hour_iso": rounded.strftime("%Y-%m-%dT%H:00"),
        "temp": temp,
        "dew": dew,
    }


def _fetch_prev_group(st: dict, hour_iso: str, grp: list[str]) -> dict[str, float]:
    url = (
        "https://previous-runs-api.open-meteo.com/v1/forecast"
        f"?latitude={st['lat']:.4f}&longitude={st['lon']:.4f}"
        f"&elevation={int(st['elev'])}"
        "&hourly=temperature_2m_previous_day1"
        f"&models={','.join(grp)}"
        "&past_days=1&forecast_days=2&timezone=UTC"
    )
    data = json.loads(http_get_text(url, timeout=20))
    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    if hour_iso not in times:
        return {}
    idx = times.index(hour_iso)
    res: dict[str, float] = {}
    for mid in grp:
        col = hourly.get(f"temperature_2m_previous_day1_{mid}")
        if not col and len(grp) == 1:
            col = hourly.get("temperature_2m_previous_day1")
        if col and idx < len(col) and col[idx] is not None:
            val = float(col[idx])
            if math.isfinite(val):
                res[mid] = round(val, 2)
    return res


def fetch_prev_run_temps(st: dict, hour_iso: str) -> dict[str, float]:
    out: dict[str, float] = {}
    groups = [MODELS[:5], MODELS[5:]]
    for grp in groups:
        try:
            out.update(_fetch_prev_group(st, hour_iso, grp))
        except Exception as exc:
            print(f"[warn] Batch previous-runs failed for {st['icao']} ({grp}): {exc}; falling back per-model", file=sys.stderr)
            for mid in grp:
                try:
                    out.update(_fetch_prev_group(st, hour_iso, [mid]))
                except Exception as exc1:
                    print(f"[warn] Single-model previous-runs failed for {st['icao']} ({mid}): {exc1}", file=sys.stderr)
    if "ecmwf_ifs025" in out and "ecmwf_ifs" not in out:
        out["ecmwf_ifs"] = out["ecmwf_ifs025"]
    return out


def kalman_update(state: dict, measurement: float, ts: int, q: float = 0.06, r: float = 2.0) -> dict:
    x = float(state.get("x", 0.0))
    p = float(state.get("p", 1.0))
    prev_ts = int(state.get("ts", 0))
    n = int(state.get("n", 0))
    if prev_ts > 0 and ts > prev_ts:
        dt_h = (ts - prev_ts) / 3600.0
        if dt_h > 18.0:
            x *= math.exp(-(dt_h - 18.0) / 60.0)
    p_pred = p + q
    k_gain = p_pred / (p_pred + r)
    x_new = x + k_gain * (measurement - x)
    p_new = (1.0 - k_gain) * p_pred
    x_new = max(-1.8, min(1.8, x_new))
    return {"x": round(x_new, 3), "p": round(p_new, 4), "ts": ts, "n": n + 1}


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def load_history() -> dict:
    if HIST_PATH.exists():
        try:
            with open(HIST_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("obs_log"), list):
                return data
        except Exception as exc:
            print(f"[warn] Could not read history: {exc}", file=sys.stderr)
    return {"version": "5.1.0", "obs_log": []}


def compute_calibration(hist: dict, now_utc: dt.datetime) -> dict:
    now_ts = int(now_utc.timestamp())
    cutoff_ts = now_ts - WINDOW_DAYS * 86400
    obs_log = [e for e in hist.get("obs_log", []) if isinstance(e, dict) and int(e.get("ts", 0)) >= cutoff_ts]
    obs_log.sort(key=lambda e: int(e.get("ts", 0)))
    if len(obs_log) > MAX_LOG_ENTRIES:
        obs_log = obs_log[-MAX_LOG_ENTRIES:]
    hist["version"] = "5.1.0"
    hist["obs_log"] = obs_log

    # 1) Rebuild Day/Night residual Kalman strictly from the rolling 14-day obs_log
    #    (seamless upgrade from v5.0.1 history + guaranteed zero double-counting!)
    ks_north = {"day": {"x": 0.0, "p": 1.0, "ts": 0, "n": 0}, "night": {"x": 0.0, "p": 1.0, "ts": 0, "n": 0}}
    ks_icao: dict[str, dict[str, dict]] = {}

    all_keys = ["ecmwf_ifs"] + MODELS
    err_sum = {k: 0.0 for k in all_keys}
    wt_sum = {k: 0.0 for k in all_keys}
    cnt = {k: 0 for k in all_keys}
    half_life = 7.0 * 86400.0

    for rec in obs_log:
        obs_t = rec.get("obs_temp")
        fcst = rec.get("fcst") or {}
        ts = int(rec.get("ts", now_ts))
        icao = str(rec.get("icao", ""))
        if obs_t is None or not isinstance(fcst, dict) or not fcst:
            continue

        base_bias, period = station_baseline_bias(icao, ts)
        # Update residual Kalman using post-45-station calibrated median forecast
        vals = [float(v) for k, v in fcst.items() if k != "ecmwf_ifs" and v is not None]
        if len(vals) >= 3:
            med_raw = median(vals)
            residual_err = float(obs_t) - (med_raw + base_bias)
            if abs(residual_err) <= 8.0:
                ks_north[period] = kalman_update(ks_north[period], residual_err, ts)
                st_ks = ks_icao.setdefault(
                    icao,
                    {"day": {"x": 0.0, "p": 1.0, "ts": 0, "n": 0}, "night": {"x": 0.0, "p": 1.0, "ts": 0, "n": 0}},
                )
                st_ks[period] = kalman_update(st_ks[period], residual_err, ts)

        # Time-weighted MAE per model (evaluating each model after baseline bias)
        w = math.exp(-math.log(2.0) * max(0, now_ts - ts) / half_life)
        for k in all_keys:
            fv = fcst.get(k)
            if fv is None:
                continue
            err_sum[k] += w * abs(float(obs_t) - (float(fv) + base_bias))
            wt_sum[k] += w
            cnt[k] += 1

    model_mae: dict[str, float] = {}
    inv_scores: dict[str, float] = {}
    for k in all_keys:
        if cnt[k] >= 3 and wt_sum[k] > 0:
            mae = err_sum[k] / wt_sum[k]
            model_mae[k] = round(mae, 2)
            inv_scores[k] = 1.0 / max(0.7, mae)

    med_inv = median(inv_scores.values()) if inv_scores else 1.0
    model_mult: dict[str, float] = {}
    for k in all_keys:
        if k in inv_scores and med_inv > 0:
            raw_m = (inv_scores[k] / med_inv) ** 0.70
            # Empirical Bayes shrinkage toward 1.0 so small samples never overfit
            shrink = cnt[k] / (cnt[k] + SHRINKAGE_PRIOR_N)
            shrunk = 1.0 + shrink * (raw_m - 1.0)
            model_mult[k] = round(max(0.70, min(1.30, shrunk)), 3)
        else:
            model_mult[k] = 1.0

    by_icao_out = {}
    for ic, st_ks in ks_icao.items():
        by_icao_out[ic] = {
            "day": round(float(st_ks["day"]["x"]), 2) if st_ks["day"]["n"] >= 4 else 0.0,
            "night": round(float(st_ks["night"]["x"]), 2) if st_ks["night"]["n"] >= 4 else 0.0,
            "n_day": int(st_ks["day"]["n"]),
            "n_night": int(st_ks["night"]["n"]),
        }

    hist["kalman_state"] = {"north": ks_north, "by_icao": ks_icao}

    return {
        "version": "5.1.0",
        "residual_mode": "post_cal45",
        "status": "active" if len(obs_log) >= MIN_ACTIVE_SAMPLES else "warming_up",
        "updated_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_days": WINDOW_DAYS,
        "sample_count": len(obs_log),
        "min_active_samples": MIN_ACTIVE_SAMPLES,
        "stations_active": [s["icao"] for s in STATIONS],
        "model_mult": model_mult,
        "model_mae": model_mae,
        "kalman_bias": {
            "north_day": round(float(ks_north["day"]["x"]), 2),
            "north_night": round(float(ks_north["night"]["x"]), 2),
            "n_day": int(ks_north["day"]["n"]),
            "n_night": int(ks_north["night"]["n"]),
            "by_icao": by_icao_out,
        },
    }


def main() -> int:
    now_utc = dt.datetime.now(dt.timezone.utc)
    hist = load_history()
    seen_keys = {f"{e.get('icao')}|{e.get('hour_iso')}" for e in hist.get("obs_log", []) if isinstance(e, dict)}

    icaos = [s["icao"] for s in STATIONS]
    metars = fetch_metar_lines(icaos)
    added = 0

    for st in STATIONS:
        ln = metars.get(st["icao"])
        if not ln:
            continue
        parsed = parse_metar_temp(ln, now_utc)
        if not parsed:
            continue
        dedup_key = f"{st['icao']}|{parsed['hour_iso']}"
        if dedup_key in seen_keys:
            continue
        fcst = fetch_prev_run_temps(st, parsed["hour_iso"])
        if len(fcst) < 3:
            continue
        med_fcst = median(fcst.values())
        if abs(parsed["temp"] - med_fcst) > 12.0:
            continue
        hist["obs_log"].append({
            "ts": parsed["obs_ts"],
            "hour_iso": parsed["hour_iso"],
            "icao": st["icao"],
            "obs_temp": parsed["temp"],
            "fcst": fcst,
        })
        seen_keys.add(dedup_key)
        added += 1

    live_cal = compute_calibration(hist, now_utc)
    atomic_write_json(HIST_PATH, hist)
    atomic_write_json(LIVE_CAL_PATH, live_cal)
    print(f"Live MOS v5.1.0 updated: +{added} new obs, total={live_cal['sample_count']}/{MIN_ACTIVE_SAMPLES}, status={live_cal['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
