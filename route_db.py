from __future__ import annotations

import json
import logging
import math
import os
import shutil
import tempfile
import threading
from datetime import datetime, timezone
from typing import Any

_LOCK = threading.Lock()
DEFAULT_DB_PATH = os.path.join(os.getenv("DATA_DIR") or os.path.dirname(os.path.abspath(__file__)), "routes_db.json")
logger = logging.getLogger("wx_bot.route_db")


def _validate_coord(lat: Any, lon: Any) -> tuple[float, float] | None:
    try:
        la = float(lat)
        lo = float(lon)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(la) and math.isfinite(lo)):
        return None
    if not (-90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0):
        return None
    return la, lo


def _backup_corrupt_file(db_path: str) -> str | None:
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_path = f"{db_path}.corrupt.{stamp}"
        shutil.copy2(db_path, backup_path)
        return backup_path
    except OSError:
        return None


def _load_all(db_path: str = DEFAULT_DB_PATH, *, strict: bool = False) -> dict[str, dict[str, Any]]:
    if not os.path.exists(db_path):
        return {}
    try:
        with open(db_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("Корневой элемент routes_db.json должен быть JSON-объектом.")
        return data
    except (json.JSONDecodeError, ValueError) as exc:
        backup = _backup_corrupt_file(db_path)
        logger.error("Повреждён файл %s (%s). Резервная копия: %s", db_path, exc, backup or "не создана")
        if strict:
            raise RuntimeError(
                f"Файл базы маршрутов {os.path.basename(db_path)} повреждён ({exc}). "
                f"Запись остановлена, чтобы не затереть данные."
                + (f" Бэкап: {os.path.basename(backup)}" if backup else "")
            ) from exc
        return {}
    except OSError as exc:
        logger.error("Ошибка чтения %s: %s", db_path, exc)
        if strict:
            raise
        return {}


def _save_all(data: dict[str, dict[str, Any]], db_path: str = DEFAULT_DB_PATH) -> None:
    abs_path = os.path.abspath(db_path)
    target_dir = os.path.dirname(abs_path)
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=target_dir, prefix=".routes_db_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def make_route_key(dep_icao: str, arr_icao: str) -> str:
    return f"{dep_icao.strip().upper()}_{arr_icao.strip().upper()}"


def save_route(
    dep_icao: str,
    arr_icao: str,
    route_str: str,
    cruise_fl: int | None = None,
    duration_min: int | None = None,
    route_points: list[tuple[str, float, float]] | list[list[Any]] | None = None,
    speed_constraints_kt: dict[str, float] | None = None,
    alt_constraints_ft: dict[str, list[float | None] | tuple[float | None, float | None]] | None = None,
    db_path: str = DEFAULT_DB_PATH,
    *, last_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Сохраняет или обновляет маршрут в JSON-базе routes_db.json."""
    dep = dep_icao.strip().upper()
    arr = arr_icao.strip().upper()
    if not dep or not arr or dep == arr:
        raise ValueError(f"Некорректная пара ICAO: {dep!r} -> {arr!r}")
    key = make_route_key(dep, arr)

    normalized_points: list[list[Any]] = []
    if route_points:
        for pt in route_points:
            if not isinstance(pt, (list, tuple)) or len(pt) < 3:
                continue
            ident = str(pt[0]).strip().upper()
            coord = _validate_coord(pt[1], pt[2])
            if ident and coord is not None:
                normalized_points.append([ident, coord[0], coord[1]])

    normalized_spd: dict[str, float] = {}
    for k, v in (speed_constraints_kt or {}).items():
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        ident = str(k).strip().upper()
        if ident and math.isfinite(fv) and fv > 0.0:
            normalized_spd[ident] = fv

    normalized_alt: dict[str, list[float | None]] = {}
    for k, v in (alt_constraints_ft or {}).items():
        if not isinstance(v, (list, tuple)) or len(v) != 2:
            continue
        ident = str(k).strip().upper()
        if not ident:
            continue
        try:
            lo = float(v[0]) if v[0] is not None else None
            hi = float(v[1]) if v[1] is not None else None
        except (TypeError, ValueError):
            continue
        if (lo is not None and not math.isfinite(lo)) or (hi is not None and not math.isfinite(hi)):
            continue
        normalized_alt[ident] = [lo, hi]

    norm_fl: int | None = None
    if cruise_fl is not None:
        fl_int = int(cruise_fl)
        if 30 <= fl_int <= 550:
            norm_fl = fl_int

    norm_dur: int | None = None
    if duration_min is not None:
        dur_int = int(duration_min)
        if dur_int > 0:
            norm_dur = dur_int

    clean_route_str = " ".join((route_str or "").strip().upper().split())

    with _LOCK:
        data = _load_all(db_path, strict=True)
        if key not in data and len(data) >= 200:
            raise ValueError("Достигнут лимит 200 сохранённых маршрутов. Удали ненужный через /delroute.")
        if len(normalized_points) > 350:
            raise ValueError("Слишком много точек: максимум 350 на маршрут.")
        old_raw = data.get(key)
        old = old_raw if isinstance(old_raw, dict) else {}

        if clean_route_str and clean_route_str != old.get("route_str"):
            old = {}
        record: dict[str, Any] = {
            "dep_icao": dep,
            "arr_icao": arr,
            "route_str": clean_route_str or str(old.get("route_str") or ""),
            "cruise_fl": norm_fl if norm_fl is not None else int(old.get("cruise_fl") or 320),
            "duration_min": norm_dur if norm_dur is not None or last_plan is not None else old.get("duration_min"),
            "route_points": normalized_points if route_points is not None else (old.get("route_points") or []),
            "speed_constraints_kt": normalized_spd if speed_constraints_kt is not None else (old.get("speed_constraints_kt") or {}),
            "alt_constraints_ft": normalized_alt if alt_constraints_ft is not None else (old.get("alt_constraints_ft") or {}),
            "last_plan": last_plan if last_plan is not None else old.get("last_plan"),
            "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
        }
        if not record["route_str"]:
            raise ValueError(f"Пустая строка маршрута для {dep} -> {arr}.")
        tokens=record["route_str"].split()
        if len(tokens)<2 or tokens[0]!=dep or tokens[-1]!=arr:
            raise ValueError("Маршрут должен начинаться и заканчиваться заявленными аэропортами.")
        data[key] = record
        _save_all(data, db_path)

    return record


def get_route(dep_icao: str, arr_icao: str, db_path: str = DEFAULT_DB_PATH) -> dict[str, Any] | None:
    key = make_route_key(dep_icao, arr_icao)
    with _LOCK:
        data = _load_all(db_path, strict=False)
        rec = data.get(key)
        return dict(rec) if isinstance(rec, dict) else None


def delete_route(dep_icao: str, arr_icao: str, db_path: str = DEFAULT_DB_PATH) -> bool:
    """Удаляет маршрут по паре ICAO из routes_db.json. Возвращает True, если запись была."""
    key = make_route_key(dep_icao, arr_icao)
    with _LOCK:
        data = _load_all(db_path, strict=True)
        if key not in data:
            return False
        del data[key]
        _save_all(data, db_path)
        return True


def list_routes(db_path: str = DEFAULT_DB_PATH) -> list[dict[str, Any]]:
    with _LOCK:
        data = _load_all(db_path, strict=False)
        return [dict(data[k]) for k in sorted(data.keys()) if isinstance(data[k], dict)]


def to_tuple_points(record: dict[str, Any] | None) -> list[tuple[str, float, float]] | None:
    if not record:
        return None
    pts = record.get("route_points") or []
    out: list[tuple[str, float, float]] = []
    for p in pts:
        if not isinstance(p, (list, tuple)) or len(p) < 3:
            continue
        ident = str(p[0]).strip().upper()
        coord = _validate_coord(p[1], p[2])
        if ident and coord is not None:
            out.append((ident, coord[0], coord[1]))
    return out or None


def to_alt_constraints(record: dict[str, Any] | None) -> dict[str, tuple[float | None, float | None]]:
    if not record:
        return {}
    raw = record.get("alt_constraints_ft") or {}
    out: dict[str, tuple[float | None, float | None]] = {}
    for k, v in raw.items():
        if not isinstance(v, (list, tuple)) or len(v) != 2:
            continue
        ident = str(k).strip().upper()
        if not ident:
            continue
        try:
            lo = float(v[0]) if v[0] is not None else None
            hi = float(v[1]) if v[1] is not None else None
        except (TypeError, ValueError):
            continue
        if (lo is not None and not math.isfinite(lo)) or (hi is not None and not math.isfinite(hi)):
            continue
        out[ident] = (lo, hi)
    return out