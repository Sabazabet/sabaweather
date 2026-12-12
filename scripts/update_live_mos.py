#!/usr/bin/env python3
"""
SabaWeather v5.2.0 — Multi-Horizon Self-Auditing Live MOS (METAR + WMO SYNOP)
Pure Python standard library (zero external pip dependencies).

Runs on GitHub Actions every 6 hours:
  1. Fetches live METAR observations from 5 Caspian airports (OINR, OINN, OIGG,
     OINZ, OING) and WMO FM-12 SYNOP observations (0.1°C precision) from NOAA
     tgftp (+ gentle Ogimet fallback) for 4 verified Caspian synoptic stations:
       - 40718 Bandar Anzali (-24m), 37989 Astara (-22m),
         40736 Babolsar (-21m), 40737 Gharakhil (15m)
     (Mountain Kalman bucket architecture is kept strictly isolated & ready
     for verified Alborz WMO IDs without risking wrong-station poisoning.)
  2. Fetches previous-run forecasts for all 9 global models via Open-Meteo
     Previous Runs API: 24h (d1) core temperature + passive 72h (d3), 120h (d5)
     and 24h precipitation verification (with batch-to-single & d1-only fallback).
  3. Subtracts each station's exact 45-station diurnal seasonal baseline BEFORE
     updating separate Coast and Mountain Day/Night residual Kalman filters —
     guaranteeing ZERO double-counting and ZERO coast/mountain cross-contamination.
  4. Computes a strictly passive walk-forward Self-Audit scorecard comparing
     raw 9-model consensus vs SabaWeather cal45 vs SabaWeather Live MOS, plus
     observed precipitation verification and passive d1/d3/d5 horizon MAE.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parent.parent
LIVE_CAL_PATH = ROOT / "live-cal.json"
HIST_PATH = ROOT / "scripts" / "mos-history.json"

# Exact 45-station seasonal baseline profiles [DJF, MAM, JJA, SON] matching index.html calProfileOf()
METAR_STATIONS = [
    {
        "id": "OINR", "src": "metar", "bucket": "coast",
        "name": "Ramsar", "name_fa": "رامسر", "lat": 36.9099, "lon": 50.6796, "elev": -21,
        "base_tmax": [1.161, 0.654, 1.612, 1.792],
        "base_tmin": [-0.632, 0.355, 0.326, -0.078],
    },
    {
        "id": "OINN", "src": "metar", "bucket": "coast",
        "name": "Nowshahr", "name_fa": "نوشهر", "lat": 36.6633, "lon": 51.4647, "elev": -19,
        "base_tmax": [0.952, 0.598, 1.482, 1.460],
        "base_tmin": [-0.855, -0.139, -0.366, -0.764],
    },
    {
        "id": "OIGG", "src": "metar", "bucket": "coast",
        "name": "Rasht", "name_fa": "رشت", "lat": 37.3250, "lon": 49.6058, "elev": -12,
        "base_tmax": [1.378, 1.144, 1.444, 1.438],
        "base_tmin": [0.130, 0.230, 0.192, 0.188],
    },
    {
        "id": "OINZ", "src": "metar", "bucket": "coast",
        "name": "Sari", "name_fa": "ساری", "lat": 36.6358, "lon": 53.1936, "elev": 11,
        "base_tmax": [1.221, 0.614, 0.339, 1.153],
        "base_tmin": [-0.135, 0.806, 0.162, 0.107],
    },
    {
        "id": "OING", "src": "metar", "bucket": "coast", "cal45": False,
        "name": "Gorgan", "name_fa": "گرگان", "lat": 36.9094, "lon": 54.4014, "elev": -7,
        "base_tmax": [0.0, 0.0, 0.0, 0.0],
        "base_tmin": [0.0, 0.0, 0.0, 0.0],
    },
]

# Only 100%-verified WMO Region II Caspian synoptic stations (matching CAL_ANCHORS).
# Unverified mountain IDs are excluded to prevent wrong-station Kalman poisoning.
SYNOP_STATIONS = [
    {
        "id": "40718", "src": "synop", "bucket": "coast",
        "name": "Bandar Anzali", "name_fa": "بندرانزلی", "lat": 37.4797, "lon": 49.4575, "elev": -24,
        "base_tmax": [1.400, 1.257, 1.702, 1.559],
        "base_tmin": [0.336, 0.436, 0.557, 0.386],
    },
    {
        "id": "37989", "src": "synop", "bucket": "coast",
        "name": "Astara", "name_fa": "آستارا", "lat": 38.4500, "lon": 48.8833, "elev": -22,
        "base_tmax": [1.770, 1.441, 1.878, 1.741],
        "base_tmin": [-0.112, -0.012, -0.217, -0.062],
    },
    {
        "id": "40736", "src": "synop", "bucket": "coast",
        "name": "Babolsar", "name_fa": "بابلسر", "lat": 36.7200, "lon": 52.6531, "elev": -21,
        "base_tmax": [1.142, 1.035, 0.983, 1.315],
        "base_tmin": [0.864, 1.398, 0.617, 0.586],
    },
    {
        "id": "40737", "src": "synop", "bucket": "coast",
        "name": "Gharakhil", "name_fa": "قراخیل", "lat": 36.4542, "lon": 52.7717, "elev": 15,
        "base_tmax": [1.377, 0.606, 0.564, 1.429],
        "base_tmin": [-0.558, 0.452, -0.101, -0.123],
    },
]

ALL_STATIONS = METAR_STATIONS + SYNOP_STATIONS
STATION_BY_ID = {s["id"]: s for s in ALL_STATIONS}
# Legacy alias for tests/compatibility
STATIONS = METAR_STATIONS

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

# Exact CAL_W weights from index.html for faithful SabaWeather Self-Audit replay
CAL_W_TEMP = {
    "ecmwf_ifs025": 2.00,
    "ecmwf_aifs025": 0.50,
    "icon_seamless": 2.65,
    "ukmo_seamless": 2.05,
    "meteofrance_arpege_world": 0.85,
    "gfs_seamless": 0.80,
    "gem_seamless": 0.45,
    "jma_gsm": 0.20,
    "cma_grapes_global": 0.35,
}
CAL_W_PRECIP = {
    "ecmwf_ifs025": 1.50,
    "ecmwf_aifs025": 0.40,
    "icon_seamless": 1.75,
    "ukmo_seamless": 1.60,
    "meteofrance_arpege_world": 1.75,
    "gfs_seamless": 1.65,
    "gem_seamless": 1.85,
    "jma_gsm": 0.45,
    "cma_grapes_global": 0.10,
}

WINDOW_DAYS = 14
MAX_LOG_ENTRIES = 1200
MIN_ACTIVE_SAMPLES = 15
SHRINKAGE_PRIOR_N = 12.0
TEHRAN_OFFSET_SEC = 3 * 3600 + 1800  # UTC+03:30
NOAA_SYNOP_BASE = "https://tgftp.nws.noaa.gov/SL.us008001/DF.an/DC.sflnd/DS.synop/"
USER_AGENT = "SabaWeather-LiveMOS/5.2.0 (+https://sabazabet.github.io/sabaweather/)"

METAR_WET_RE = re.compile(r"^(?:[-+])?(?:MI|PR|BC|DR|BL|SH|TS|FZ)?(?:DZ|RA|SN|SG|IC|PL|GR|GS|UP)+$")


def season_idx(month: int) -> int:
    if month == 12 or month <= 2:
        return 0  # DJF
    if month <= 5:
        return 1  # MAM
    if month <= 8:
        return 2  # JJA
    return 3      # SON


def station_baseline_bias(station_id: str, obs_ts: int) -> tuple[float, str, str, bool]:
    """Return (diurnal_45station_baseline_bias_C, 'day'|'night', 'coast'|'mountain', in_cal45_zone)."""
    teh_dt = dt.datetime.fromtimestamp(obs_ts + TEHRAN_OFFSET_SEC, tz=dt.timezone.utc)
    hr = teh_dt.hour + teh_dt.minute / 60.0
    period = "day" if 8.0 <= hr < 20.0 else "night"
    st = STATION_BY_ID.get(station_id)
    if not st:
        return 0.0, period, "coast", False
    in_cal45 = bool(st.get("cal45", True))
    si = season_idx(teh_dt.month)
    b_max = st["base_tmax"][si]
    b_min = st["base_tmin"][si]
    f_day = 0.5 * (1.0 - math.cos((hr - 4.0) * math.pi / 12.0))
    return b_min + (b_max - b_min) * f_day, period, st["bucket"], in_cal45


def magnus_rh(temp_c: float | None, dew_c: float | None) -> int | None:
    if temp_c is None or dew_c is None:
        return None
    if not (math.isfinite(temp_c) and math.isfinite(dew_c)):
        return None
    try:
        rh = 100.0 * math.exp((17.625 * dew_c) / (243.04 + dew_c) - (17.625 * temp_c) / (243.04 + temp_c))
        return max(5, min(100, int(round(rh))))
    except Exception:
        return None


def http_get_text(url: str, timeout: int = 18) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def resolve_utc_day_hour(dd: int, hh: int, mm: int, now_utc: dt.datetime) -> dt.datetime | None:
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
    return best_dt


# ==============================================================================
# METAR Fetcher & Parser (5 Caspian Airports)
# ==============================================================================
def fetch_metar_lines(icaos: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    target_set = set(icaos)
    sources = [
        lambda missing: f"https://metar.vatsim.net/{','.join(missing)}",
        lambda missing: f"https://aviationweather.gov/api/data/metar?ids={','.join(missing)}&format=raw",
    ]
    for make_url in sources:
        missing = [c for c in icaos if c not in out]
        if not missing:
            break
        url = make_url(missing)
        try:
            txt = http_get_text(url, timeout=15)
            for raw_ln in txt.splitlines():
                ln = re.sub(r"=+$", "", raw_ln.strip()).strip()
                ln = re.sub(r"^(?:(?:METAR|SPECI)\s+)?(?:(?:COR|AMD|RTD)\s+)?", "", ln, flags=re.IGNORECASE)
                if len(ln) < 12 or re.search(r"\bNIL\b", ln):
                    continue
                if not re.search(r"\b\d{6}Z\b", ln):
                    continue
                code = ln[:4].upper()
                if code in target_set and code not in out:
                    out[code] = ln
        except Exception as exc:
            print(f"[warn] METAR source failed ({url}): {exc}", file=sys.stderr)
    return out


def parse_metar_temp(line: str, now_utc: dt.datetime) -> dict | None:
    line = re.sub(r"=+$", "", line.strip()).strip()
    line = re.sub(r"\s+", " ", line)
    line = re.sub(r"^(?:(?:METAR|SPECI)\s+)?(?:(?:COR|AMD|RTD)\s+)?", "", line, flags=re.IGNORECASE)
    obs_line = re.split(r"\s+(?:RMK|TEMPO|BECMG|NOSIG)\b", line, maxsplit=1)[0]
    tm_m = re.search(r"\b(\d{2})(\d{2})(\d{2})Z\b", obs_line)
    td_m = re.search(r"(?:^|\s)(M?\d{2})/(M?\d{2}|//)(?:\s|$)", obs_line)
    if not tm_m or not td_m:
        return None
    dd, hh, mm = int(tm_m.group(1)), int(tm_m.group(2)), int(tm_m.group(3))
    best_dt = resolve_utc_day_hour(dd, hh, mm, now_utc)
    if best_dt is None:
        return None
    age_min = (now_utc - best_dt).total_seconds() / 60.0
    if age_min < -25 or age_min > 180:
        return None

    def parse_t(tok: str) -> float:
        return -float(tok[1:]) if tok.startswith("M") else float(tok)

    temp = parse_t(td_m.group(1))
    dew = None if td_m.group(2) == "//" else parse_t(td_m.group(2))

    # Extract present weather tokens strictly before temperature/RMK/NOSIG/TEMPO
    body = obs_line[:td_m.start()].split()
    wx_tokens = [tok for tok in body[2:] if METAR_WET_RE.match(tok)]
    obs_wet = bool(wx_tokens)

    rounded = best_dt.replace(minute=0, second=0, microsecond=0)
    if best_dt.minute >= 30:
        rounded += dt.timedelta(hours=1)
    return {
        "obs_ts": int(best_dt.timestamp()),
        "hour_iso": rounded.strftime("%Y-%m-%dT%H:00"),
        "temp": temp,
        "dew": dew,
        "rh": magnus_rh(temp, dew),
        "obs_wet": obs_wet,
    }


# ==============================================================================
# WMO FM-12 SYNOP Fetcher & Parser (NOAA tgftp Primary + Gentle Ogimet Fallback)
# Completely isolated from METAR — any error here never affects METAR pipeline.
# ==============================================================================
def _decode_synop_temp_group(tok: str) -> float | None:
    """Decode WMO 1sTTT or 2sTdTdTd token (s=0 positive, s=1 negative, tenths °C)."""
    if len(tok) != 5 or tok[1] not in ("0", "1") or not tok[2:].isdigit():
        return None
    val = int(tok[2:]) / 10.0
    return -val if tok[1] == "1" else val


def parse_synop_section1(wmo: str, tokens: list[str], obs_dt: dt.datetime, now_utc: dt.datetime) -> dict | None:
    """Parse WMO FM-12 Section 1 groups strictly before section 3/4/5 markers (333/444/555)."""
    age_min = (now_utc - obs_dt).total_seconds() / 60.0
    if age_min < -25 or age_min > 360:
        return None
    # Expected tokens starting right after station ID (IIiii):
    # [0]=iRiXhVV, [1]=Nddff, optional 00fff, then groups 1xxxx, 2xxxx, ..., stopping at 333/444/555
    if len(tokens) < 3:
        return None
    temp = None
    dew = None
    rh = None
    obs_wet = False
    has_wx_group = False
    idx = 2
    if idx < len(tokens) and tokens[idx].startswith("00") and len(tokens[idx]) == 5 and tokens[idx].isdigit():
        idx += 1

    ix = tokens[0][1] if len(tokens[0]) >= 2 else "/"
    # Track last seen group prefix (Section 1 groups appear in ascending numerical order 1..8)
    last_prefix = 0
    for tok in tokens[idx:]:
        clean = tok.rstrip("=")
        if clean in ("333", "444", "555", "NIL") or clean.startswith("222") or not clean:
            break
        if len(clean) != 5 or not clean[0].isdigit():
            continue
        p = int(clean[0])
        if p < last_prefix:
            # Guard against malformed/merged bulletins wrapping back
            break
        last_prefix = p
        if p == 1 and temp is None:
            temp = _decode_synop_temp_group(clean)
        elif p == 2 and dew is None and rh is None:
            if clean[1] == "9" and clean[2:].isdigit():
                rh = max(5, min(100, int(clean[2:])))
            else:
                dew = _decode_synop_temp_group(clean)
        elif p == 7 and clean[1:3].isdigit():
            has_wx_group = True
            ww = int(clean[1:3])
            # Manned (Table 4677): ww >= 50 is precip; Automatic (iX=4/7, Table 4680): ww >= 40 is precip
            wet_thr = 40 if ix in ("4", "7") else 50
            if ww >= wet_thr:
                obs_wet = True
        if tok.endswith("="):
            break

    if temp is None or not (-45.0 <= temp <= 55.0):
        return None
    if rh is None and dew is not None:
        rh = magnus_rh(temp, dew)
    wet_known = has_wx_group or ix in ("2", "5")
    return {
        "wmo": wmo,
        "obs_ts": int(obs_dt.timestamp()),
        "hour_iso": obs_dt.strftime("%Y-%m-%dT%H:00"),
        "temp": round(temp, 1),
        "dew": round(dew, 1) if dew is not None else None,
        "rh": rh,
        "obs_wet": obs_wet if wet_known else None,
    }


SYNOP_IRIX_RE = re.compile(r"^[0-4/][1-7/][0-9/][0-9/]{2}$")
SYNOP_BULLETIN_END_RE = re.compile(r"(?:\x03|\b(?:NNNN|BBXX|OOXX|TTAA|TTBB|PPBB|METAR|SPECI|TAF)\b)")


def extract_synop_from_text(text: str, target_wmos: set[str], now_utc: dt.datetime) -> dict[str, dict]:
    """Scan a NOAA collective SYNOP text file for AAXX bulletins containing target WMO IDs."""
    found: dict[str, dict] = {}
    parts = re.split(r"\bAAXX\s+", text)
    for part in parts[1:]:
        hdr_m = re.match(r"(\d{2})(\d{2})[\d/]\b", part)
        if not hdr_m:
            continue
        dd, hh = int(hdr_m.group(1)), int(hdr_m.group(2))
        if not (1 <= dd <= 31 and 0 <= hh <= 23):
            continue
        obs_dt = resolve_utc_day_hour(dd, hh, 0, now_utc)
        if obs_dt is None:
            continue
        # Strictly truncate AAXX body before ETX/NNNN or any non-AAXX bulletin (BBXX/OOXX/METAR/etc.)
        body = re.sub(r"^\s*(?:COR|AMD|RTD|CC[A-Z])\b", "", part[hdr_m.end():])
        end_m = SYNOP_BULLETIN_END_RE.search(body)
        if end_m:
            body = body[:end_m.start()]
        # Each station report in an AAXX bulletin ends with '=' and begins with IIiii at pos 0
        for report in body.split("="):
            toks = report.strip().split()
            if len(toks) < 4:
                continue
            wmo = toks[0]
            if wmo not in target_wmos:
                continue
            # Validate iRiXhVV group shape at toks[1] to reject malformed/truncated fragments
            if not SYNOP_IRIX_RE.match(toks[1]):
                continue
            parsed = parse_synop_section1(wmo, toks[1:], obs_dt, now_utc)
            if not parsed:
                continue
            prev = found.get(wmo)
            if prev is None or parsed["obs_ts"] > prev["obs_ts"]:
                found[wmo] = parsed
    return found


def fetch_synop_noaa(target_wmos: set[str], now_utc: dt.datetime, max_files: int = 45, time_budget_s: float = 35.0) -> dict[str, dict]:
    found: dict[str, dict] = {}
    t0 = time.monotonic()
    try:
        listing = http_get_text(NOAA_SYNOP_BASE + "ls-lt", timeout=15)
    except Exception as exc:
        print(f"[warn] NOAA SYNOP listing failed: {exc}", file=sys.stderr)
        return found

    # Prioritize files modified during 3-hourly synoptic arrival windows (00/03/06/09/12/15/18/21Z +00..55m)
    # so Iranian SYNOP bulletins are still found even when Actions runs hours after the synoptic slot.
    synoptic_files: list[str] = []
    other_files: list[str] = []
    seen_f: set[str] = set()
    for ln in listing.splitlines():
        m_ts = re.search(r"\b(\d{2}):(\d{2})\s+(sn\.\d{4}\.txt)\b", ln)
        if m_ts:
            hh, mm, fname = int(m_ts.group(1)), int(m_ts.group(2)), m_ts.group(3)
            if fname in seen_f:
                continue
            seen_f.add(fname)
            is_syn_win = (hh % 3 == 0 and mm <= 55) or (hh % 3 == 2 and mm >= 55)
            (synoptic_files if is_syn_win else other_files).append(fname)
        else:
            m_fn = re.search(r"\b(sn\.\d{4}\.txt)\b", ln)
            if m_fn and m_fn.group(1) not in seen_f:
                seen_f.add(m_fn.group(1))
                other_files.append(m_fn.group(1))

    ordered_files = (synoptic_files + other_files)[:max_files]
    for fname in ordered_files:
        if (time.monotonic() - t0) >= time_budget_s:
            break
        try:
            txt = http_get_text(NOAA_SYNOP_BASE + fname, timeout=12)
            batch = extract_synop_from_text(txt, target_wmos, now_utc)
            for wmo, rec in batch.items():
                prev = found.get(wmo)
                if prev is None or rec["obs_ts"] > prev["obs_ts"]:
                    found[wmo] = rec
            if len(found) >= len(target_wmos):
                break
        except Exception as exc:
            print(f"[warn] NOAA SYNOP file {fname} failed: {exc}", file=sys.stderr)
    return found


def fetch_synop_ogimet_fallback(missing_wmos: list[str], now_utc: dt.datetime) -> dict[str, dict]:
    """Gentle fallback to Ogimet only for stations missing from NOAA collective files."""
    found: dict[str, dict] = {}
    begin = (now_utc - dt.timedelta(hours=6)).strftime("%Y%m%d%H00")
    for wmo in missing_wmos:
        try:
            url = f"https://www.ogimet.com/cgi-bin/getsynop?block={wmo}&begin={begin}"
            txt = http_get_text(url, timeout=10)
            for ln in txt.splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#") or "AAXX" not in ln:
                    continue
                # Ogimet CSV line: IIiii,YYYY,MM,DD,HH,mm,AAXX YYGGiw IIiii ...=
                aaxx_idx = ln.find("AAXX")
                if aaxx_idx >= 0:
                    batch = extract_synop_from_text(ln[aaxx_idx:], {wmo}, now_utc)
                    if wmo in batch:
                        prev = found.get(wmo)
                        if prev is None or batch[wmo]["obs_ts"] > prev["obs_ts"]:
                            found[wmo] = batch[wmo]
            time.sleep(0.4)
        except Exception as exc:
            print(f"[warn] Ogimet fallback skipped for {wmo}: {exc}", file=sys.stderr)
    return found


def fetch_all_synop(now_utc: dt.datetime) -> dict[str, dict]:
    target = {s["id"] for s in SYNOP_STATIONS}
    found = fetch_synop_noaa(target, now_utc)
    missing = [w for w in sorted(target) if w not in found]
    if missing:
        found.update(fetch_synop_ogimet_fallback(missing, now_utc))
    return found


# ==============================================================================
# Open-Meteo Previous Runs Fetcher (d1 core + passive d3, d5 & d1 precip)
# Rule 13 compliant: batch-to-single fallback + forecast_days=2 UTC rollover
# ==============================================================================
def _fetch_prev_group_vars(st: dict, hour_iso: str, grp: list[str], hourly_vars: list[str]) -> dict[str, dict[str, float]]:
    url = (
        "https://previous-runs-api.open-meteo.com/v1/forecast"
        f"?latitude={st['lat']:.4f}&longitude={st['lon']:.4f}"
        f"&elevation={int(st['elev'])}"
        f"&hourly={','.join(hourly_vars)}"
        f"&models={','.join(grp)}"
        "&past_days=1&forecast_days=2&timezone=UTC"
    )
    data = json.loads(http_get_text(url, timeout=20))
    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    if hour_iso not in times:
        return {v: {} for v in hourly_vars}
    idx = times.index(hour_iso)
    out = {v: {} for v in hourly_vars}
    for vname in hourly_vars:
        for mid in grp:
            col = hourly.get(f"{vname}_{mid}")
            if not col and len(grp) == 1:
                col = hourly.get(vname)
            if col and idx < len(col) and col[idx] is not None:
                val = float(col[idx])
                if math.isfinite(val):
                    out[vname][mid] = round(val, 2)
    return out


def fetch_prev_run_bundle(st: dict, hour_iso: str) -> dict[str, dict[str, float]]:
    """Fetch d1 temp (core) + passive d3/d5 temp + d1 precip with layered fallback."""
    full_vars = [
        "temperature_2m_previous_day1",
        "temperature_2m_previous_day3",
        "temperature_2m_previous_day5",
        "precipitation_previous_day1",
    ]
    core_vars = ["temperature_2m_previous_day1"]
    bundle = {v: {} for v in full_vars}
    groups = [MODELS[:5], MODELS[5:]]

    for grp in groups:
        try:
            res = _fetch_prev_group_vars(st, hour_iso, grp, full_vars)
            for v in full_vars:
                bundle[v].update(res[v])
        except Exception as exc:
            print(f"[warn] Batch previous-runs failed for {st['id']} ({grp}): {exc}; falling back per-model", file=sys.stderr)
            for mid in grp:
                try:
                    res = _fetch_prev_group_vars(st, hour_iso, [mid], full_vars)
                    for v in full_vars:
                        bundle[v].update(res[v])
                except Exception:
                    try:
                        mid_vars = ["temperature_2m_previous_day1", "temperature_2m_previous_day3", "precipitation_previous_day1"]
                        res_m = _fetch_prev_group_vars(st, hour_iso, [mid], mid_vars)
                        for v in mid_vars:
                            bundle[v].update(res_m[v])
                    except Exception:
                        try:
                            res1 = _fetch_prev_group_vars(st, hour_iso, [mid], core_vars)
                            bundle["temperature_2m_previous_day1"].update(res1["temperature_2m_previous_day1"])
                        except Exception as exc1:
                            print(f"[warn] Single-model previous-runs failed for {st['id']} ({mid}): {exc1}", file=sys.stderr)

    for v in full_vars:
        if "ecmwf_ifs025" in bundle[v] and "ecmwf_ifs" not in bundle[v]:
            bundle[v]["ecmwf_ifs"] = bundle[v]["ecmwf_ifs025"]

    return {
        "d1": bundle["temperature_2m_previous_day1"],
        "d3": bundle["temperature_2m_previous_day3"],
        "d5": bundle["temperature_2m_previous_day5"],
        "p1": bundle["precipitation_previous_day1"],
    }


def fetch_prev_run_temps(st: dict, hour_iso: str) -> dict[str, float]:
    """Compatibility helper returning only d1 temperatures."""
    return fetch_prev_run_bundle(st, hour_iso)["d1"]


# ==============================================================================
# Kalman Filter & Exact SabaWeather Consensus Replay (Walk-Forward Self-Audit)
# ==============================================================================
def kalman_update(state: dict, measurement: float, ts: int, q_per_6h: float = 0.04, r: float = 2.0) -> dict:
    x = float(state.get("x", 0.0))
    p = float(state.get("p", 1.0))
    prev_ts = int(state.get("ts", 0))
    n = int(state.get("n", 0))
    if prev_ts > 0 and ts >= prev_ts:
        dt_h = (ts - prev_ts) / 3600.0
        if dt_h > 18.0:
            x *= math.exp(-(dt_h - 18.0) / 60.0)
    else:
        dt_h = 6.0
    # Scale process noise by elapsed time so multiple stations at the same synoptic hour
    # act as a spatial snapshot rather than inflating gain by N_stations×.
    q_eff = min(0.50, q_per_6h * (dt_h / 6.0) + 0.002)
    p_pred = p + q_eff
    k_gain = p_pred / (p_pred + r)
    x_new = x + k_gain * (measurement - x)
    p_new = (1.0 - k_gain) * p_pred
    x_new = max(-1.8, min(1.8, x_new))
    return {"x": round(x_new, 3), "p": round(p_new, 4), "ts": ts, "n": n + 1}


def saba_weighted_temp_consensus(fcst: dict) -> float | None:
    """Faithful replay of index.html cleanTempSet(thr=7.0) + weighted mean using CAL_W.temp."""
    pairs = []
    for mid, w in CAL_W_TEMP.items():
        fv = _safe_float(fcst.get(mid))
        if fv is not None:
            pairs.append((fv, w))
    if len(pairs) < 3:
        return None
    med_v = median([v for v, _ in pairs])
    core = [(v, w) for v, w in pairs if abs(v - med_v) <= 7.0]
    use = core if len(core) >= 2 else pairs
    w_tot = sum(w for _, w in use)
    if w_tot <= 0:
        return None
    return sum(v * w for v, w in use) / w_tot


def saba_weighted_wet_share(fcst_p1: dict, threshold: float = 0.1) -> float | None:
    """Weighted fraction of models predicting >= threshold mm/h."""
    w_tot = 0.0
    w_wet = 0.0
    n = 0
    for mid, w in CAL_W_PRECIP.items():
        fv = _safe_float(fcst_p1.get(mid))
        if fv is not None:
            n += 1
            w_tot += w
            if fv >= threshold:
                w_wet += w
    if n < 3 or w_tot <= 0:
        return None
    return w_wet / w_tot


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
    return {"version": "5.2.0", "obs_log": [], "synop_latest": {}}


def _safe_int(val, default: int = 0) -> int:
    try:
        return int(val) if val is not None else default
    except (TypeError, ValueError):
        return default


def _safe_float(val) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def compute_calibration(hist: dict, now_utc: dt.datetime) -> dict:
    now_ts = int(now_utc.timestamp())
    cutoff_ts = now_ts - WINDOW_DAYS * 86400
    obs_log = [e for e in hist.get("obs_log", []) if isinstance(e, dict) and _safe_int(e.get("ts")) >= cutoff_ts]
    obs_log.sort(key=lambda e: _safe_int(e.get("ts")))
    if len(obs_log) > MAX_LOG_ENTRIES:
        obs_log = obs_log[-MAX_LOG_ENTRIES:]
    hist["version"] = "5.2.0"
    hist["obs_log"] = obs_log

    # Separate Day/Night residual Kalman filters for Coast vs Alborz Mountain (ZERO cross-contamination!)
    def _empty_dn() -> dict:
        return {"day": {"x": 0.0, "p": 1.0, "ts": 0, "n": 0}, "night": {"x": 0.0, "p": 1.0, "ts": 0, "n": 0}}

    ks_coast = _empty_dn()
    ks_mountain = _empty_dn()
    ks_station: dict[str, dict[str, dict]] = {}

    all_keys = ["ecmwf_ifs"] + MODELS
    err_sum = {h: {k: 0.0 for k in all_keys} for h in ("d1", "d3", "d5")}
    wt_sum = {h: {k: 0.0 for k in all_keys} for h in ("d1", "d3", "d5")}
    cnt = {h: {k: 0 for k in all_keys} for h in ("d1", "d3", "d5")}
    half_life = 7.0 * 86400.0

    # Passive Walk-Forward Self-Audit accumulators (strictly causal — zero leakage!)
    sa_n = 0
    sa_raw_ae = 0.0
    sa_cal45_ae = 0.0
    sa_live_ae = 0.0
    sa_bias_sum = 0.0
    sa_coast_n, sa_coast_ae = 0, 0.0
    sa_mtn_n, sa_mtn_ae = 0, 0.0
    p_hits = p_fa = p_miss = p_cn = 0
    p_brier_sum = 0.0

    decay_24h = 0.65 * math.exp(-24.0 / 24.0)

    # Group chronologically by synoptic hour_iso so same-hour stations share the exact same
    # strictly-causal prior Kalman state during Walk-Forward Self-Audit (zero spatial leakage).
    batches: list[list[dict]] = []
    batch_keys: list[str] = []
    for rec in obs_log:
        hk = str(rec.get("hour_iso") or rec.get("ts") or "")
        if not batch_keys or hk != batch_keys[-1]:
            batch_keys.append(hk)
            batches.append([rec])
        else:
            batches[-1].append(rec)

    for batch in batches:
        pending_kalman: list[tuple[str, str, str, bool, float, int]] = []
        for rec in batch:
            obs_t = _safe_float(rec.get("obs_temp"))
            fcst_d1 = rec.get("fcst") or {}
            ts = _safe_int(rec.get("ts"), now_ts)
            st_id = str(rec.get("station_id") or rec.get("icao") or "")
            if obs_t is None or not isinstance(fcst_d1, dict) or not fcst_d1:
                continue
            base_bias, period, bucket, in_cal45 = station_baseline_bias(st_id, ts)
            cons_raw = saba_weighted_temp_consensus(fcst_d1)

            # 1) Walk-Forward Self-Audit BEFORE updating Kalman for this synoptic hour batch
            if cons_raw is not None and in_cal45:
                cons_cal45 = cons_raw + base_bias
                prior_bucket_ks = ks_mountain[period] if bucket == "mountain" else ks_coast[period]
                prior_k = float(prior_bucket_ks["x"]) if prior_bucket_ks["n"] >= 8 else 0.0
                cons_live = cons_cal45 + max(-1.5, min(1.5, prior_k * decay_24h))

                raw_ae = abs(obs_t - cons_raw)
                cal45_ae = abs(obs_t - cons_cal45)
                live_ae = abs(obs_t - cons_live)
                if cal45_ae <= 10.0:
                    sa_n += 1
                    sa_raw_ae += raw_ae
                    sa_cal45_ae += cal45_ae
                    sa_live_ae += live_ae
                    sa_bias_sum += (obs_t - cons_cal45)
                    if bucket == "mountain":
                        sa_mtn_n += 1
                        sa_mtn_ae += live_ae
                    else:
                        sa_coast_n += 1
                        sa_coast_ae += live_ae

            # 2) Passive Precipitation Self-Audit (when obs_wet & fcst_p1 present)
            obs_wet = rec.get("obs_wet")
            fcst_p1 = rec.get("fcst_p1") or {}
            if isinstance(obs_wet, bool) and isinstance(fcst_p1, dict) and fcst_p1:
                w_share = saba_weighted_wet_share(fcst_p1, threshold=0.1)
                if w_share is not None:
                    pred_wet = w_share >= 0.40
                    p_brier_sum += (w_share - (1.0 if obs_wet else 0.0)) ** 2
                    if pred_wet and obs_wet:
                        p_hits += 1
                    elif pred_wet and not obs_wet:
                        p_fa += 1
                    elif (not pred_wet) and obs_wet:
                        p_miss += 1
                    else:
                        p_cn += 1

            # 3) Queue isolated Coast vs Mountain Day/Night residual Kalman update for post-batch commit
            vals = [fv for k, v in fcst_d1.items() if k != "ecmwf_ifs" for fv in (_safe_float(v),) if fv is not None]
            ref_raw = cons_raw if cons_raw is not None else (median(vals) if len(vals) >= 3 else None)
            if ref_raw is not None:
                residual_err = obs_t - (ref_raw + base_bias)
                if abs(residual_err) <= 8.0:
                    pending_kalman.append((st_id, period, bucket, in_cal45, residual_err, ts))

            # 4) Time-weighted MAE per model across d1 (core), d3 & d5 (passive multi-horizon)
            w = math.exp(-math.log(2.0) * max(0, now_ts - ts) / half_life)
            horizon_maps = [
                ("d1", fcst_d1),
                ("d3", rec.get("fcst_d3") or {}),
                ("d5", rec.get("fcst_d5") or {}),
            ]
            for h_key, fmap in horizon_maps:
                if not isinstance(fmap, dict) or not fmap:
                    continue
                for k in all_keys:
                    fv = _safe_float(fmap.get(k))
                    if fv is None:
                        continue
                    err_sum[h_key][k] += w * abs(obs_t - (fv + base_bias))
                    wt_sum[h_key][k] += w
                    cnt[h_key][k] += 1

        # Commit Kalman updates for this synoptic hour AFTER all same-hour stations were audited
        for st_id, period, bucket, in_cal45, residual_err, ts in pending_kalman:
            if in_cal45:
                if bucket == "mountain":
                    ks_mountain[period] = kalman_update(ks_mountain[period], residual_err, ts)
                else:
                    ks_coast[period] = kalman_update(ks_coast[period], residual_err, ts)
            st_ks = ks_station.setdefault(st_id, _empty_dn())
            st_ks[period] = kalman_update(st_ks[period], residual_err, ts)

    # Compute d1 model multipliers with Empirical Bayes shrinkage over the 9 distinct MODELS
    # (exclude synthetic ecmwf_ifs alias from median so ECMWF is never double-counted)
    model_mae: dict[str, float] = {}
    inv_scores: dict[str, float] = {}
    for k in all_keys:
        if cnt["d1"][k] >= 3 and wt_sum["d1"][k] > 0:
            mae = err_sum["d1"][k] / wt_sum["d1"][k]
            model_mae[k] = round(mae, 2)
            if k in MODELS:
                inv_scores[k] = 1.0 / max(0.7, mae)

    med_inv = median(inv_scores.values()) if inv_scores else 1.0
    model_mult: dict[str, float] = {}
    for k in MODELS:
        if k in inv_scores and med_inv > 0:
            raw_m = (inv_scores[k] / med_inv) ** 0.70
            shrink = cnt["d1"][k] / (cnt["d1"][k] + SHRINKAGE_PRIOR_N)
            shrunk = 1.0 + shrink * (raw_m - 1.0)
            model_mult[k] = round(max(0.70, min(1.30, shrunk)), 3)
        else:
            model_mult[k] = 1.0
    model_mult = {"ecmwf_ifs": model_mult.get("ecmwf_ifs025", 1.0), **model_mult}

    # Passive Multi-Horizon MAE summary (d1, d3, d5)
    horizon_mae = {}
    for h_key in ("d1", "d3", "d5"):
        hm = {}
        for k in all_keys:
            if cnt[h_key][k] >= 3 and wt_sum[h_key][k] > 0:
                hm[k] = round(err_sum[h_key][k] / wt_sum[h_key][k], 2)
        horizon_mae[h_key] = hm
    horizon_counts = {
        h_key: max(cnt[h_key].values()) if cnt[h_key] else 0
        for h_key in ("d1", "d3", "d5")
    }

    by_icao_out = {}
    for st_id, st_ks in ks_station.items():
        st_meta = STATION_BY_ID.get(st_id, {})
        if st_meta.get("src", "metar") == "metar" and st_meta.get("cal45", True):
            by_icao_out[st_id] = {
                "day": round(float(st_ks["day"]["x"]), 2) if st_ks["day"]["n"] >= 4 else 0.0,
                "night": round(float(st_ks["night"]["x"]), 2) if st_ks["night"]["n"] >= 4 else 0.0,
                "n_day": int(st_ks["day"]["n"]),
                "n_night": int(st_ks["night"]["n"]),
            }

    p_total = p_hits + p_fa + p_miss + p_cn
    precip_audit = {
        "n": p_total,
        "hits": p_hits,
        "false_alarms": p_fa,
        "misses": p_miss,
        "correct_neg": p_cn,
        "accuracy_pct": round(100.0 * (p_hits + p_cn) / p_total, 1) if p_total >= 5 else None,
        "brier": round(p_brier_sum / p_total, 3) if p_total >= 5 else None,
    }

    self_audit = {
        "n": sa_n,
        "raw_consensus_mae": round(sa_raw_ae / sa_n, 2) if sa_n >= 3 else None,
        "saba_cal45_mae": round(sa_cal45_ae / sa_n, 2) if sa_n >= 3 else None,
        "saba_live_mae": round(sa_live_ae / sa_n, 2) if sa_n >= 3 else None,
        "saba_signed_bias": round(sa_bias_sum / sa_n, 2) if sa_n >= 3 else None,
        "coast_mae": round(sa_coast_ae / sa_coast_n, 2) if sa_coast_n >= 3 else None,
        "coast_n": sa_coast_n,
        "mountain_mae": round(sa_mtn_ae / sa_mtn_n, 2) if sa_mtn_n >= 3 else None,
        "mountain_n": sa_mtn_n,
        "precip": precip_audit,
    }

    # Prune stale synop_latest (> 18 hours old)
    raw_synop_latest = hist.get("synop_latest") if isinstance(hist.get("synop_latest"), dict) else {}
    synop_latest = {
        wmo: rec for wmo, rec in raw_synop_latest.items()
        if isinstance(rec, dict) and 0 <= (now_ts - _safe_int(rec.get("obs_ts"))) <= 18 * 3600
    }
    hist["synop_latest"] = synop_latest
    hist["kalman_state"] = {"north": ks_coast, "mountain": ks_mountain, "by_station": ks_station}

    return {
        "version": "5.2.0",
        "residual_mode": "post_cal45",
        "status": "active" if len(obs_log) >= MIN_ACTIVE_SAMPLES else "warming_up",
        "updated_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_days": WINDOW_DAYS,
        "sample_count": len(obs_log),
        "min_active_samples": MIN_ACTIVE_SAMPLES,
        "stations_active": [s["id"] for s in METAR_STATIONS],
        "synop_stations": [s["id"] for s in SYNOP_STATIONS],
        "model_mult": model_mult,
        "model_mae": model_mae,
        "horizon_mae": horizon_mae,
        "horizon_counts": horizon_counts,
        "kalman_bias": {
            "north_day": round(float(ks_coast["day"]["x"]), 2),
            "north_night": round(float(ks_coast["night"]["x"]), 2),
            "n_day": int(ks_coast["day"]["n"]),
            "n_night": int(ks_coast["night"]["n"]),
            "mountain_day": round(float(ks_mountain["day"]["x"]), 2),
            "mountain_night": round(float(ks_mountain["night"]["x"]), 2),
            "n_mtn_day": int(ks_mountain["day"]["n"]),
            "n_mtn_night": int(ks_mountain["night"]["n"]),
            "by_icao": by_icao_out,
        },
        "self_audit": self_audit,
        "synop_latest": synop_latest,
    }


def _ingest_observation(
    st: dict,
    parsed: dict,
    hist: dict,
    seen_keys: set[str],
) -> bool:
    dedup_key = f"{st['id']}|{parsed['hour_iso']}"
    if dedup_key in seen_keys:
        return False
    bundle = fetch_prev_run_bundle(st, parsed["hour_iso"])
    fcst_d1 = bundle["d1"]
    if len(fcst_d1) < 3:
        return False
    med_fcst = median([v for k, v in fcst_d1.items() if k != "ecmwf_ifs"] or list(fcst_d1.values()))
    if abs(parsed["temp"] - med_fcst) > 12.0:
        return False
    entry = {
        "ts": parsed["obs_ts"],
        "hour_iso": parsed["hour_iso"],
        "station_id": st["id"],
        "icao": st["id"],  # preserved for backwards compatibility
        "src": st["src"],
        "bucket": st["bucket"],
        "obs_temp": parsed["temp"],
        "obs_wet": parsed.get("obs_wet"),
        "fcst": fcst_d1,
    }
    if len(bundle["d3"]) >= 3:
        entry["fcst_d3"] = bundle["d3"]
    if len(bundle["d5"]) >= 3:
        entry["fcst_d5"] = bundle["d5"]
    if len(bundle["p1"]) >= 3:
        entry["fcst_p1"] = bundle["p1"]
    hist["obs_log"].append(entry)
    seen_keys.add(dedup_key)
    return True


def main() -> int:
    now_utc = dt.datetime.now(dt.timezone.utc)
    hist = load_history()
    if not isinstance(hist.get("synop_latest"), dict):
        hist["synop_latest"] = {}
    seen_keys = {
        f"{e.get('station_id') or e.get('icao')}|{e.get('hour_iso')}"
        for e in hist.get("obs_log", [])
        if isinstance(e, dict)
    }

    # 1) METAR pipeline (5 Caspian airports)
    icaos = [s["id"] for s in METAR_STATIONS]
    metars = fetch_metar_lines(icaos)
    added_metar = 0
    for st in METAR_STATIONS:
        ln = metars.get(st["id"])
        if not ln:
            continue
        parsed = parse_metar_temp(ln, now_utc)
        if not parsed:
            continue
        if _ingest_observation(st, parsed, hist, seen_keys):
            added_metar += 1

    # 2) Isolated WMO SYNOP pipeline (Alborz Mountains + Coast from NOAA tgftp)
    added_synop = 0
    try:
        synops = fetch_all_synop(now_utc)
        for st in SYNOP_STATIONS:
            parsed = synops.get(st["id"])
            if not parsed:
                continue
            prev_syn = hist["synop_latest"].get(st["id"])
            prev_ts = int(prev_syn.get("obs_ts", 0)) if isinstance(prev_syn, dict) else 0
            if parsed["obs_ts"] >= prev_ts:
                hist["synop_latest"][st["id"]] = {
                    "name_fa": st["name_fa"],
                    "elev": st["elev"],
                    "bucket": st["bucket"],
                    "obs_ts": parsed["obs_ts"],
                    "obs_utc": dt.datetime.fromtimestamp(parsed["obs_ts"], tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
                    "temp": parsed["temp"],
                    "dew": parsed["dew"],
                    "rh": parsed["rh"],
                    "wet": parsed["obs_wet"],
                }
            if _ingest_observation(st, parsed, hist, seen_keys):
                added_synop += 1
    except Exception as exc:
        print(f"[warn] SYNOP pipeline isolated error (METAR unaffected): {exc}", file=sys.stderr)

    live_cal = compute_calibration(hist, now_utc)
    atomic_write_json(HIST_PATH, hist)
    atomic_write_json(LIVE_CAL_PATH, live_cal)
    sa = live_cal["self_audit"]
    print(
        f"Live MOS v5.2.0 updated: +{added_metar} METAR, +{added_synop} SYNOP, "
        f"total={live_cal['sample_count']}/{MIN_ACTIVE_SAMPLES}, status={live_cal['status']}, "
        f"self_audit_mae={sa['saba_live_mae']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
