from __future__ import annotations

from datetime import datetime, timedelta, timezone

import csv
import io
import math
import os
import re
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from weather_cache import get_batches
from abuse_guard import reserve_api

_MPL_LOCK = threading.Lock()
logger = logging.getLogger("wx_bot.core")
APPROACH_FIX_RE = re.compile(r"^[A-Z]{2}\d{3}$")
import numpy as np
import requests

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


CLIMB_IAS_BELOW_100 = 250.0


CLIMB_IAS_ABOVE_100 = 270.0


CLIMB_MACH = 0.76


CRUISE_MACH = 0.76


CLIMB_ACCEL_FL100_NM = 3.0


CLIMB_VS_TABLE = [
    (0.0,     10000.0, 2500.0),
    (10000.0, 20000.0, 2200.0),
    (20000.0, 28000.0, 1700.0),
    (28000.0, 50000.0, 1200.0),
]


DESCENT_ANGLE_DEG = 3.0


DESCENT_IAS_BELOW_100 = 250.0


DESCENT_IAS_ABOVE_100 = 280.0


DESCENT_MACH = 0.76


DECEL_FL100_NM = 3.0


DECEL_APPR_NM = 10.0


DECEL_APPR_AGL_FT = 3000.0


FINAL_APPR_IAS_KT = 160.0


LEVELS_HPA = [1000, 925, 850, 700, 600, 500, 400, 300, 250, 200]


AIRWAY_RE = re.compile(r"^[A-Z]{1,2}\d{1,4}$")


BASE_DIR = os.path.dirname(os.path.abspath(__file__))


_BASE_DB_CACHE: dict[str, dict[str, list[tuple[float, float]]]] = {}


_ELEV_DB_CACHE: dict[str, dict[str, float]] = {}


_HTTP_LOCAL = threading.local()

def _open_meteo_get(params: dict, *, timeout: int = 20, attempts: int = 3) -> requests.Response:
    """GET с повторными попытками при временной недоступности Open-Meteo."""
    last_error = None
    retryable_statuses = {408, 429, 500, 502, 503, 504}

    for attempt in range(attempts):
        reserve_api(os.path.join(os.getenv("DATA_DIR") or BASE_DIR, "abuse_limits.sqlite3"), params)
        try:
            if not hasattr(_HTTP_LOCAL, "session"):
                _HTTP_LOCAL.session = requests.Session()
            response = _HTTP_LOCAL.session.get(
                OPEN_METEO_URL,
                params=params,
                timeout=(10, timeout),
                headers={"User-Agent": "wx-bot/1.0"},
            )
            if response.status_code not in retryable_statuses:
                response.raise_for_status()
                return response

            last_error = requests.HTTPError(
                f"Open-Meteo HTTP {response.status_code}: {response.text[:300]}",
                response=response,
            )
            if attempt < attempts - 1:
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = min(30.0, max(1.0, float(retry_after))) if retry_after else 2.0 ** (attempt + 1)
                except ValueError:
                    delay = 2.0 ** (attempt + 1)
                import time
                time.sleep(delay)

        except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as exc:
            last_error = exc
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status is not None and status not in retryable_statuses:
                raise
            if attempt < attempts - 1:
                import time
                time.sleep(min(30.0, 2.0 ** (attempt + 1)))

    raise RuntimeError(
        f"Open-Meteo недоступен после {attempts} попыток: {last_error}"
    ) from last_error


def parse_utc(text: str) -> datetime:
    clean = text.strip().upper().replace("Z", "+00:00")
    dt = datetime.fromisoformat(clean)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def pretty_model_name(model: str) -> str:
    m = model.lower()
    if "gfs" in m:
        return "GFS"
    if "ecmwf" in m:
        return "ECMWF"
    if "icon" in m:
        return "ICON"
    return model


def format_duration_ru(dep_dt: datetime, arr_dt: datetime) -> str:
    total_min = max(1, int(round((arr_dt - dep_dt).total_seconds() / 60.0)))
    h, rm = divmod(total_min, 60)
    if h == 0:
        return f"{rm} мин"
    if rm == 0:
        return f"{h} ч"
    return f"{h} ч {rm:02d} мин"


def format_time_banner(
    dep_dt: datetime,
    arr_dt: datetime,
    model: str,
    extra: str = "",
    multiline_extra: bool = False,
) -> str:
    dur = format_duration_ru(dep_dt, arr_dt)
    mdl = pretty_model_name(model)
    if dep_dt.date() == arr_dt.date():
        time_part = f"{dep_dt:%d.%m.%Y}   |   Вылет: {dep_dt:%H:%M} UTC  →  Прилёт: {arr_dt:%H:%M} UTC  (в пути {dur})"
    else:
        time_part = (
            f"Вылет: {dep_dt:%d.%m.%Y %H:%M} UTC  →  "
            f"Прилёт: {arr_dt:%d.%m.%Y %H:%M} UTC  (в пути {dur})"
        )
    main_line = f"{time_part}   |   Прогноз: {mdl}"
    if extra:
        return f"{main_line}\n{extra}" if multiline_extra else f"{main_line}   |   {extra}"
    return main_line


def pressure_to_fl(hpa: float) -> float:
    alt_ft = 145366.45 * (1.0 - (hpa / 1013.25) ** 0.190284)
    return alt_ft / 100.0


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_nm = 3440.065
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r_nm * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def slerp(lat1: float, lon1: float, lat2: float, lon2: float, frac: float) -> tuple[float, float]:
    p1, l1 = math.radians(lat1), math.radians(lon1)
    p2, l2 = math.radians(lat2), math.radians(lon2)
    dp, dl = p2 - p1, l2 - l1
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    delta = 2.0 * math.asin(min(1.0, math.sqrt(a)))
    if delta < 1e-12:
        return lat1, lon1
    sd = math.sin(delta)
    k1 = math.sin((1.0 - frac) * delta) / sd
    k2 = math.sin(frac * delta) / sd
    x = k1 * math.cos(p1) * math.cos(l1) + k2 * math.cos(p2) * math.cos(l2)
    y = k1 * math.cos(p1) * math.sin(l1) + k2 * math.cos(p2) * math.sin(l2)
    z = k1 * math.sin(p1) + k2 * math.sin(p2)
    return math.degrees(math.atan2(z, math.hypot(x, y))), math.degrees(math.atan2(y, x))


def wind_components(ws_kt: float, wd_deg: float, track_deg: float) -> tuple[float, float]:
    diff = math.radians(wd_deg - track_deg)
    wc = -ws_kt * math.cos(diff)
    xw = ws_kt * math.sin(diff)
    return wc, xw


def point_in_polygon(lat: float, lon: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(poly)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        yi, xi = poly[i]
        yj, xj = poly[j]
        if (yi > lat) != (yj > lat):
            x_intersect = (xj - xi) * (lat - yi) / (yj - yi) + xi
            if lon < x_intersect:
                inside = not inside
        j = i
    return inside


def _edges_from_centers(arr: np.ndarray) -> np.ndarray:
    if len(arr) < 2:
        return np.array([arr[0] - 0.5, arr[0] + 0.5])
    mids = 0.5 * (arr[:-1] + arr[1:])
    return np.concatenate(([arr[0]], mids, [arr[-1]]))


def _sigmet_route_span(points: list[dict], poly: list[tuple[float, float]]) -> tuple[float, float] | None:
    hits = [p["dist_nm"] for p in points if point_in_polygon(p["lat"], p["lon"], poly)]
    if not hits:
        return None
    return min(hits), max(hits)


def _fmt_fl(val: float | None) -> str:
    return f"FL{int(round(val)):03d}" if val is not None else "?"


def isa_temp_k(alt_ft: float) -> float:
    return max(216.65, 288.15 - 0.0019812 * max(0.0, alt_ft))


def isa_density_ratio(alt_ft: float) -> float:
    h = max(0.0, alt_ft)
    if h <= 36089.24:
        return (1.0 - 6.8755856e-6 * h) ** 4.2558797
    return 0.297076 * math.exp(-(h - 36089.24) / 20806.0)


def ias_to_tas(ias_kt: float, alt_ft: float) -> float:
    return ias_kt / math.sqrt(max(0.05, isa_density_ratio(alt_ft)))


def mach_to_tas(mach: float, alt_ft: float) -> float:
    return mach * 661.4786 * math.sqrt(isa_temp_k(alt_ft) / 288.15)


def compute_gs(tas_kt: float, wc_kt: float, xw_kt: float) -> float:
    wc = wc_kt if math.isfinite(wc_kt) else 0.0
    xw = xw_kt if math.isfinite(xw_kt) else 0.0
    tas_eff = math.sqrt(max(400.0, tas_kt * tas_kt - xw * xw))
    return max(80.0, tas_eff + wc)


def climb_vs_fpm(alt_ft: float) -> float:
    for lo, hi, vs in CLIMB_VS_TABLE:
        if lo <= alt_ft < hi:
            return vs
    return CLIMB_VS_TABLE[-1][2]


def interp_2d(prof: dict, key: str, d_val: float, f_val: float) -> float:
    dist = prof["dist"]
    fls = prof["fls"]
    arr = prof[key]
    idx = int(np.searchsorted(dist, d_val))
    if idx <= 0:
        col = arr[:, 0]
    elif idx >= len(dist):
        col = arr[:, -1]
    else:
        d0, d1 = float(dist[idx - 1]), float(dist[idx])
        w = (d_val - d0) / max(1e-9, d1 - d0)
        c0, c1 = arr[:, idx - 1], arr[:, idx]
        col = np.where(np.isfinite(c0) & np.isfinite(c1), c0 * (1.0 - w) + c1 * w, np.nan)
    mask = np.isfinite(col)
    if not np.any(mask):
        return float("nan")
    return float(np.interp(f_val, fls[mask], col[mask], left=np.nan, right=np.nan))


def _load_csv_into_db(
    path: str,
    db: dict[str, list[tuple[float, float]]],
    override: bool = False,
    verbose: bool = True,
) -> int:
    if not os.path.exists(path):
        if verbose:
            print(f"[INFO] Файл {os.path.basename(path)} не найден — пропускаю.")
        return 0

    count = 0
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return 0
        cols = {c.strip().lower(): c for c in reader.fieldnames}

        id_col = next((cols[k] for k in ("ident", "id", "name", "code", "fix") if k in cols), None)
        lat_col = next((cols[k] for k in ("latitude_deg", "latitude", "lat") if k in cols), None)
        lon_col = next((cols[k] for k in ("longitude_deg", "longitude", "lon", "lng") if k in cols), None)
        if not (id_col and lat_col and lon_col):
            if verbose:
                print(f"[WARN] В {os.path.basename(path)} не распознаны столбцы ({reader.fieldnames}). Пропускаю.")
            return 0

        for row in reader:
            ident = (row.get(id_col) or "").strip().upper()
            if not ident:
                continue
            try:
                lat = float(row[lat_col])
                lon = float(row[lon_col])
            except (TypeError, ValueError):
                continue
            if override:
                db[ident] = [(lat, lon)]
            else:
                db.setdefault(ident, []).append((lat, lon))
            count += 1

    if verbose:
        print(f"[OK] Загружено из {os.path.basename(path)}: {count} записей")
    return count


def load_airport_elevations(base_dir: str = BASE_DIR) -> dict[str, float]:
    key = os.path.abspath(base_dir)
    if key in _ELEV_DB_CACHE:
        return _ELEV_DB_CACHE[key]

    path = os.path.join(key, "airports.csv")
    elevs: dict[str, float] = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames:
                cols = {c.strip().lower(): c for c in reader.fieldnames}
                id_col = next((cols[k] for k in ("ident", "id", "code") if k in cols), None)
                el_col = next((cols[k] for k in ("elevation_ft", "elevation") if k in cols), None)
                if id_col and el_col:
                    for row in reader:
                        ident = (row.get(id_col) or "").strip().upper()
                        raw_el = (row.get(el_col) or "").strip()
                        if not ident or not raw_el:
                            continue
                        try:
                            elevs[ident] = float(raw_el)
                        except ValueError:
                            continue

    _ELEV_DB_CACHE[key] = elevs
    return elevs


def load_point_db(base_dir: str = BASE_DIR, *, custom_csv_path: str | None = None) -> dict[str, list[tuple[float, float]]]:
    key = os.path.abspath(base_dir)
    if key not in _BASE_DB_CACHE:
        base_db: dict[str, list[tuple[float, float]]] = {}
        _load_csv_into_db(os.path.join(key, "airports.csv"), base_db)
        _load_csv_into_db(os.path.join(key, "navaids.csv"), base_db)
        _load_csv_into_db(os.path.join(key, "fixes.csv"), base_db)
        _BASE_DB_CACHE[key] = base_db

    db = dict(_BASE_DB_CACHE[key])
    _load_csv_into_db(custom_csv_path if custom_csv_path is not None else os.path.join(key, "custom_points.csv"), db, override=True, verbose=False)
    return db


def parse_coord_token(token: str) -> tuple[float, float] | None:
    t = token.strip().upper()
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)", t)
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
        return (lat, lon) if (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) else None
    m = re.fullmatch(r"(\d{2})(\d{2})([NS])(\d{3})(\d{2})([EW])", t)
    if m:
        lat = int(m.group(1)) + int(m.group(2)) / 60.0
        lon = int(m.group(4)) + int(m.group(5)) / 60.0
        lat = lat if m.group(3) == "N" else -lat
        lon = lon if m.group(6) == "E" else -lon
        return (lat, lon) if (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) else None
    m = re.fullmatch(r"(\d{2})(\d{2})(\d{2})([NS])(\d{3})(\d{2})(\d{2})([EW])", t)
    if m:
        lat = int(m.group(1)) + int(m.group(2)) / 60.0 + int(m.group(3)) / 3600.0
        lon = int(m.group(5)) + int(m.group(6)) / 60.0 + int(m.group(7)) / 3600.0
        lat = lat if m.group(4) == "N" else -lat
        lon = lon if m.group(8) == "E" else -lon
        return (lat, lon) if (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) else None
    return None


def resolve_route(
    route_str: str,
    db: dict[str, list[tuple[float, float]]],
    route_points: list[tuple[str, float, float]] | None = None,
) -> list[dict]:
    # Если передана полная последовательность GPS-точек (>=2) и она
    # соответствует строке маршрута по составу/порядку имён — используем
    # её напрямую, без обращений к БД и без добавления лишних точек.
    if route_points and len(route_points) >= 2:
        pts_list: list[tuple[str, float, float]] = []
        for ident, lat, lon in route_points:
            key = str(ident).strip().upper()
            la, lo = float(lat), float(lon)
            if key and -90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0:
                pts_list.append((key, la, lo))
        if len(pts_list) >= 2:
            raw_tokens = [
                t.strip().upper()
                for t in (route_str or "").split()
                if t.strip() and t.strip().upper() != "DCT"
            ]
            coord_names = [p[0] for p in pts_list]
            if not raw_tokens or raw_tokens == coord_names:
                return [{"name": n, "lat": la, "lon": lo} for n, la, lo in pts_list]

    saved_map: dict[str, tuple[float, float]] = {}
    if route_points:
        for ident, lat, lon in route_points:
            key = str(ident).strip().upper()
            la, lo = float(lat), float(lon)
            if key and -90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0:
                saved_map[key] = (la, lo)

    raw_tokens = [t.strip().upper() for t in route_str.split() if t.strip()]
    tokens: list[str] = []
    for t in raw_tokens:
        if t == "DCT":
            continue
        if AIRWAY_RE.fullmatch(t) and not APPROACH_FIX_RE.fullmatch(t) and t not in db and t not in saved_map:
            print(f"[WARN] Пропущена трасса: {t} (соседние точки соединяются напрямую)")
            continue
        tokens.append(t)

    if len(tokens) < 2:
        raise ValueError("В маршруте должно быть минимум 2 точки (вылет и прилёт).")

    missing = []
    for t in tokens:
        if t not in saved_map and parse_coord_token(t) is None and t not in db:
            missing.append(t)

    def get_candidates(tok: str) -> list[tuple[float, float]]:
        if tok in saved_map:
            return [saved_map[tok]]
        c = parse_coord_token(tok)
        if c is not None:
            return [c]
        if tok in db:
            return db[tok]
        return []

    resolved_pairs: list[tuple[str, float, float]] = []
    for t in tokens:
        cands = get_candidates(t)
        if not cands:
            continue
        if not resolved_pairs:
            resolved_pairs.append((t, cands[0][0], cands[0][1]))
        else:
            prev_lat, prev_lon = resolved_pairs[-1][1], resolved_pairs[-1][2]
            best = min(
                cands,
                key=lambda p: haversine_nm(prev_lat, prev_lon, p[0], p[1]),
            )
            resolved_pairs.append((t, best[0], best[1]))

    if len(resolved_pairs) < 2:
        raise ValueError(
            "Не найдены точки в базе: "
            + ", ".join(missing)
            + ".\nДобавь их в custom_points.csv в формате:\nident,lat,lon"
        )

    if missing:
        raise ValueError("Не найдены координаты точек: " + ", ".join(missing) + ". Пришли полный маршрут.")
    return [{"name": n, "lat": la, "lon": lo} for n, la, lo in resolved_pairs]

def _apply_route_points(waypoints, route_points):
    return waypoints  # coordinates already preferred in resolve_route


def resample_route(waypoints: list[dict], max_points: int = 30) -> list[dict]:
    total = sum(
        haversine_nm(waypoints[i]["lat"], waypoints[i]["lon"], waypoints[i + 1]["lat"], waypoints[i + 1]["lon"])
        for i in range(len(waypoints) - 1)
    )
    if total < 1.0:
        raise ValueError("Суммарная дистанция маршрута < 1 NM.")
    step_nm = max(30.0, total / max_points)

    first_tc = bearing_deg(waypoints[0]["lat"], waypoints[0]["lon"], waypoints[1]["lat"], waypoints[1]["lon"])
    pts = [{
        "lat": waypoints[0]["lat"],
        "lon": waypoints[0]["lon"],
        "dist_nm": 0.0,
        "track_deg": first_tc,
        "label": waypoints[0]["name"],
    }]

    cum = 0.0
    for i in range(len(waypoints) - 1):
        w1, w2 = waypoints[i], waypoints[i + 1]
        d = haversine_nm(w1["lat"], w1["lon"], w2["lat"], w2["lon"])
        if d < 0.1:
            continue
        tc = bearing_deg(w1["lat"], w1["lon"], w2["lat"], w2["lon"])
        n = max(1, math.ceil(d / step_nm))
        for k in range(1, n + 1):
            frac = k / n
            lat, lon = slerp(w1["lat"], w1["lon"], w2["lat"], w2["lon"], frac)
            pts.append({
                "lat": lat,
                "lon": lon,
                "dist_nm": cum + d * frac,
                "track_deg": tc,
                "label": w2["name"] if k == n else "",
            })
        cum += d
    return pts


def _get_wind(prof: dict | None, d_val: float, alt_ft: float, total_dist_nm: float, use_wind: bool) -> tuple[float, float]:
    if not use_wind or prof is None:
        return 0.0, 0.0
    dc = max(0.0, min(total_dist_nm, d_val))
    if all(k in prof for k in ("east","north","track_deg")):
        i=min(len(prof["dist"])-1,int(np.searchsorted(prof["dist"],dc,side="left")))
        track=math.radians(float(prof["track_deg"][i]))
        u=interp_2d(prof,"east",dc,alt_ft/100.)
        v=interp_2d(prof,"north",dc,alt_ft/100.)
        wc=u*math.sin(track)+v*math.cos(track)
        xw=-u*math.cos(track)+v*math.sin(track)
    else:
        wc = interp_2d(prof, "wc", dc, alt_ft / 100.0)
        xw = interp_2d(prof, "xw", dc, alt_ft / 100.0)
    return (wc if math.isfinite(wc) else 0.0), (xw if math.isfinite(xw) else 0.0)


def _simulate_climb(
    total_dist_nm: float,
    dep_elev_ft: float,
    target_ft: float,
    wp_dists: dict[str, float],
    prof: dict | None,
    use_wind: bool,
    speed_constraints: dict[str, float],
    alt_constraints: dict[str, tuple[float | None, float | None]],
) -> tuple[list[tuple[float, float, float]], list[str]]:
    notes: list[str] = []
    d = 0.0
    alt = max(0.0, dep_elev_ft)
    pts: list[tuple[float, float, float]] = [(d, alt, 0.0)]

    if alt >= target_ft - 1.0:
        return pts, notes

    climb_spd_caps = [
        (wd, float(speed_constraints[name]))
        for name, wd in wp_dists.items()
        if name in speed_constraints and wd <= 0.45 * total_dist_nm
    ]
    climb_alt_caps = [
        (name, wd, lo, hi)
        for name, wd in wp_dists.items()
        if name in alt_constraints and wd <= 0.45 * total_dist_nm
        for lo, hi in [alt_constraints[name]]
    ]
    reported_max: set[str] = set()
    did_fl100_accel = False
    step_ft = 250.0

    for _ in range(500):
        if alt >= target_ft - 1e-6 or d > total_dist_nm + 150.0:
            break

        active_spd_cap = min((cap for wd, cap in climb_spd_caps if d < wd), default=999.0)

        if (
            not did_fl100_accel
            and CLIMB_ACCEL_FL100_NM > 0.0
            and dep_elev_ft < 10000.0 < target_ft
            and alt >= 10000.0
            and active_spd_cap > CLIMB_IAS_BELOW_100
        ):
            ias_avg = min(0.5 * (CLIMB_IAS_BELOW_100 + CLIMB_IAS_ABOVE_100), active_spd_cap)
            tas = min(ias_to_tas(ias_avg, 10000.0), mach_to_tas(CLIMB_MACH, 10000.0))
            wc, xw = _get_wind(prof, d, 10000.0, total_dist_nm, use_wind)
            gs = compute_gs(tas, wc, xw)
            dd = CLIMB_ACCEL_FL100_NM
            dt_min = (dd / gs) * 60.0
            d += dd
            pts.append((d, alt, dt_min))
            did_fl100_accel = True
            continue

        blocking = [
            (name, wd, hi)
            for name, wd, _, hi in climb_alt_caps
            if hi is not None and d < wd and alt >= hi - 1e-6
        ]
        if blocking:
            b_name, b_wd, b_hi = min(blocking, key=lambda x: x[1])
            dd = max(0.01, b_wd - d)
            ias = min(CLIMB_IAS_BELOW_100 if b_hi < 10000.0 else CLIMB_IAS_ABOVE_100, active_spd_cap)
            tas = min(ias_to_tas(ias, b_hi), mach_to_tas(CLIMB_MACH, b_hi))
            wc, xw = _get_wind(prof, d, b_hi, total_dist_nm, use_wind)
            gs = compute_gs(tas, wc, xw)
            dt_min = (dd / gs) * 60.0
            d = b_wd + 1e-4
            pts.append((d, b_hi, dt_min))
            if b_name not in reported_max:
                notes.append(f"Набор {b_name} (не выше {b_hi:.0f} ft): выдержано ограничение потолка")
                reported_max.add(b_name)
            continue

        next_alt = min(target_ft, alt + step_ft)
        if alt < 10000.0 < next_alt and target_ft > 10000.0:
            next_alt = 10000.0
        for _, wd, _, hi in climb_alt_caps:
            if hi is not None and d < wd and alt < hi < next_alt:
                next_alt = hi

        mid_alt = 0.5 * (alt + next_alt)
        base_ias = CLIMB_IAS_BELOW_100 if mid_alt < 10000.0 else CLIMB_IAS_ABOVE_100
        ias = min(base_ias, active_spd_cap)
        tas = min(ias_to_tas(ias, mid_alt), mach_to_tas(CLIMB_MACH, mid_alt))
        wc, xw = _get_wind(prof, d, mid_alt, total_dist_nm, use_wind)
        gs = compute_gs(tas, wc, xw)
        vs = climb_vs_fpm(mid_alt)
        dt_min = (next_alt - alt) / vs
        dd = gs * (dt_min / 60.0)
        d += dd
        alt = next_alt
        pts.append((d, alt, dt_min))

    if use_wind:
        d_arr = np.array([p[0] for p in pts])
        a_arr = np.array([p[1] for p in pts])
        for name, wd, lo, _ in climb_alt_caps:
            if lo is not None:
                a_at = float(np.interp(wd, d_arr, a_arr))
                if a_at >= lo - 1.0:
                    notes.append(f"Набор {name} (не ниже {lo:.0f} ft): выполнено ({a_at:.0f} ft)")
                else:
                    notes.append(f"Набор {name} (не ниже {lo:.0f} ft): ВНИМАНИЕ, модель ниже ({a_at:.0f} ft)")

    return pts, notes


def _simulate_descent(
    total_dist_nm: float,
    arr_elev_ft: float,
    target_ft: float,
    wp_dists: dict[str, float],
    prof: dict | None,
    use_wind: bool,
    speed_constraints: dict[str, float],
    alt_constraints: dict[str, tuple[float | None, float | None]],
) -> tuple[list[tuple[float, float, float]], list[str]]:
    notes: list[str] = []
    d = total_dist_nm
    alt = max(0.0, arr_elev_ft)
    pts_rev: list[tuple[float, float, float]] = [(d, alt, 0.0)]

    if alt >= target_ft - 1.0:
        return pts_rev, notes

    still_ratio = 1000.0 / (6076.12 * math.tan(math.radians(DESCENT_ANGLE_DEG)))
    appr_alt_ft = min(target_ft, alt + DECEL_APPR_AGL_FT)
    step_ft = 250.0

    desc_spd_caps = [
        (wd, float(speed_constraints[name]))
        for name, wd in wp_dists.items()
        if name in speed_constraints and wd >= 0.55 * total_dist_nm
    ]
    desc_alt_caps = [
        (name, wd, lo, hi)
        for name, wd in wp_dists.items()
        if name in alt_constraints and wd >= 0.55 * total_dist_nm
        for lo, hi in [alt_constraints[name]]
    ]
    checked_alt: set[str] = set()

    def step_alt_back(next_alt: float, base_ias: float, mach_lim: float) -> None:
        nonlocal d, alt
        mid_alt = 0.5 * (alt + next_alt)
        active_cap = min((cap for wd, cap in desc_spd_caps if d >= wd), default=999.0)
        ias = min(base_ias, active_cap)
        tas = min(ias_to_tas(ias, mid_alt), mach_to_tas(mach_lim, mid_alt))
        wc, xw = _get_wind(prof, d, mid_alt, total_dist_nm, use_wind)
        gs = compute_gs(tas, wc, xw)
        dd = ((next_alt - alt) / 1000.0) * still_ratio * (gs / max(1.0, tas))
        dt_min = (dd / gs) * 60.0
        d_new = d - dd

        crossed = sorted(
            [(name, wd, lo, hi) for name, wd, lo, hi in desc_alt_caps if d_new <= wd <= d and name not in checked_alt],
            key=lambda x: x[1],
            reverse=True,
        )
        if crossed:
            name, wd, lo, hi = crossed[0]
            frac = (d - wd) / max(1e-9, d - d_new)
            alt_at_w = alt + frac * (next_alt - alt)
            checked_alt.add(name)
            if lo is not None and alt_at_w < lo - 1.0:
                pts_rev.append((wd, alt_at_w, dt_min * frac))
                pts_rev.append((wd - 1e-4, lo, 0.0))
                if use_wind:
                    notes.append(f"Снижение {name} (не ниже {lo:.0f} ft): профиль приподнят с {alt_at_w:.0f} до {lo:.0f} ft")
                d = wd - 1e-4
                alt = lo
                return
            if hi is not None and alt_at_w > hi + 1.0:
                pts_rev.append((wd, alt_at_w, dt_min * frac))
                pts_rev.append((wd - 1e-4, hi, 0.0))
                if use_wind:
                    notes.append(f"Снижение {name} (не выше {hi:.0f} ft): профиль опущен с {alt_at_w:.0f} до {hi:.0f} ft")
                d = wd - 1e-4
                alt = hi
                return
            if use_wind:
                lbl = f"не ниже {lo:.0f} ft" if lo is not None else f"не выше {hi:.0f} ft"
                notes.append(f"Снижение {name} ({lbl}): выполнено ({alt_at_w:.0f} ft)")

        d = d_new
        alt = next_alt
        pts_rev.append((d, alt, dt_min))

    for _ in range(200):
        if alt >= appr_alt_ft - 1e-6 or d < -150.0:
            break
        nxt = min(appr_alt_ft, alt + step_ft)
        step_alt_back(nxt, FINAL_APPR_IAS_KT, DESCENT_MACH)

    if DECEL_APPR_NM > 0.0 and target_ft > appr_alt_ft + 1.0:
        active_cap = min((cap for wd, cap in desc_spd_caps if d >= wd), default=999.0)
        ias_avg = min(0.5 * (FINAL_APPR_IAS_KT + DESCENT_IAS_BELOW_100), active_cap)
        tas = ias_to_tas(ias_avg, alt)
        wc, xw = _get_wind(prof, d, alt, total_dist_nm, use_wind)
        gs = compute_gs(tas, wc, xw)
        dd = DECEL_APPR_NM
        dt_min = (dd / gs) * 60.0
        d -= dd
        pts_rev.append((d, alt, dt_min))

    did_fl100_decel = False
    for _ in range(500):
        if alt >= target_ft - 1e-6 or d < -150.0:
            break
        if (
            not did_fl100_decel
            and DECEL_FL100_NM > 0.0
            and appr_alt_ft < 10000.0 < target_ft
            and alt >= 10000.0 - 1e-6
        ):
            active_cap = min((cap for wd, cap in desc_spd_caps if d >= wd), default=999.0)
            ias_avg = min(0.5 * (DESCENT_IAS_BELOW_100 + DESCENT_IAS_ABOVE_100), active_cap)
            tas = min(ias_to_tas(ias_avg, 10000.0), mach_to_tas(DESCENT_MACH, 10000.0))
            wc, xw = _get_wind(prof, d, 10000.0, total_dist_nm, use_wind)
            gs = compute_gs(tas, wc, xw)
            dd = DECEL_FL100_NM
            dt_min = (dd / gs) * 60.0
            d -= dd
            pts_rev.append((d, alt, dt_min))
            did_fl100_decel = True
            continue

        nxt = min(target_ft, alt + step_ft)
        if alt < 10000.0 < nxt and target_ft > 10000.0:
            nxt = 10000.0
        mid = 0.5 * (alt + nxt)
        base_ias = DESCENT_IAS_BELOW_100 if mid < 10000.0 else DESCENT_IAS_ABOVE_100
        step_alt_back(nxt, base_ias, DESCENT_MACH)

    pts_fwd: list[tuple[float, float, float]] = []
    n = len(pts_rev)
    for k in range(n - 1, -1, -1):
        dk, ak, _ = pts_rev[k]
        seg_dt = pts_rev[k + 1][2] if k + 1 < n else 0.0
        if k == n - 1:
            seg_dt = 0.0
        pts_fwd.append((dk, ak, seg_dt))
    return pts_fwd, notes


def _segment_time_to_dist(pts: list[tuple[float, float, float]], d_limit: float, from_start: bool) -> float:
    total = 0.0
    for i in range(1, len(pts)):
        d0, _, _ = pts[i - 1]
        d1, _, dt = pts[i]
        span = d1 - d0
        if span <= 1e-9 or dt <= 0.0:
            continue
        if from_start:
            if d1 <= d_limit:
                total += dt
            elif d0 < d_limit < d1:
                total += dt * ((d_limit - d0) / span)
        else:
            if d0 >= d_limit:
                total += dt
            elif d0 < d_limit < d1:
                total += dt * ((d1 - d_limit) / span)
    return total


def build_realistic_flight_profile(
    total_dist_nm: float,
    cruise_fl: float,
    dep_elev_ft: float,
    arr_elev_ft: float,
    wp_dists: dict[str, float],
    prof: dict,
    speed_constraints: dict[str, float],
    alt_constraints: dict[str, tuple[float | None, float | None]],
) -> dict:
    target_ft = float(cruise_fl) * 100.0

    c_pts, c_notes = _simulate_climb(
        total_dist_nm, dep_elev_ft, target_ft, wp_dists, prof, True, speed_constraints, alt_constraints
    )
    d_pts, d_notes = _simulate_descent(
        total_dist_nm, arr_elev_ft, target_ft, wp_dists, prof, True, speed_constraints, alt_constraints
    )
    d_pts_nw, _ = _simulate_descent(
        total_dist_nm, arr_elev_ft, target_ft, wp_dists, prof, False, speed_constraints, alt_constraints
    )

    toc_raw = c_pts[-1][0]
    tod_raw = d_pts[0][0]
    tod_nw_raw = d_pts_nw[0][0]
    tod_shift_nm = tod_raw - tod_nw_raw

    if toc_raw <= tod_raw:
        reached_cruise = True
        toc_nm = toc_raw
        tod_nm = tod_raw
        peak_fl = cruise_fl

        merged = [(p[0], p[1]) for p in c_pts]
        if tod_nm - toc_nm > 1e-4:
            merged.append((tod_nm, target_ft))
        merged.extend((p[0], p[1]) for p in d_pts[1:])

        climb_min = _segment_time_to_dist(c_pts, toc_nm, from_start=True)
        descent_min = _segment_time_to_dist(d_pts, tod_nm, from_start=False)
        cruise_min = 0.0
        if tod_nm - toc_nm > 0.1:
            n_sub = max(1, math.ceil((tod_nm - toc_nm) / 10.0))
            step = (tod_nm - toc_nm) / n_sub
            tas_crz = mach_to_tas(CRUISE_MACH, target_ft)
            for k in range(n_sub):
                dm = toc_nm + (k + 0.5) * step
                wc, xw = _get_wind(prof, dm, target_ft, total_dist_nm, use_wind=True)
                gs_crz = compute_gs(tas_crz, wc, xw)
                cruise_min += (step / gs_crz) * 60.0
        est_time_min = climb_min + cruise_min + descent_min
    else:
        reached_cruise = False
        c_d = np.array([p[0] for p in c_pts])
        c_a = np.array([p[1] for p in c_pts])
        d_d = np.array([p[0] for p in d_pts])
        d_a = np.array([p[1] for p in d_pts])
        grid = np.linspace(0.0, total_dist_nm, 500)
        cg = np.interp(grid, c_d, c_a, right=target_ft)
        dg = np.interp(grid, d_d, d_a, left=target_ft)
        diff = cg - dg
        if np.any(diff >= 0.0):
            idx = int(np.argmax(diff >= 0.0))
        else:
            idx = int(np.argmax(diff))
        if idx == 0:
            d_star, a_star = float(grid[0]), float(max(cg[0], dg[0]))
        else:
            x0, x1 = float(grid[idx - 1]), float(grid[idx])
            y0, y1 = float(diff[idx - 1]), float(diff[idx])
            frac = -y0 / max(1e-9, y1 - y0)
            d_star = x0 + frac * (x1 - x0)
            a_star = float(np.interp(d_star, c_d, c_a, right=target_ft))

        toc_nm = tod_nm = d_star
        peak_fl = a_star / 100.0
        merged = [(p[0], p[1]) for p in c_pts if p[0] < d_star]
        merged.append((d_star, a_star))
        merged.extend((p[0], p[1]) for p in d_pts if p[0] > d_star)
        est_time_min = _segment_time_to_dist(c_pts, d_star, from_start=True) + _segment_time_to_dist(d_pts, d_star, from_start=False)

    clean_d: list[float] = []
    clean_f: list[float] = []
    for dm, af in merged:
        dm_c = max(0.0, min(total_dist_nm, dm))
        if clean_d and dm_c < clean_d[-1]:
            continue
        if clean_d and abs(dm_c - clean_d[-1]) < 1e-6:
            clean_f[-1] = af / 100.0
            continue
        clean_d.append(dm_c)
        clean_f.append(af / 100.0)

    return {
        "dist": np.array(clean_d, dtype=float),
        "fl": np.array(clean_f, dtype=float),
        "toc_nm": toc_nm,
        "tod_nm": tod_nm,
        "climb_nm": toc_nm,
        "descent_nm": max(0.0, total_dist_nm - tod_nm),
        "cruise_nm": max(0.0, tod_nm - toc_nm),
        "peak_fl": peak_fl,
        "dep_elev_ft": dep_elev_ft,
        "arr_elev_ft": arr_elev_ft,
        "reached_cruise": reached_cruise,
        "est_time_min": est_time_min,
        "tod_shift_nm": tod_shift_nm,
         "tod_nw_valid": 0.0 <= tod_nw_raw <= total_dist_nm,
        "descent_nw_nm": max(0.0, total_dist_nm - tod_nw_raw),
        "notes": c_notes + d_notes,
        "wp_dists": wp_dists,
    }


def _interp_hour_scalar(arr: list, i0: int, i1: int, alpha: float) -> float:
    v0 = arr[i0] if i0 < len(arr) else None
    v1 = arr[i1] if i1 < len(arr) else None
    if v0 is not None and v1 is not None:
        return (1.0 - alpha) * float(v0) + alpha * float(v1)
    if alpha == 0 and v0 is not None: return float(v0)
    if alpha == 1 and v1 is not None: return float(v1)
    return float("nan")


def _interp_hour_wind(ws_arr: list, wd_arr: list, i0: int, i1: int, alpha: float) -> tuple[float, float]:
    s0 = ws_arr[i0] if i0 < len(ws_arr) else None
    d0 = wd_arr[i0] if i0 < len(wd_arr) else None
    s1 = ws_arr[i1] if i1 < len(ws_arr) else None
    d1 = wd_arr[i1] if i1 < len(wd_arr) else None
    ok0 = s0 is not None and d0 is not None
    ok1 = s1 is not None and d1 is not None
    if ok0 and ok1:
        r0, r1 = math.radians(float(d0)), math.radians(float(d1))
        u0, v0 = -float(s0) * math.sin(r0), -float(s0) * math.cos(r0)
        u1, v1 = -float(s1) * math.sin(r1), -float(s1) * math.cos(r1)
        u = (1.0 - alpha) * u0 + alpha * u1
        v = (1.0 - alpha) * v0 + alpha * v1
        spd = math.hypot(u, v)
        if spd < 1e-6:
            return 0.0, 0.0
        return spd, (math.degrees(math.atan2(-u, -v)) + 360.0) % 360.0
    if alpha == 0 and ok0: return float(s0), float(d0)
    if alpha == 1 and ok1: return float(s1), float(d1)
    return float("nan"), float("nan")


def fetch_open_meteo_profile(
    points: list[dict],
    dep_dt: datetime,
    arr_dt: datetime,
    model: str,
    *, eta_minutes=None, raw_data=None,
) -> dict:
    hourly_vars = []
    for p in LEVELS_HPA:
        hourly_vars.extend([
            f"temperature_{p}hPa",
            f"relative_humidity_{p}hPa",
            f"wind_speed_{p}hPa",
            f"wind_direction_{p}hPa",
        ])

    base_params = {
        "hourly": ",".join(hourly_vars),
        "wind_speed_unit": "kn",
        "timezone": "GMT",
        "models": model,
        "start_date": (dep_dt - timedelta(hours=2)).strftime("%Y-%m-%d"),
        "end_date": (arr_dt + timedelta(hours=2)).strftime("%Y-%m-%d"),
    }

    if raw_data is None:
        batches=[]
        for offset in range(0,len(points),10):
            batch=points[offset:offset+10]
            params=dict(base_params)
            params["latitude"]=",".join(f"{pt['lat']:.4f}" for pt in batch)
            params["longitude"]=",".join(f"{pt['lon']:.4f}" for pt in batch)
            batches.append(params)
        data=[]
        for batch_data in get_batches(batches,_open_meteo_get):
            if isinstance(batch_data,dict): batch_data=[batch_data]
            for item in batch_data:
                if item.get("error"): raise RuntimeError(f"Open-Meteo: {item.get('reason')}")
            data.extend(batch_data)
    else:
        data=raw_data
    if len(data) != len(points):
        raise RuntimeError(f"Open-Meteo вернул {len(data)} точек профиля вместо {len(points)}.")

    n_lev = len(LEVELS_HPA)
    n_pts = len(points)
    temp = np.full((n_lev, n_pts), np.nan)
    rh = np.full((n_lev, n_pts), np.nan)
    ws = np.full((n_lev, n_pts), np.nan)
    wd = np.full((n_lev, n_pts), np.nan)
    wc = np.full((n_lev, n_pts), np.nan)
    xw = np.full((n_lev, n_pts), np.nan)

    total_dist = max(1e-6, float(points[-1]["dist_nm"]))
    dur_s = max(60.0, (arr_dt - dep_dt).total_seconds())

    for j, item in enumerate(data):
        hourly = item.get("hourly", {})
        time_strs = hourly.get("time", [])
        if not time_strs:
            raise RuntimeError("Open-Meteo вернул пустой прогноз по времени.")
        times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in time_strs]
        eta = dep_dt + timedelta(minutes=float(eta_minutes[j])) if eta_minutes is not None else dep_dt + timedelta(seconds=dur_s * (float(points[j]["dist_nm"]) / total_dist))
        if eta < times[0] or eta > times[-1]:
            raise RuntimeError("Время прохождения точки вне доступного прогноза.")

        if eta <= times[0]:
            i0 = i1 = 0
            alpha = 0.0
        elif eta >= times[-1]:
            i0 = i1 = len(times) - 1
            alpha = 0.0
        else:
            i0 = max(0, max(k for k, t in enumerate(times) if t <= eta))
            i1 = min(len(times) - 1, i0 + 1)
            span_s = max(1.0, (times[i1] - times[i0]).total_seconds())
            alpha = (eta - times[i0]).total_seconds() / span_s

        for i, p in enumerate(LEVELS_HPA):
            kt = f"temperature_{p}hPa"
            kr = f"relative_humidity_{p}hPa"
            ks = f"wind_speed_{p}hPa"
            kd = f"wind_direction_{p}hPa"
            for key in (kt, kr, ks, kd):
                if key not in hourly:
                    raise RuntimeError(f"Модель '{model}' не вернула переменную '{key}'.")
            temp[i, j] = _interp_hour_scalar(hourly[kt], i0, i1, alpha)
            rh[i, j] = _interp_hour_scalar(hourly[kr], i0, i1, alpha)
            vs, vd = _interp_hour_wind(hourly[ks], hourly[kd], i0, i1, alpha)
            if math.isfinite(vs) and math.isfinite(vd):
                ws[i, j] = vs
                wd[i, j] = vd
                wc_val, xw_val = wind_components(vs, vd, points[j]["track_deg"])
                wc[i, j] = wc_val
                xw[i, j] = xw_val

    profile = {
        "fls": np.array([pressure_to_fl(p) for p in LEVELS_HPA]),
        "dist": np.array([pt["dist_nm"] for pt in points]),
        "temp": temp,
        "rh": rh,
        "ws": ws,
        "wd": wd,
        "wc": wc,
        "xw": xw,
        "east": -ws*np.sin(np.deg2rad(wd)),
        "north": -ws*np.cos(np.deg2rad(wd)),
        "track_deg":np.array([pt["track_deg"] for pt in points]),
    }
    profile["raw_data"] = data
    profile["eta_minutes"] = eta_minutes
    # Do not silently smooth real meteorological changes.
    return profile


def compute_turbulence_layers(prof: dict) -> dict:
    fls = prof["fls"]
    ws, wd, temp = prof["ws"], prof["wd"], prof["temp"]
    n_lev, n_pts = ws.shape

    u = -ws * np.sin(np.radians(wd))
    v = -ws * np.cos(np.radians(wd))

    vws = np.full((n_lev - 1, n_pts), np.nan)
    ri = np.full((n_lev - 1, n_pts), np.nan)
    risk = np.full((n_lev - 1, n_pts), np.nan)
    mid_fl = np.zeros(n_lev - 1)

    for i in range(n_lev - 1):
        p1, p2 = float(LEVELS_HPA[i]), float(LEVELS_HPA[i + 1])
        dz_ft = (float(fls[i + 1]) - float(fls[i])) * 100.0
        dz_m = dz_ft * 0.3048
        mid_fl[i] = 0.5 * (float(fls[i]) + float(fls[i + 1]))

        for j in range(n_pts):
            if not (
                math.isfinite(u[i, j]) and math.isfinite(u[i + 1, j])
                and math.isfinite(v[i, j]) and math.isfinite(v[i + 1, j])
            ):
                continue
            du_kt = float(u[i + 1, j] - u[i, j])
            dv_kt = float(v[i + 1, j] - v[i, j])
            vws_val = math.hypot(du_kt, dv_kt) / max(0.1, dz_ft / 1000.0)
            vws[i, j] = vws_val

            ri_val = float("nan")
            if math.isfinite(temp[i, j]) and math.isfinite(temp[i + 1, j]):
                t1_k = float(temp[i, j]) + 273.15
                t2_k = float(temp[i + 1, j]) + 273.15
                th1 = t1_k * (1000.0 / p1) ** 0.2857
                th2 = t2_k * (1000.0 / p2) ** 0.2857
                th_avg = 0.5 * (th1 + th2)
                n2 = (9.80665 / th_avg) * ((th2 - th1) / dz_m)
                du_ms = du_kt * 0.514444
                dv_ms = dv_kt * 0.514444
                s2 = (du_ms / dz_m) ** 2 + (dv_ms / dz_m) ** 2
                ri_val = n2 / max(s2, 1e-8)
                ri[i, j] = ri_val

            if not math.isfinite(ri_val):
                continue
            risk[i,j]=0
            if vws_val >= 8.0 or (math.isfinite(ri_val) and ri_val <= 0.5 and vws_val >= 5.0):
                risk[i, j] = 3
            elif vws_val >= 6.0 or (math.isfinite(ri_val) and ri_val <= 1.0 and vws_val >= 4.0):
                risk[i, j] = 2
            elif vws_val >= 4.0 or (math.isfinite(ri_val) and ri_val <= 2.0 and vws_val >= 2.5):
                risk[i, j] = 1

    return {
        "fl_edges": fls,
        "mid_fl": mid_fl,
        "vws": vws,
        "ri": ri,
        "risk": risk,
    }


def sample_along_profile(prof: dict, turb: dict, fp: dict) -> dict:
    dist = prof["dist"]
    dist_edges = _edges_from_centers(dist)
    fl_edges = turb["fl_edges"]
    fine_dist = np.linspace(float(dist[0]), float(dist[-1]), 160)
    fine_fl = np.interp(fine_dist, fp["dist"], fp["fl"])

    wc_vals: list[float] = []
    ice_mod: list[tuple[float, float]] = []
    ice_high: list[tuple[float, float]] = []
    turb_low: list[tuple[float, float]] = []
    turb_mod: list[tuple[float, float]] = []
    turb_sev: list[tuple[float, float]] = []
    vws_prof_vals: list[float] = []

    for d_val, f_val in zip(fine_dist, fine_fl):
        wv = interp_2d(prof, "wc", float(d_val), float(f_val))
        tv = interp_2d(prof, "temp", float(d_val), float(f_val))
        rv = interp_2d(prof, "rh", float(d_val), float(f_val))
        if math.isfinite(wv):
            wc_vals.append(wv)
        if math.isfinite(tv) and math.isfinite(rv) and (-20.0 <= tv <= 0.0):
            if rv >= 85.0 or (-15.0 <= tv <= 0.0 and rv >= 80.0):
                ice_high.append((float(d_val), float(f_val)))
            elif rv >= 70.0:
                ice_mod.append((float(d_val), float(f_val)))

        if fl_edges[0] <= f_val <= fl_edges[-1]:
            li = min(len(fl_edges) - 2, max(0, int(np.searchsorted(fl_edges, f_val) - 1)))
            lj = min(len(dist) - 1, max(0, int(np.searchsorted(dist_edges, d_val) - 1)))
            vws_v = float(turb["vws"][li, lj])
            rk = turb["risk"][li, lj]
            if math.isfinite(vws_v):
                vws_prof_vals.append(vws_v)
            if rk == 3:
                turb_sev.append((float(d_val), float(f_val)))
            elif rk == 2:
                turb_mod.append((float(d_val), float(f_val)))
            elif rk == 1:
                turb_low.append((float(d_val), float(f_val)))

    return {
        "wc_avg": float(np.mean(wc_vals)) if wc_vals else float("nan"),
        "ice_mod": ice_mod,
        "ice_high": ice_high,
        "turb_low": turb_low,
        "turb_mod": turb_mod,
        "turb_sev": turb_sev,
        "max_vws": max(vws_prof_vals) if vws_prof_vals else float("nan"),
    }


def fetch_convection_grid(
    waypoints: list[dict],
    dep_dt: datetime,
    arr_dt: datetime,
    model: str,
    n_lat: int = 8,
    n_lon: int = 8,
) -> dict:
    w_lats = [w["lat"] for w in waypoints]
    w_lons = [w["lon"] for w in waypoints]
    pad = 2.0
    lats = np.linspace(min(w_lats) - pad, max(w_lats) + pad, n_lat)
    lons = np.linspace(min(w_lons) - pad, max(w_lons) + pad, n_lon)
    lon_grid, lat_grid = np.meshgrid(lons, lats)

    params = {
        "latitude": ",".join(f"{v:.4f}" for v in lat_grid.ravel()),
        "longitude": ",".join(f"{v:.4f}" for v in lon_grid.ravel()),
        "hourly": "cape,precipitation",
        "timezone": "GMT",
        "models": model,
        "start_date": (dep_dt - timedelta(hours=2)).strftime("%Y-%m-%d"),
        "end_date": (arr_dt + timedelta(hours=2)).strftime("%Y-%m-%d"),
    }
    all_lats = lat_grid.ravel().tolist()
    all_lons = lon_grid.ravel().tolist()
    batches=[]
    for offset in range(0,len(all_lats),10):
        bp=dict(params)
        bp["latitude"]=",".join(f"{v:.4f}" for v in all_lats[offset:offset+10])
        bp["longitude"]=",".join(f"{v:.4f}" for v in all_lons[offset:offset+10])
        batches.append(bp)
    data=[]
    for batch_data in get_batches(batches,_open_meteo_get):
        if isinstance(batch_data,dict): batch_data=[batch_data]
        for item in batch_data:
            if item.get("error"): raise RuntimeError(f"Open-Meteo: {item.get('reason')}")
        data.extend(batch_data)
    if len(data) != n_lat * n_lon:
        raise RuntimeError(f"Open-Meteo вернул {len(data)} точек вместо {n_lat * n_lon}.")

    win_start = dep_dt - timedelta(hours=1)
    win_end = arr_dt + timedelta(hours=1)
    cape_max = np.full(len(data), np.nan)
    prec_max = np.full(len(data), np.nan)

    for idx, item in enumerate(data):
        hourly = item.get("hourly", {})
        time_strs = hourly.get("time", [])
        times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in time_strs]
        c_arr = hourly.get("cape", [])
        p_arr = hourly.get("precipitation", [])
        c_vals, p_vals = [], []
        for k, t in enumerate(times):
            if win_start <= t <= win_end:
                if k < len(c_arr) and c_arr[k] is not None:
                    c_vals.append(float(c_arr[k]))
                if k < len(p_arr) and p_arr[k] is not None:
                    p_vals.append(float(p_arr[k]))
        cape_max[idx] = max(c_vals) if c_vals else np.nan
        prec_max[idx] = max(p_vals) if p_vals else np.nan

    return {
        "lats": lats,
        "lons": lons,
        "cape": cape_max.reshape((n_lat, n_lon)),
        "precip": prec_max.reshape((n_lat, n_lon)),
    }


def _parse_sigmet_time(val) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return datetime.fromtimestamp(val, tz=timezone.utc)
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _alt_to_fl(val) -> float | None:
    if val is None:
        return None
    try:
        num = float(val)
        return num / 100.0 if num > 600 else num
    except (TypeError, ValueError):
        return None


def fetch_isigmets(points: list[dict], dep_dt: datetime, arr_dt: datetime) -> list[dict] | None:
    url = "https://aviationweather.gov/api/data/isigmet"
    try:
        resp = requests.get(url, params={"format": "json"}, timeout=20)
        resp.raise_for_status()
        raw = resp.json()
    except Exception as exc:
        print(f"[WARN] Не удалось получить ISIGMET с aviationweather.gov: {exc}")
        return None

    if not isinstance(raw, list):
        return None

    p_lats = [p["lat"] for p in points]
    p_lons = [p["lon"] for p in points]
    min_lat, max_lat = min(p_lats) - 2.0, max(p_lats) + 2.0
    min_lon, max_lon = min(p_lons) - 2.0, max(p_lons) + 2.0

    matched = []
    for s in raw:
        t_from = _parse_sigmet_time(s.get("validTimeFrom"))
        t_to = _parse_sigmet_time(s.get("validTimeTo"))
        if t_from and t_to and (t_to < dep_dt or t_from > arr_dt):
            continue

        coords_raw = s.get("coords") or []
        poly = []
        for c in coords_raw:
            if isinstance(c, dict) and "lat" in c and "lon" in c:
                poly.append((float(c["lat"]), float(c["lon"])))
        if len(poly) < 3:
            continue

        hits_route = any(point_in_polygon(pt["lat"], pt["lon"], poly) and
                         (not t_from or pt.get("eta_utc",dep_dt)>=t_from) and
                         (not t_to or pt.get("eta_utc",arr_dt)<=t_to) for pt in points)
        near_bbox = any(min_lat <= la <= max_lat and min_lon <= lo <= max_lon for la, lo in poly)
        if hits_route or near_bbox:
            matched.append({
                "fir": s.get("firId") or "?",
                "hazard": (s.get("hazard") or "?").upper(),
                "base_fl": _alt_to_fl(s.get("base")),
                "top_fl": _alt_to_fl(s.get("top")),
                "poly": poly,
                "hits_route": hits_route,
                "raw": s.get("rawSigmet") or "",
            })

    return matched
# ---------------------------------------------------------------------------
# Добавлено: константа MODEL, построение графиков с выносом TOC/TOD за схему
# и оркестратор run_weather_analysis
# ---------------------------------------------------------------------------

MODEL = os.getenv("WX_MODEL", "gfs_seamless")


def _format_toc_tod_texts(fp: dict, total_dist_nm: float) -> tuple[str, str]:
    toc_nm = float(fp["toc_nm"])
    tod_nm = float(fp["tod_nm"])
    tod_to_arr = max(0.0, total_dist_nm - tod_nm)
    shift = float(fp.get("tod_shift_nm", 0.0))
    nw_valid = bool(fp.get("tod_nw_valid", True))
    nw_desc = fp.get("descent_nw_nm")
    if nw_desc is None:
        nw_desc = max(0.0, tod_to_arr + shift)

    if not nw_valid:
        wind_note = ""
    elif shift >= 0.5:
        wind_note = (
            f"\nветер: позже на {abs(shift):.0f} NM "
            f"(ближе к ВПП; в штиль {nw_desc:.0f} NM до ВПП)"
        )
    elif shift <= -0.5:
        wind_note = (
            f"\nветер: раньше на {abs(shift):.0f} NM "
            f"(дальше от ВПП; в штиль {nw_desc:.0f} NM до ВПП)"
        )
    else:
        wind_note = "\nветер на снижении почти не сдвигает TOD (< 1 NM от штиля)"

    if not fp.get("reached_cruise", True):
        peak = float(fp.get("peak_fl", 0.0))
        combined = (
            f"TOC/TOD ~{toc_nm:.0f} NM (пик FL{peak:.0f}, "
            f"{tod_to_arr:.0f} до ВПП){wind_note}"
        )
        return combined, ""

    toc_text = f"TOC ~{toc_nm:.0f} NM"
    tod_text = f"TOD ~{tod_nm:.0f} NM (до ВПП: {tod_to_arr:.0f} NM){wind_note}"
    return toc_text, tod_text


def _draw_toc_tod_outside(
    ax,
    fp: dict,
    total_dist_nm: float,
    fl_lo: float,
    fl_hi: float,
) -> None:
    """Вертикальные ориентиры и точки TOC/TOD внутри поля, плашки — строго ЗА схемой сверху."""
    from matplotlib import transforms

    fig = ax.figure
    toc_nm = float(fp["toc_nm"])
    tod_nm = float(fp["tod_nm"])
    peak_fl = float(fp.get("peak_fl", 0.0))

    if fp.get("reached_cruise", True):
        ax.plot([toc_nm, toc_nm], [fl_lo, fl_hi], linestyle="--", linewidth=0.95, color="#334155", alpha=0.72, zorder=5)
        ax.plot([tod_nm, tod_nm], [fl_lo, fl_hi], linestyle="--", linewidth=0.95, color="#334155", alpha=0.72, zorder=5)
        ax.scatter([toc_nm, tod_nm], [peak_fl, peak_fl], s=42, color="#0f172a", edgecolor="white", linewidth=0.9, zorder=8)
    else:
        ax.plot([toc_nm, toc_nm], [fl_lo, fl_hi], linestyle="--", linewidth=0.95, color="#334155", alpha=0.72, zorder=5)
        ax.scatter([toc_nm], [peak_fl], s=46, color="#0f172a", edgecolor="white", linewidth=0.9, zorder=8)

    toc_text, tod_text = _format_toc_tod_texts(fp, total_dist_nm)
    trans = transforms.blended_transform_factory(ax.transData, ax.transAxes)
    box_kw = dict(boxstyle="round,pad=0.30", facecolor="#ffffff", edgecolor="#334155", linewidth=0.95)
    arrow_kw = dict(arrowstyle="-|>,head_width=0.22,head_length=0.36", color="#1e293b", lw=1.05, shrinkA=0, shrinkB=0)

    if not tod_text:
        x_box = max(0.30 * total_dist_nm, min(0.70 * total_dist_nm, toc_nm))
        ax.annotate(
            toc_text,
            xy=(toc_nm, 1.0),
            xycoords=trans,
            xytext=(x_box, 1.055),
            textcoords=trans,
            ha="center",
            va="bottom",
            fontsize=8.5,
            fontweight="bold",
            color="#0f172a",
            bbox=box_kw,
            arrowprops=arrow_kw,
            annotation_clip=False,
            zorder=12,
        )
        return

    toc_x = max(0.08 * total_dist_nm, min(0.86 * total_dist_nm, toc_nm))
    tod_x = max(0.28 * total_dist_nm, min(0.74 * total_dist_nm, tod_nm))

    ann_toc = ax.annotate(
        toc_text,
        xy=(toc_nm, 1.0),
        xycoords=trans,
        xytext=(toc_x, 1.06),
        textcoords=trans,
        ha="center",
        va="bottom",
        fontsize=8.8,
        fontweight="bold",
        color="#0f172a",
        bbox=box_kw,
        arrowprops=arrow_kw,
        annotation_clip=False,
        zorder=12,
    )
    ann_tod = ax.annotate(
        tod_text,
        xy=(tod_nm, 1.0),
        xycoords=trans,
        xytext=(tod_x, 1.06),
        textcoords=trans,
        ha="center",
        va="bottom",
        fontsize=8.2,
        fontweight="bold",
        color="#0f172a",
        bbox=box_kw,
        arrowprops=arrow_kw,
        annotation_clip=False,
        zorder=12,
    )

    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    ax_bb = ax.get_window_extent(renderer=renderer)
    toc_bb = ann_toc.get_window_extent(renderer=renderer)
    tod_bb = ann_tod.get_window_extent(renderer=renderer)

    pad_px = 4.0
    if toc_bb.x0 < ax_bb.x0 + pad_px:
        toc_x += ((ax_bb.x0 + pad_px - toc_bb.x0) / max(1.0, ax_bb.width)) * total_dist_nm
        ann_toc.set_position((toc_x, 1.06))
    if toc_bb.x1 > ax_bb.x1 - pad_px:
        toc_x -= ((toc_bb.x1 - (ax_bb.x1 - pad_px)) / max(1.0, ax_bb.width)) * total_dist_nm
        ann_toc.set_position((toc_x, 1.06))
    if tod_bb.x0 < ax_bb.x0 + pad_px:
        tod_x += ((ax_bb.x0 + pad_px - tod_bb.x0) / max(1.0, ax_bb.width)) * total_dist_nm
        ann_tod.set_position((tod_x, 1.06))
    if tod_bb.x1 > ax_bb.x1 - pad_px:
        tod_x -= ((tod_bb.x1 - (ax_bb.x1 - pad_px)) / max(1.0, ax_bb.width)) * total_dist_nm
        ann_tod.set_position((tod_x, 1.06))

    fig.canvas.draw()
    toc_bb = ann_toc.get_window_extent(renderer=renderer)
    tod_bb = ann_tod.get_window_extent(renderer=renderer)

    # При пересечении по горизонтали поднимаем компактную TOC-плашку на второй ярус
    if not (toc_bb.x1 + 10.0 < tod_bb.x0 or tod_bb.x1 + 10.0 < toc_bb.x0):
        ann_toc.set_position((toc_x, 1.185))


def _draw_waypoint_xticks(
    ax,
    points: list[dict],
    dep_dt: datetime,
    arr_dt: datetime,
    total_dist_nm: float,
) -> None:
    labeled = [p for p in points if p.get("label")]
    if len(labeled)>16:
        selected=[labeled[0]]
        for pt in labeled[1:-1]:
            if pt["dist_nm"]-selected[-1]["dist_nm"]>=total_dist_nm/14 and total_dist_nm-pt["dist_nm"]>=total_dist_nm/20:
                selected.append(pt)
        selected.append(labeled[-1])
        labeled=selected
    if not labeled:
        return

    ticks: list[float] = []
    labels: list[str] = []
    prev_x = -1e9
    stagger_row = 0

    for idx, pt in enumerate(labeled):
        x = float(pt["dist_nm"])
        name = str(pt["label"])
        is_first = idx == 0
        is_last = idx == len(labeled) - 1

        if is_first:
            txt = f"{name}\n0 NM\n{dep_dt:%H:%M} UTC"
            stagger_row = 0
        elif is_last:
            txt = f"{name}\n{total_dist_nm:.0f} NM\n{arr_dt:%H:%M} UTC"
            stagger_row = 0
        else:
            if (x - prev_x) < max(35.0, 0.085 * total_dist_nm):
                stagger_row = 1 - stagger_row
            else:
                stagger_row = 0
            eta = pt.get("eta_utc")
            base_lbl = f"{name}\n{x:.0f} NM" + (f"\n{eta:%H:%M}Z" if eta else "")
            txt = ("\n\n" + base_lbl) if stagger_row == 1 else base_lbl

        ticks.append(x)
        labels.append(txt)
        prev_x = x

    ax.set_xticks(ticks)
    ax.set_xticklabels(labels, fontsize=8.0, color="#1e293b")
    ax.tick_params(axis="x", length=5, pad=4)


def wind_display_grid(prof: dict, points: list[dict], nx: int = 1000, ny: int = 250) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Linear interpolation of the wind vector for display only.

    Interpolate east/north components in distance and pressure altitude,
    then project on the leg track. Never interpolate a headwind through a
    turn into a tailwind: the track changes at the actual waypoint.
    Missing source samples remain missing; no extrapolation of gaps.
    """
    dist = np.asarray(prof["dist"], dtype=float)
    fls = np.asarray(prof["fls"], dtype=float)
    spd = np.asarray(prof["ws"], dtype=float)
    direction = np.deg2rad(np.asarray(prof["wd"], dtype=float))
    east = -spd * np.sin(direction)
    north = -spd * np.cos(direction)
    # Include source vertices so even short legs retain their own heading.
    x = np.unique(np.r_[np.linspace(dist[0],dist[-1],nx),dist])
    y = np.unique(np.r_[np.linspace(fls[0],fls[-1],ny),fls])
    def interpolate(matrix):
        along = np.array([np.interp(x,dist,row) for row in matrix])
        return np.array([np.interp(y,fls,col) for col in along.T]).T
    # resample_route stores the incoming track at every point.
    leg_index = np.minimum(np.searchsorted(dist,x,side="left"),len(dist)-1)
    tracks = np.deg2rad(np.asarray([p["track_deg"] for p in points],dtype=float)[leg_index])
    projected = interpolate(east)*np.sin(tracks)[None,:] + interpolate(north)*np.cos(tracks)[None,:]
    return x,y,projected


def wind_check_csv(prof: dict, points: list[dict], fp: dict, model: str, dep_dt: datetime) -> bytes:
    """Diagnostic export of the exact forecast used for the chart.
    Interpolates vector components vertically, never across missing samples.
    One row per named waypoint and each covered 10-FL increment.
    """
    fls=np.asarray(prof["fls"],dtype=float)
    levels=range(math.ceil(fls[0]/10)*10,math.floor(fls[-1]/10)*10+1,10)
    speed=np.asarray(prof["ws"],dtype=float)
    direction=np.deg2rad(np.asarray(prof["wd"],dtype=float))
    east=-speed*np.sin(direction)
    north=-speed*np.cos(direction)
    out=io.StringIO(newline="")
    writer=csv.writer(out)
    writer.writerow(["model","departure_utc","waypoint","latitude","longitude","distance_nm","eta_utc",
                     "track_true_deg","flight_profile_fl","weather_fl","wd_deg_from","ws_kt",
                     "tailwind_kt","crosswind_kt","temperature_c"])
    def fmt(v,digits=1):
        return f"{v:.{digits}f}" if math.isfinite(v) else ""
    for j,point in enumerate(points):
        if not point.get("label"): continue
        track=float(point["track_deg"])
        d=float(point["dist_nm"])
        actual_fl=float(np.interp(d,fp["dist"],fp["fl"]))
        eta=point.get("eta_utc")
        for fl in levels:
            u=float(np.interp(fl,fls,east[:,j])); v=float(np.interp(fl,fls,north[:,j]))
            ws=math.hypot(u,v)
            wd=(math.degrees(math.atan2(-u,-v))%360) if math.isfinite(ws) and ws>1e-6 else math.nan
            wc=u*math.sin(math.radians(track))+v*math.cos(math.radians(track))
            xw=-u*math.cos(math.radians(track))+v*math.sin(math.radians(track))
            temp=float(np.interp(fl,fls,prof["temp"][:,j]))
            writer.writerow([model,dep_dt.isoformat(),point["label"],fmt(point["lat"],5),fmt(point["lon"],5),
                             fmt(d),eta.isoformat() if eta else "",fmt(track),fmt(actual_fl),fl,
                             fmt(wd),fmt(ws),fmt(wc),fmt(xw),fmt(temp)])
    return out.getvalue().encode("utf-8-sig")


def plot_wind_profile(
    prof: dict,
    points: list[dict],
    fp: dict,
    dep_code: str,
    arr_code: str,
    cruise_fl: float,
    dep_dt: datetime,
    arr_dt: datetime,
    model: str,
    output_path: str,
) -> str:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import TwoSlopeNorm
    from matplotlib.lines import Line2D

    dist = prof["dist"]
    fls = prof["fls"]
    wc = prof["wc"]
    temp = prof["temp"]
    total_dist_nm = float(dist[-1])

    grid_x,grid_y,grid_wc = wind_display_grid(prof,points)

    fig = plt.figure(figsize=(14.5, 9.4), dpi=140, facecolor="white")

    fig.text(
        0.5, 0.960,
        f"Ветер вдоль маршрута: {dep_code} → {arr_code} (FL{int(round(cruise_fl)):03d})",
        ha="center", va="center", fontsize=16, fontweight="bold", color="#0f172a",
    )
    fig.text(
        0.5, 0.914,
        format_time_banner(dep_dt, arr_dt, model),
        ha="center", va="center", fontsize=10.8, color="#1a3353",
        bbox=dict(boxstyle="round,pad=0.33", facecolor="#eef4fc", edgecolor="#9cb9db", linewidth=1.0),
    )

    ax = fig.add_axes([0.072, 0.195, 0.790, 0.545])
    finite=np.abs(grid_wc[np.isfinite(grid_wc)])
    limit=max(30, math.ceil(float(finite.max())/10)*10) if len(finite) else 30
    norm = TwoSlopeNorm(vmin=-limit,vcenter=0.0,vmax=limit)
    cmap = plt.get_cmap("RdYlGn").copy()
    cmap.set_bad("#9ca3af")

    pcm = ax.pcolormesh(grid_x,grid_y,grid_wc,cmap=cmap,norm=norm,shading="nearest",
                        edgecolors="none",antialiased=False,rasterized=True)
    # A uniform set of annotation positions, independent of waypoint density.
    # Label the actual displayed interpolated value (not a nearest cell).
    label_x=np.linspace(.035*total_dist_nm,.965*total_dist_nm,13)
    for i,fl in enumerate(fls):
        gy=int(np.searchsorted(grid_y,fl))
        for x_target in label_x:
            gx=int(np.argmin(np.abs(grid_x-x_target)))
            val=grid_wc[gy,gx]
            if not math.isfinite(val):
                continue
            iv=int(round(val))
            txt="0" if iv==0 else f"{iv:+d}"
            r,g,b,_=cmap(norm(val))
            color="white" if .2126*r+.7152*g+.0722*b<.47 else "#111827"
            # End levels are nudged inside the axes to avoid clipping text.
            label_fl=float(np.clip(fl,fls[0]+5,fls[-1]-5))
            ax.text(float(grid_x[gx]),label_fl,txt,ha="center",va="center",
                    fontsize=8,fontweight="semibold",color=color,zorder=3)
    if np.any(np.isfinite(temp)):
        DD, FF = np.meshgrid(dist, fls)
        cs = ax.contour(DD, FF, temp, levels=[-40.0, -20.0, 0.0], colors=["#475569", "#334155", "#1e3a8a"], linestyles=":", linewidths=1.15, zorder=4)
        ax.clabel(cs, fmt=lambda v: f"{int(round(v))}°C", inline=True, fontsize=7.6)

    ax.axhline(cruise_fl, color="#334155", linestyle=":", linewidth=1.0, alpha=0.75, zorder=5)
    ax.plot(fp["dist"], fp["fl"], color="#0f172a", linewidth=2.6, solid_capstyle="round", zorder=6)

    ax.set_xlim(float(dist[0]),float(dist[-1]))
    ax.set_ylim(float(fls[0]),float(fls[-1]))
    ax.set_yticks(fls)
    ax.set_yticklabels([f"FL{int(round(f)):03d}" for f in fls], fontsize=8.4, color="#1e293b")
    ax.set_ylabel("Высота (эшелон)", fontsize=10.5, color="#0f172a", labelpad=6)
    ax.set_xlabel("Расстояние от аэродрома вылета (морские мили, NM)", fontsize=10.5, color="#0f172a", labelpad=10)

    _draw_waypoint_xticks(ax, points, dep_dt, arr_dt, total_dist_nm)

    for sp in ax.spines.values():
        sp.set_edgecolor("#334155")
        sp.set_linewidth(1.0)

    cax = fig.add_axes([0.878, 0.195, 0.020, 0.545])
    cb = fig.colorbar(pcm, cax=cax)
    cb.set_label("Вдоль курса (узлы): встречный (−) / попутный (+)",
                 fontsize=9.8, color="#0f172a", labelpad=10)
    step=max(10,math.ceil(limit/5/10)*10)
    cb.set_ticks([v for v in range(-((limit//step)*step),limit+1,step)])
    cb.ax.tick_params(labelsize=8.4)

    _draw_toc_tod_outside(ax, fp, total_dist_nm, float(fls[0]),float(fls[-1]))

    legend_handles = [
        Line2D([0], [0], color="#0f172a", lw=2.6, label="Примерная траектория полёта"),
        Line2D([0], [0], color="#334155", lw=1.1, ls=":", label=f"Крейсерский эшелон FL{int(round(cruise_fl)):03d}"),
    ]
    fig.legend(
        handles=legend_handles,
        loc="lower center",
        bbox_to_anchor=(0.467, 0.052),
        ncol=2,
        frameon=True,
        facecolor="#ffffff",
        edgecolor="#cbd5e1",
        fontsize=9.2,
    )
    fig.text(
        0.5, 0.018,
        "Числа: − встречный, + попутный (узлы). Линейная интерполяция для отображения. Серый — нет данных.",

        ha="center", va="center", fontsize=8.8, color="#475569",
    )

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    fig.savefig(output_path, dpi=140, facecolor="white")
    plt.close(fig)
    return output_path


def plot_icing_profile(
    prof: dict,
    points: list[dict],
    fp: dict,
    sigmets: list[dict],
    dep_code: str,
    arr_code: str,
    cruise_fl: float,
    dep_dt: datetime,
    arr_dt: datetime,
    model: str,
    output_path: str,
) -> str:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import BoundaryNorm, ListedColormap
    from matplotlib.patches import Patch

    dist, fls, temp, rh = prof["dist"], prof["fls"], prof["temp"], prof["rh"]
    total_dist_nm = float(dist[-1])
    d_edges = _edges_from_centers(dist)
    fl_edges = _edges_from_centers(fls)

    ice_risk = np.where(np.isfinite(temp) & np.isfinite(rh), 0.0, np.nan)
    for i in range(len(fls)):
        for j in range(len(dist)):
            t, r = temp[i, j], rh[i, j]
            if math.isfinite(t) and math.isfinite(r) and -20.0 <= t <= 0.0:
                if r >= 85.0 or (-15.0 <= t <= 0.0 and r >= 80.0):
                    ice_risk[i, j] = 2
                elif r >= 70.0:
                    ice_risk[i, j] = 1

    fig = plt.figure(figsize=(14.5, 9.4), dpi=140, facecolor="white")
    fig.text(0.5, 0.960, f"Риск обледенения: {dep_code} → {arr_code} (FL{int(round(cruise_fl)):03d})",
             ha="center", va="center", fontsize=16, fontweight="bold", color="#0f172a")
    fig.text(0.5, 0.914, format_time_banner(dep_dt, arr_dt, model),
             ha="center", va="center", fontsize=10.8, color="#1a3353",
             bbox=dict(boxstyle="round,pad=0.33", facecolor="#eef4fc", edgecolor="#9cb9db", linewidth=1.0))

    ax = fig.add_axes([0.072, 0.195, 0.855, 0.545])
    cmap = ListedColormap(["#f8fafc", "#bae6fd", "#0284c7"])
    cmap.set_bad("#9ca3af")
    norm = BoundaryNorm([-0.5, 0.5, 1.5, 2.5], cmap.N)
    ax.pcolormesh(d_edges, fl_edges, ice_risk, cmap=cmap, norm=norm, shading="flat", edgecolors="#e2e8f0", linewidth=0.3)

    if np.any(np.isfinite(temp)):
        DD, FF = np.meshgrid(dist, fls)
        cs = ax.contour(DD, FF, temp, levels=[-20.0, 0.0], colors=["#1e3a8a", "#dc2626"], linestyles="--", linewidths=1.2, zorder=4)
        ax.clabel(cs, fmt=lambda v: f"{int(round(v))}°C", inline=True, fontsize=8.0)

    for s in sigmets:
        if "ICE" in s.get("hazard", ""):
            span = _sigmet_route_span(points, s["poly"])
            if span and s.get("base_fl") is not None and s.get("top_fl") is not None:
                ax.fill_between([span[0], span[1]], s["base_fl"], s["top_fl"], color="#ef4444", alpha=0.18, zorder=4)
                ax.text(0.5 * (span[0] + span[1]), 0.5 * (s["base_fl"] + s["top_fl"]),
                        f"SIGMET ICE\n{_fmt_fl(s['base_fl'])}-{_fmt_fl(s['top_fl'])}",
                        ha="center", va="center", fontsize=7.6, color="#991b1b", fontweight="bold", zorder=6)

    ax.plot(fp["dist"], fp["fl"], color="#0f172a", linewidth=2.6, zorder=6)
    ax.set_xlim(float(d_edges[0]), float(d_edges[-1]))
    ax.set_ylim(float(fl_edges[0]), float(fl_edges[-1]))
    ax.set_yticks(fls)
    ax.set_yticklabels([f"FL{int(round(f)):03d}" for f in fls], fontsize=8.4)
    ax.set_ylabel("Высота (эшелон)", fontsize=10.5)
    ax.set_xlabel("Расстояние от аэродрома вылета (NM)", fontsize=10.5, labelpad=10)
    _draw_waypoint_xticks(ax, points, dep_dt, arr_dt, total_dist_nm)
    _draw_toc_tod_outside(ax, fp, total_dist_nm, float(fl_edges[0]), float(fl_edges[-1]))

    fig.legend(
        handles=[
            Patch(facecolor="#bae6fd", edgecolor="#94a3b8", label="Умеренный риск (−20..0°C, RH ≥ 70%)"),
            Patch(facecolor="#0284c7", edgecolor="#475569", label="Высокий риск (RH ≥ 85% или −15..0°C, RH ≥ 80%)"),
            Patch(facecolor="#ef4444", alpha=0.25, edgecolor="#ef4444", label="ISIGMET ICE"),
            Patch(facecolor="#9ca3af", label="Нет данных"),
        ],
        loc="lower center", bbox_to_anchor=(0.5, 0.042), ncol=3, frameon=True, edgecolor="#cbd5e1", fontsize=8.8,
    )
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    fig.savefig(output_path, dpi=140, facecolor="white")
    plt.close(fig)
    return output_path


def plot_turbulence_profile(
    prof: dict,
    turb: dict,
    points: list[dict],
    fp: dict,
    sigmets: list[dict],
    dep_code: str,
    arr_code: str,
    cruise_fl: float,
    dep_dt: datetime,
    arr_dt: datetime,
    model: str,
    output_path: str,
) -> str:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import BoundaryNorm, ListedColormap
    from matplotlib.patches import Patch

    dist = prof["dist"]
    fl_edges = turb["fl_edges"]
    mid_fl = turb["mid_fl"]
    risk = turb["risk"]
    vws = turb["vws"]
    total_dist_nm = float(dist[-1])
    d_edges = _edges_from_centers(dist)

    fig = plt.figure(figsize=(14.5, 9.4), dpi=140, facecolor="white")
    fig.text(0.5, 0.960, f"Риск турбулентности (сдвиг ветра / Ri): {dep_code} → {arr_code} (FL{int(round(cruise_fl)):03d})",
             ha="center", va="center", fontsize=15.5, fontweight="bold", color="#0f172a")
    fig.text(0.5, 0.914, format_time_banner(dep_dt, arr_dt, model),
             ha="center", va="center", fontsize=10.8, color="#1a3353",
             bbox=dict(boxstyle="round,pad=0.33", facecolor="#eef4fc", edgecolor="#9cb9db", linewidth=1.0))

    ax = fig.add_axes([0.072, 0.195, 0.855, 0.545])
    cmap = ListedColormap(["#f8fafc", "#fef08a", "#fb923c", "#dc2626"])
    cmap.set_bad("#9ca3af")
    norm = BoundaryNorm([-0.5, 0.5, 1.5, 2.5, 3.5], cmap.N)
    ax.pcolormesh(d_edges, fl_edges, risk, cmap=cmap, norm=norm, shading="flat", edgecolors="#e2e8f0", linewidth=0.3)

    step_x = 1 if len(dist) <= 18 else 2
    for i in range(len(mid_fl)):
        for j in range(0, len(dist), step_x):
            val = vws[i, j]
            if not math.isfinite(val):
                continue
            rk = risk[i, j]
            ax.text(float(dist[j]), float(mid_fl[i]), f"{val:.1f}",
                    ha="center", va="center", fontsize=7.2 if len(dist) <= 18 else 6.4,
                    color="white" if rk >= 3 else "#1e293b", zorder=3)

    for s in sigmets:
        if "TURB" in s.get("hazard", ""):
            span = _sigmet_route_span(points, s["poly"])
            if span and s.get("base_fl") is not None and s.get("top_fl") is not None:
                ax.fill_between([span[0], span[1]], s["base_fl"], s["top_fl"], color="#7c3aed", alpha=0.16, zorder=4)
                ax.text(0.5 * (span[0] + span[1]), 0.5 * (s["base_fl"] + s["top_fl"]),
                        f"SIGMET TURB\n{_fmt_fl(s['base_fl'])}-{_fmt_fl(s['top_fl'])}",
                        ha="center", va="center", fontsize=7.5, color="#5b21b6", fontweight="bold", zorder=6)

    ax.plot(fp["dist"], fp["fl"], color="#0f172a", linewidth=2.6, zorder=6)
    ax.set_xlim(float(d_edges[0]), float(d_edges[-1]))
    ax.set_ylim(float(fl_edges[0]), float(fl_edges[-1]))
    ax.set_yticks(fl_edges)
    ax.set_yticklabels([f"FL{int(round(f)):03d}" for f in fl_edges], fontsize=8.4)
    ax.set_ylabel("Высота (эшелон)", fontsize=10.5)
    ax.set_xlabel("Расстояние от аэродрома вылета (NM)", fontsize=10.5, labelpad=10)
    _draw_waypoint_xticks(ax, points, dep_dt, arr_dt, total_dist_nm)
    _draw_toc_tod_outside(ax, fp, total_dist_nm, float(fl_edges[0]), float(fl_edges[-1]))

    fig.legend(
        handles=[
            Patch(facecolor="#9ca3af", label="Нет данных"),
            Patch(facecolor="#fef08a", edgecolor="#94a3b8", label="Слабая (VWS ≥ 4 kt/1000ft)"),
            Patch(facecolor="#fb923c", edgecolor="#94a3b8", label="Умеренная (VWS ≥ 6 kt/1000ft)"),
            Patch(facecolor="#dc2626", edgecolor="#475569", label="Сильная (VWS ≥ 8 kt/1000ft или Ri ≤ 0.5)"),
            Patch(facecolor="#7c3aed", alpha=0.22, edgecolor="#7c3aed", label="ISIGMET TURB"),
        ],
        loc="lower center", bbox_to_anchor=(0.5, 0.042), ncol=4, frameon=True, edgecolor="#cbd5e1", fontsize=8.4,
    )
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    fig.savefig(output_path, dpi=140, facecolor="white")
    plt.close(fig)
    return output_path


def plot_convection_map(
    conv: dict,
    waypoints: list[dict],
    sigmets: list[dict],
    dep_code: str,
    arr_code: str,
    dep_dt: datetime,
    arr_dt: datetime,
    model: str,
    output_path: str,
    base_dir: str = BASE_DIR,
) -> str:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Polygon, Patch
    from matplotlib.lines import Line2D
    import route_map

    lats, lons = conv["lats"], conv["lons"]
    cape, precip = conv["cape"], conv["precip"]

    fig = plt.figure(figsize=(13.5, 8.8), dpi=140, facecolor="white")
    fig.text(0.5, 0.955, f"Грозовая активность (CAPE / осадки / ISIGMET): {dep_code} → {arr_code}",
             ha="center", va="center", fontsize=15.5, fontweight="bold", color="#0f172a")
    fig.text(0.5, 0.908, format_time_banner(dep_dt, arr_dt, model),
             ha="center", va="center", fontsize=10.6, color="#1a3353",
             bbox=dict(boxstyle="round,pad=0.32", facecolor="#eef4fc", edgecolor="#9cb9db", linewidth=1.0))

    ax, _ = route_map.setup_geo_axes(
        fig, [0.08, 0.16, 0.78, 0.68],
        float(np.min(lats)) - 0.12, float(np.max(lats)) + 0.12,
        float(np.min(lons)) - 0.12, float(np.max(lons)) + 0.12,
        base_dir=base_dir,
    )

    cf = ax.contourf(
        lons, lats, np.ma.masked_invalid(cape),
        levels=[0, 100, 300, 600, 1000, 1500, 2500, 4000],
        cmap="YlOrRd", alpha=0.68, extend="max", zorder=2,
    )
    # Show the sampled area explicitly, including open precipitation zones.
    xmin, xmax = float(np.min(lons)), float(np.max(lons))
    ymin, ymax = float(np.min(lats)), float(np.max(lats))
    ax.set_facecolor("#e2e8f0")
    ax.plot([xmin, xmax, xmax, xmin, xmin], [ymin, ymin, ymax, ymax, ymin],
            color="#64748b", linestyle="--", linewidth=1.0, zorder=5)
    valid_precip = precip[np.isfinite(precip)]
    if valid_precip.size and float(valid_precip.max()) >= 0.5:
        ax.contourf(lons, lats, np.ma.masked_invalid(precip),
                    levels=[0.5, 2.0, 5.0, 10.0],
                    colors=["#38bdf8", "#0284c7", "#1d4ed8", "#1e3a8a"],
                    alpha=0.36, extend="max", zorder=3)
        # No inline labels: they can be clipped when a zone crosses the data boundary.
        bounds = [v for v in (0.5, 2.0, 5.0, 10.0)
                  if float(valid_precip.min()) < v < float(valid_precip.max())]
        if bounds:
            ax.contour(lons, lats, np.ma.masked_invalid(precip),
                       levels=bounds, colors="#0369a1", linewidths=1.1, zorder=3.1)


    for s in sigmets:
        poly = s["poly"]
        px = [p[1] for p in poly]
        py = [p[0] for p in poly]
        patch = Polygon(list(zip(px, py)), closed=True, facecolor="#dc2626", alpha=0.14 if s.get("hits_route") else 0.06,
                        edgecolor="#dc2626" if s.get("hits_route") else "#64748b", linewidth=1.5 if s.get("hits_route") else 0.9,
                        linestyle="-" if s.get("hits_route") else "--", zorder=4)
        ax.add_patch(patch)
        ax.text(float(np.mean(px)), float(np.mean(py)),
                f"{s.get('fir', '?')} {s.get('hazard', '?')}\n{_fmt_fl(s.get('base_fl'))}-{_fmt_fl(s.get('top_fl'))}",
                ha="center", va="center", fontsize=7.4, color="#7f1d1d" if s.get("hits_route") else "#475569",
                clip_on=True, zorder=5)

    w_lons = [w["lon"] for w in waypoints]
    w_lats = [w["lat"] for w in waypoints]
    ax.plot(w_lons, w_lats, color="#0f172a", linewidth=2.3, zorder=6)
    ax.scatter(w_lons[1:-1], w_lats[1:-1], s=32, color="#1d4ed8", edgecolor="white", linewidth=0.7, zorder=7)
    ax.scatter([w_lons[0]], [w_lats[0]], s=85, marker="s", color="#16a34a", edgecolor="white", linewidth=1.1, zorder=8)
    ax.scatter([w_lons[-1]], [w_lats[-1]], s=85, marker="s", color="#dc2626", edgecolor="white", linewidth=1.1, zorder=8)
    for w in waypoints:
        ax.text(w["lon"], w["lat"], f" {w['name']}", fontsize=7.8, color="#0f172a", va="bottom", ha="left",
                bbox=dict(boxstyle="round,pad=0.12", facecolor="white", edgecolor="none", alpha=0.75), zorder=8)

    cax = fig.add_axes([0.878, 0.16, 0.022, 0.68])
    cb = fig.colorbar(cf, cax=cax)
    cb.set_label("CAPE, Дж/кг (макс. за окно рейса)", fontsize=9.8)

    fig.legend(handles=[
        Patch(facecolor="#38bdf8", edgecolor="#0369a1", alpha=0.45, label="Осадки ≥ 0,5 мм/ч"),
        Line2D([0], [0], color="#dc2626", label="ISIGMET"),
        Line2D([0], [0], color="#64748b", linestyle="--", label="Граница области расчёта"),
    ], loc="lower center", bbox_to_anchor=(0.5, 0.054), ncol=3, fontsize=9.4,
       frameon=False, handlelength=2.2)
    fig.text(0.5, 0.027,
             "CAPE и осадки: максимум за окно рейса. Более тёмный синий — более интенсивные осадки. За пунктиром данные не рассчитаны.",
             ha="center", va="center", fontsize=8.5, color="#475569")
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    fig.savefig(output_path, dpi=140, facecolor="white")
    plt.close(fig)
    return output_path


def estimate_eta_minutes(points, fp, prof=None, speed_constraints=None, duration_min=None):
    """Integrate estimated ground speed along climbing/cruising/descending path."""
    distances=np.array([p["dist_nm"] for p in points],dtype=float)
    grid=np.unique(np.r_[distances, np.linspace(0,distances[-1],max(2,math.ceil(distances[-1]/2)+1))])
    elapsed=[0.0]
    for a,b in zip(grid,grid[1:]):
        mid=(a+b)/2
        alt=float(np.interp(mid,fp["dist"],fp["fl"]))*100
        climbing=mid<fp["toc_nm"]; descending=mid>=fp["tod_nm"]
        if climbing: tas=min(ias_to_tas(250 if alt<10000 else 270,alt),mach_to_tas(.76,alt))
        elif descending:
            ias=160 if distances[-1]-mid<8 else (250 if alt<10000 else 280)
            tas=min(ias_to_tas(ias,alt),mach_to_tas(.76,alt))
        else: tas=mach_to_tas(.76,alt)
        for label,cap in (speed_constraints or {}).items():
            wd=fp["wp_dists"].get(label)
            if wd is not None and abs(wd-mid)<=5: tas=min(tas,ias_to_tas(cap,alt))
        wc,xw=_get_wind(prof,mid,alt,distances[-1],prof is not None)
        elapsed.append(elapsed[-1]+60*(b-a)/compute_gs(tas,wc,xw))
    result=np.interp(distances,grid,elapsed)
    if duration_min is not None and result[-1]>0: result*=duration_min/result[-1]
    return result


def run_weather_analysis(
    route_str: str,
    cruise_fl: int,
    dep_utc: str,
    arr_utc: str | None,
    speed_constraints_kt: dict[str, float] | None = None,
    alt_constraints_ft: dict[str, tuple[float | None, float | None]] | None = None,
    model: str = MODEL,
    output_dir: str = "output_wx",
    base_dir: str = BASE_DIR,
    route_points: list[tuple[str, float, float]] | None = None,
    custom_csv_path: str | None = None,
) -> dict:
    db = load_point_db(base_dir,custom_csv_path=custom_csv_path)
    elevs = load_airport_elevations(base_dir)

    waypoints = resolve_route(route_str, db, route_points=route_points)
    waypoints = _apply_route_points(waypoints, route_points)

    dep_code = waypoints[0]["name"]
    arr_code = waypoints[-1]["name"]
    dep_dt = parse_utc(dep_utc)
    scheduled_arr = parse_utc(arr_utc) if arr_utc else None
    now = datetime.now(timezone.utc)
    if dep_dt < now - timedelta(days=3) or dep_dt > now + timedelta(days=10):
        raise ValueError("Выбери дату вылета не более чем на 10 дней вперёд или 3 дня назад.")
    if scheduled_arr and scheduled_arr - dep_dt > timedelta(hours=20):
        raise ValueError("Продолжительность маршрута превышает 20 часов.")
    if scheduled_arr and scheduled_arr <= dep_dt:
        raise ValueError("Время прилёта должно быть позже вылета.")
    duration_min = (scheduled_arr-dep_dt).total_seconds()/60 if scheduled_arr else None
    if cruise_fl>pressure_to_fl(max(LEVELS_HPA[-1],1)):
        raise ValueError(f"Данные модели доступны только до FL{int(pressure_to_fl(LEVELS_HPA[-1]))}.")
    points = resample_route(waypoints, max_points=20)
    total_dist_nm=float(points[-1]["dist_nm"])
    if len(points)>350: raise ValueError("Слишком длинный маршрут для одного анализа.")
    wp_dists={p["label"]:float(p["dist_nm"]) for p in points if p.get("label")}
    dep_elev=float(elevs.get(dep_code,0))
    arr_elev=float(elevs.get(arr_code,0))
    def flight(prof):
        return build_realistic_flight_profile(total_dist_nm,float(cruise_fl),dep_elev,arr_elev,wp_dists,prof,speed_constraints_kt or {},alt_constraints_ft or {})
    seed=flight(None)
    eta=estimate_eta_minutes(points,seed,None,speed_constraints_kt,duration_min)
    arr_dt=dep_dt+timedelta(minutes=float(eta[-1]))
    # Download hourly series once. Re-sample locally as the ground-speed estimate improves.
    if eta[-1] > 1200:
        raise ValueError("Расчётная продолжительность маршрута превышает 20 часов.")
    fetch_end=arr_dt if scheduled_arr else arr_dt+timedelta(hours=2)
    prof=fetch_open_meteo_profile(points,dep_dt,fetch_end,model,eta_minutes=eta)
    for _ in range(2):
        fp=flight(prof)
        eta=estimate_eta_minutes(points,fp,prof,speed_constraints_kt,duration_min)
        arr_dt=dep_dt+timedelta(minutes=float(eta[-1]))
        prof=fetch_open_meteo_profile(points,dep_dt,arr_dt,model,eta_minutes=eta,raw_data=prof["raw_data"])
    fp=flight(prof)
    for pt,mins in zip(points,eta): pt["eta_utc"]=dep_dt+timedelta(minutes=float(mins))
    turb=compute_turbulence_layers(prof)
    sampled=sample_along_profile(prof,turb,fp)
    with ThreadPoolExecutor(max_workers=2) as ex:
        conv_f=ex.submit(fetch_convection_grid,waypoints,dep_dt,arr_dt,model)
        sig_f=ex.submit(fetch_isigmets,points,dep_dt,arr_dt)
        conv=conv_f.result()
        sig_result=sig_f.result()
    sigmets=sig_result or []
    coverage=float(np.mean(np.isfinite(prof["ws"]) & np.isfinite(prof["temp"]) & np.isfinite(prof["rh"])))
    if coverage==0: raise RuntimeError("Высотные метеоданные отсутствуют.")
    quality=[]
    if coverage<1: quality.append(f"Покрытие высотных данных {coverage:.0%}; серый = нет данных")
    if sig_result is None: quality.append("ISIGMET недоступен")
    if not (np.all(np.isfinite(conv["cape"])) and np.all(np.isfinite(conv["precip"]))): quality.append("Неполные данные CAPE/осадков")
    if dep_code not in elevs or arr_code not in elevs: quality.append("Нет высоты одного из аэродромов")
    os.makedirs(output_dir, exist_ok=True)
    tag = f"{dep_code}_{arr_code}_{dep_dt:%Y%m%d_%H%M}"
    with _MPL_LOCK:
        wind_fp = plot_wind_profile(
            prof, points, fp, dep_code, arr_code, float(cruise_fl), dep_dt, arr_dt, model,
            os.path.join(output_dir, f"wind_{tag}.png"),
        )
        icing_fp = plot_icing_profile(
            prof, points, fp, sigmets, dep_code, arr_code, float(cruise_fl), dep_dt, arr_dt, model,
            os.path.join(output_dir, f"icing_{tag}.png"),
        )
        turb_fp = plot_turbulence_profile(
            prof, turb, points, fp, sigmets, dep_code, arr_code, float(cruise_fl), dep_dt, arr_dt, model,
            os.path.join(output_dir, f"turb_{tag}.png"),
        )
        conv_fp = plot_convection_map(
            conv, waypoints, sigmets, dep_code, arr_code, dep_dt, arr_dt, model,
            os.path.join(output_dir, f"conv_{tag}.png"),
            base_dir=base_dir,
        )

    wc_avg = sampled["wc_avg"]
    if not math.isfinite(wc_avg):
        wc_txt = "н/д"
    elif round(wc_avg) == 0:
        wc_txt = "0 уз."
    else:
        wc_txt = f"{wc_avg:+.0f} уз. ({'попутный' if wc_avg > 0 else 'встречный'})"
    max_cape = float(np.nanmax(conv["cape"])) if np.any(np.isfinite(conv["cape"])) else float("nan")
    cape_text = f"{max_cape:.0f} Дж/кг" if math.isfinite(max_cape) else "н/д"
    hits_sig = sum(1 for s in sigmets if s.get("hits_route"))
    summary_parts = [
        f"📏 Дистанция: {total_dist_nm:.0f} NM",
        f"💨 Средний ветер вдоль маршрута: {wc_txt}",
        "",
        f"🧊 Обледенение (выс./умер.): {len(sampled['ice_high'])}/{len(sampled['ice_mod'])}",
        f"🌬 Турбулентность (сил./умер.): {len(sampled['turb_sev'])}/{len(sampled['turb_mod'])}",
        f"⛈ CAPE макс.: {cape_text}",
        f"ISIGMET на маршруте: {hits_sig if sig_result is not None else 'н/д'}",
        "",
        "Ветер и высотная погода — на время пролёта точек. ISIGMET — текущие бюллетени.",
        "Источники: Open-Meteo.com, AviationWeather.gov.",
        *quality,
    ]

    return {
        "files": [wind_fp, icing_fp, turb_fp, conv_fp],
        "dep_code": dep_code,
        "arr_code": arr_code,
        "cruise_fl": int(cruise_fl),
        "summary": "\n".join(summary_parts),
        "arr_utc": arr_dt.strftime("%Y-%m-%dT%H:%MZ"),
        "dep_utc": dep_dt.strftime("%Y-%m-%dT%H:%MZ"),
        "estimated_arrival": scheduled_arr is None,
        "eta_minutes": eta.tolist(),
        "wind_check_csv": wind_check_csv(prof,points,fp,model,dep_dt),
        "wind_check_filename": f"wind_check_{tag}.csv",
    }
def plot_saved_route_map(
    dep_icao: str, arr_icao: str, points: list[tuple[str,float,float]], *,
    cruise_fl: int | None = None, duration_min: int | None = None,
    missing: list[str] | None = None,
) -> tuple[bytes,float]:
    """Offline preview of the same ordered coordinates passed to weather."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    import route_map

    if len(points)<2: raise ValueError("Недостаточно точек для карты.")
    distances=[0.]
    for p,q in zip(points,points[1:]):
        distances.append(distances[-1]+haversine_nm(p[1],p[2],q[1],q[2]))
    total_nm=distances[-1]
    # Dense approaches are shown at a different scale, but with all vertices.
    closeups=len(points)>=18 and total_nm>180
    fig=Figure(figsize=(12,9 if closeups else 6.7),dpi=150,facecolor="white")
    FigureCanvasAgg(fig)
    ax=fig.add_axes([.09,.39 if closeups else .13,.84,.48 if closeups else .72])
    def draw(ax, pts, title, *, overview=False):
        lat=np.array([p[1] for p in pts]); lon=np.array([p[2] for p in pts])
        width=max(.25,float(np.ptp(lon))); height=max(.2,float(np.ptp(lat)))
        ax.set_xlim(lon.min()-width*.14,lon.max()+width*.14)
        ax.set_ylim(lat.min()-height*.23,lat.max()+height*.23)
        ax.set_aspect(1/max(.2,math.cos(math.radians(float(lat.mean())))))
        ax.set_facecolor("#f8fafc")
        route_map._draw_local_geojson(ax, BASE_DIR)
        ax.grid(True,linestyle=":",color="#cbd5e1",linewidth=.7)
        if overview:
            ax.plot([lon[0],lon[-1]],[lat[0],lat[-1]],ls="--",lw=1,color="#94a3b8",zorder=2)
        ax.plot(lon,lat,color="#0f172a",lw=2,zorder=3)
        ax.scatter(lon,lat,s=19,color="#2563eb",edgecolor="white",linewidth=.55,zorder=4)
        for k,code,col in ((0,dep_icao,"#16a34a"),(-1,arr_icao,"#dc2626")):
            if pts[k][0]==code:
                ax.scatter(lon[k],lat[k],s=75,marker="s",color=col,edgecolor="white",linewidth=.9,zorder=5)
        ax.set_title(title,fontsize=11,fontweight="semibold",pad=8)
        ax.tick_params(labelsize=8,colors="#64748b")
        ax.set_xlabel("Долгота",fontsize=8.5,color="#475569")
        ax.set_ylabel("Широта",fontsize=8.5,color="#475569")
        # Choose labels by screen-space separation. Every waypoint remains a dot.
        fig.canvas.draw()
        pixels=ax.transData.transform(np.column_stack([lon,lat]))
        selected=[0,len(pts)-1] if len(pts)>1 else [0]
        for j in range(1,len(pts)-1):
            if all(np.linalg.norm(pixels[j]-pixels[k])>=95 for k in selected):
                selected.append(j)
        for n,j in enumerate(sorted(set(selected))):
            offset=(5,9 if n%2==0 else -13)
            ax.annotate(pts[j][0],(lon[j],lat[j]),xytext=offset,textcoords="offset points",
                        fontsize=8,color="#0f172a",ha="left",va="bottom" if offset[1]>0 else "top",
                        bbox=dict(boxstyle="round,pad=.15",facecolor="white",edgecolor="#cbd5e1",alpha=.92),
                        zorder=6)
    draw(ax,points,"Полный маршрут",overview=True)
    if closeups:
        cut=max(2,min(len(points),int(np.searchsorted(distances,min(130,total_nm*.25),side="right"))+1))
        start=max(0,min(len(points)-2,int(np.searchsorted(distances,total_nm-min(230,total_nm*.35)))-1))
        draw(fig.add_axes([.07,.08,.42,.25]),points[:cut],"Начальный участок")
        draw(fig.add_axes([.54,.08,.42,.25]),points[start:],"Конечный участок")
    title=f"{dep_icao} → {arr_icao} | {total_nm:.0f} NM | {len(points)} точек"
    fig.text(.5,.965,title,ha="center",va="top",fontsize=17,fontweight="bold",color="#0f172a")
    fig.text(.5,.92,"Все точки показаны, подписи разрежены. Пунктир — прямая между аэропортами.",
             ha="center",fontsize=9.6,color="#475569")
    if missing:
        fig.text(.5,.012,"Без координат: "+", ".join(missing[:12]),ha="center",fontsize=8,color="#b91c1c")
    buf=io.BytesIO()
    fig.savefig(buf,format="png",dpi=150)
    return buf.getvalue(),total_nm
