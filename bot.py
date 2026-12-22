from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import re
import time
import tempfile
import shutil
import secrets
import threading
import traceback
import hashlib
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    ApplicationHandlerStop,
    filters,
)

load_dotenv()

import route_db
import wx_core
import abuse_guard
import ofp_text
import portal_ofp
import portal_sessions

try:
    import route_map
except Exception:
    route_map = None

try:
    import ocr_parser
except Exception:
    ocr_parser = None

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or ""
MODEL = os.getenv("WX_MODEL", wx_core.MODEL)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CUSTOM_POINTS_CSV = os.path.join(os.getenv("DATA_DIR") or BASE_DIR, "custom_points.csv")
USER_STATE_TTL_SEC = 24 * 3600
MEDIA_GROUP_DEBOUNCE_SEC = 7.0
ROUTES_PER_PAGE = 10

_allowed_raw = (os.getenv("ALLOWED_USERS") or os.getenv("ALLOWED_USER_IDS") or "").strip()
ALLOW_PUBLIC = os.getenv("ALLOW_PUBLIC", "").lower() in {"1","true","yes"}
ALLOWED_USERS: set[int] = {
    int(x.strip()) for x in _allowed_raw.split(",") if x.strip().isdigit()
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("wx_bot")
logging.getLogger("httpx").setLevel(logging.WARNING)
WEATHER_JOBS: dict[int, asyncio.Task] = {}
WEATHER_LIMIT = asyncio.Semaphore(1)
MAX_WEATHER_JOBS = 5
OCR_LIMIT = asyncio.Semaphore(1)
MAX_PHOTO_USERS = 3
MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_IMAGE_PIXELS = 24_000_000
PHOTO_STATES: dict[int, dict[str, Any]] = {}
FLOOD_GATE = abuse_guard.FloodGate()
BOT_VERSION = "2026.12-portal4"
CUSTOM_LOCK = threading.Lock()
# In-memory, bounded, per-user diagnostic exports. No extra meteo requests.
WIND_REPORTS: dict[tuple[int,str],tuple[float,str,bytes]] = {}
WIND_REPORT_TTL_SEC = 3600
WIND_REPORT_LIMIT = 32


def _remember_wind_report(user_id: int, filename: str, content: bytes) -> str:
    now=time.monotonic()
    for key,entry in list(WIND_REPORTS.items()):
        if now-entry[0]>WIND_REPORT_TTL_SEC:
            del WIND_REPORTS[key]
    while len(WIND_REPORTS)>=WIND_REPORT_LIMIT:
        del WIND_REPORTS[next(iter(WIND_REPORTS))]
    token=secrets.token_urlsafe(9)
    WIND_REPORTS[(user_id,token)]=(now,filename,content)
    return token


USER_SESSIONS: dict[int, dict[str, Any]] = {}
PENDING_ROUTE_CONFIRM: dict[int, dict[str, Any]] = {}
MEDIA_GROUPS: dict[str, dict[str, Any]] = {}

ICAO_RE = re.compile(r"^[A-Z]{4}$")
AIRWAY_RE = re.compile(r"^[A-Z]{1,2}\d{1,4}$")
COORD_LINE_RE = re.compile(
    r"^\s*([A-Za-z0-9]{2,6})\s*[,;\s]\s*(-?\d+(?:\.\d+)?)\s*[,;\s]\s*(-?\d+(?:\.\d+)?)\s*$"
)
ISO_UTC_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})")
DATE_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
DATE_DMY_RE = re.compile(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})$")
DATE_DM_RE = re.compile(r"^(\d{1,2})[./-](\d{1,2})$")
TIME_SEP_RE = re.compile(r"^(\d{1,2})[:.](\d{2})[Zz]?$")
TIME_COMPACT_Z_RE = re.compile(r"^(\d{3,4})[Zz]$")
TIME_4D_RE = re.compile(r"^(\d{4})$")
DIGITS_3D_RE = re.compile(r"^(\d{3})$")
FL_PREFIX_RE = re.compile(r"^(?:FL|F|Э|ФЛ)(\d{2,3})$", re.IGNORECASE)

_RU_WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
_NON_POINT_IDENTS = {"SID", "STAR", "FIR", "DCT", "RNP", "FL", "UTC", "NM", "KT"}


def _is_allowed(user_id: int | None) -> bool:
    return user_id is not None and (ALLOW_PUBLIC or user_id in ALLOWED_USERS)


def _quota_path():
    return os.path.join(os.getenv("DATA_DIR") or BASE_DIR, "abuse_limits.sqlite3")


async def _allow_expensive(update: Update, kind: str) -> bool:
    try:
        delay = await asyncio.to_thread(abuse_guard.job_quota, _quota_path(), update.effective_user.id, kind)
    except Exception:
        logger.exception("Не удалось проверить лимиты")
        if FLOOD_GATE.allow_warning(update.effective_user.id):
            await update.effective_message.reply_text("Сервис временно недоступен. Попробуй позже.")
        return False
    if delay:
        mins = max(1, (delay + 59) // 60)
        what = "прогнозов" if kind == "forecast" else "загрузок маршрута"
        if FLOOD_GATE.allow_warning(update.effective_user.id):
            await update.effective_message.reply_text(f"Лимит {what}. Повтори запрос примерно через {mins} мин.")
        return False
    return True


async def _anti_flood(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if not user or user.is_bot or not chat or chat.type != "private" or not _is_allowed(user.id):
        raise ApplicationHandlerStop
    allowed, warn = FLOOD_GATE.allow(user.id)
    if allowed:
        return
    if warn:
        text = "Слишком много сообщений. Сделай паузу примерно на минуту."
        try:
            if update.callback_query:
                await update.callback_query.answer(text)
            elif update.effective_message:
                await update.effective_message.reply_text(text)
        except Exception:
            pass
    raise ApplicationHandlerStop


def _user_db_path(user_id: int) -> str:
    # Keep the existing owner's database; new public users cannot read or
    # change it, or one another's routes.
    if user_id in ALLOWED_USERS:
        return route_db.DEFAULT_DB_PATH
    return os.path.join(os.getenv("DATA_DIR") or BASE_DIR,"user_routes",str(int(user_id)),"routes_db.json")


def _user_custom_path(user_id: int) -> str:
    if user_id in ALLOWED_USERS:
        return CUSTOM_POINTS_CSV
    return os.path.join(os.getenv("DATA_DIR") or BASE_DIR,"user_routes",str(int(user_id)),"custom_points.csv")


def _user_point_db(user_id: int):
    return wx_core.load_point_db(BASE_DIR,custom_csv_path=_user_custom_path(user_id))


def _get_pending(user_id: int):
    pending=PENDING_ROUTE_CONFIRM.get(user_id)
    if pending and time.time()-pending.get("created_ts",0)>USER_STATE_TTL_SEC:
        PENDING_ROUTE_CONFIRM.pop(user_id,None)
        return None
    return pending


def _get_session(user_id: int) -> dict[str, Any] | None:
    s = USER_SESSIONS.get(user_id)
    if not s:
        return None
    if time.time() - s.get("updated_ts", 0) > USER_STATE_TTL_SEC:
        USER_SESSIONS.pop(user_id, None)
        return None
    return s


def _set_session(user_id: int, data: dict[str, Any]) -> None:
    now=time.time()
    for uid,old in list(USER_SESSIONS.items()):
        if now-old.get("updated_ts",0)>USER_STATE_TTL_SEC:
            USER_SESSIONS.pop(uid,None)
    if user_id not in USER_SESSIONS and len(USER_SESSIONS)>=500:
        USER_SESSIONS.pop(min(USER_SESSIONS,key=lambda uid:USER_SESSIONS[uid].get("updated_ts",0)),None)
    data["updated_ts"] = now
    USER_SESSIONS[user_id] = data


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


def _parse_iso_date(val: Any) -> date | None:
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    if isinstance(val, datetime):
        return val.date()
    if not val:
        return None
    s = str(val).strip()
    m = DATE_ISO_RE.fullmatch(s)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _extract_datetime_from_iso(text: str | None) -> tuple[date | None, tuple[int, int] | None]:
    if not text:
        return None, None
    m = ISO_UTC_RE.search(text)
    if not m:
        return None, None
    try:
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        d = None
    hh, mm = int(m.group(4)), int(m.group(5))
    hm = (hh, mm) if (0 <= hh <= 23 and 0 <= mm <= 59) else None
    return d, hm


def _fmt_date_ru(d: date | None) -> str:
    if d is None:
        return "авто (по времени)"
    return d.strftime("%d.%m.%Y")


def _fmt_duration(minutes: int | float | None) -> str:
    if not minutes:
        return "?"
    total = max(1, int(round(float(minutes))))
    h, rm = divmod(total, 60)
    if h == 0:
        return f"{rm} мин"
    if rm == 0:
        return f"{h} ч"
    return f"{h} ч {rm:02d} мин"


def _fmt_duration_short(minutes: int | float | None) -> str:
    if not minutes:
        return "?"
    total = max(1, int(round(float(minutes))))
    h, rm = divmod(total, 60)
    return f"{h}:{rm:02d}" if h else f"{rm}м"


def _build_dep_arr_utc(
    hh: int,
    mm: int,
    dep_date: date | None = None,
    duration_min: int | None = None,
    base_dist_nm: float | None = None,
) -> tuple[str, str | None]:
    now = datetime.now(timezone.utc)
    if dep_date is not None:
        dep_dt = datetime(dep_date.year, dep_date.month, dep_date.day, hh, mm, tzinfo=timezone.utc)
    else:
        dep_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dep_dt < now - timedelta(hours=6):
            dep_dt += timedelta(days=1)

    if duration_min is None:
        if base_dist_nm and base_dist_nm > 10:
            duration_min = max(40, int(round((base_dist_nm / 420.0) * 60.0)) + 25)
        else:
            return dep_dt.strftime("%Y-%m-%dT%H:%MZ"), None

    arr_dt = dep_dt + timedelta(minutes=int(duration_min))
    return dep_dt.strftime("%Y-%m-%dT%H:%MZ"), arr_dt.strftime("%Y-%m-%dT%H:%MZ")


def _parse_date_token(tok: str, ref_date: date | None = None) -> date | None:
    ref = ref_date or _today_utc()
    low = tok.strip().lower()
    if low in {"сегодня", "today"}:
        return ref
    if low in {"завтра", "tomorrow"}:
        return ref + timedelta(days=1)
    if low in {"послезавтра"}:
        return ref + timedelta(days=2)

    m = DATE_ISO_RE.fullmatch(tok)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None

    m = DATE_DMY_RE.fullmatch(tok)
    if m:
        dd, mm, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if yy < 100:
            yy += 2000
        try:
            return date(yy, mm, dd)
        except ValueError:
            return None

    m = DATE_DM_RE.fullmatch(tok)
    if m:
        dd, mm = int(m.group(1)), int(m.group(2))
        if 1 <= mm <= 12 and 1 <= dd <= 31:
            try:
                cand = date(ref.year, mm, dd)
            except ValueError:
                return None
            if cand < ref - timedelta(days=180):
                try:
                    cand = date(ref.year + 1, mm, dd)
                except ValueError:
                    return None
            return cand
    return None


def _parse_time_token(tok: str) -> tuple[int, int] | None:
    s = tok.strip()
    m = TIME_SEP_RE.fullmatch(s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        return (hh, mm) if (0 <= hh <= 23 and 0 <= mm <= 59) else None

    m = TIME_COMPACT_Z_RE.fullmatch(s)
    if m:
        digits = m.group(1).zfill(4)
        hh, mm = int(digits[:2]), int(digits[2:])
        return (hh, mm) if (0 <= hh <= 23 and 0 <= mm <= 59) else None

    m = TIME_4D_RE.fullmatch(s)
    if m:
        digits = m.group(1)
        hh, mm = int(digits[:2]), int(digits[2:])
        return (hh, mm) if (0 <= hh <= 23 and 0 <= mm <= 59) else None

    m = DIGITS_3D_RE.fullmatch(s)
    if m:
        val = int(m.group(1))
        if val >= 500:
            hh, mm = int(m.group(1)[0]), int(m.group(1)[1:])
            return (hh, mm) if (0 <= hh <= 23 and 0 <= mm <= 59) else None
    return None


def _parse_fl_token(tok: str) -> int | None:
    s = tok.strip()
    m = FL_PREFIX_RE.fullmatch(s)
    if m:
        val = int(m.group(1))
        return val if 30 <= val <= 380 else None
    m = DIGITS_3D_RE.fullmatch(s)
    if m:
        val = int(m.group(1))
        if 50 <= val <= 380:
            return val
    return None


def _normalize_param_text(text: str) -> list[str]:
    cleaned = text.strip()
    cleaned = re.sub(r"\b(?:эшелон|эш\.?|фл|fl|f)\s+(\d{2,3})\b", r"FL\1", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(\d{1,2})\s+(\d{2})[Zz]\b", r"\1\2Z", cleaned)
    return [t.strip(",;") for t in cleaned.split() if t.strip(",;")]


def _parse_flight_params(text: str | None, *, strict: bool = True) -> dict[str, Any] | None:
    if not text:
        return None
    tokens = _normalize_param_text(text)
    if not tokens:
        return None

    dep_icao: str | None = None
    arr_icao: str | None = None
    idx = 0
    if len(tokens) >= 2 and ICAO_RE.fullmatch(tokens[0].upper()) and ICAO_RE.fullmatch(tokens[1].upper()):
        if tokens[0].upper() != tokens[1].upper():
            dep_icao = tokens[0].upper()
            arr_icao = tokens[1].upper()
            idx = 2

    dep_date: date | None = None
    dep_hm: tuple[int, int] | None = None
    cruise_fl: int | None = None
    unknown: list[str] = []

    for tok in tokens[idx:]:
        d = _parse_date_token(tok)
        if d is not None:
            if dep_date is None:
                dep_date = d
                continue
            if strict:
                return None

        fl = _parse_fl_token(tok)
        if fl is not None:
            if cruise_fl is None:
                cruise_fl = fl
                continue
            if strict:
                return None

        hm = _parse_time_token(tok)
        if hm is not None:
            if dep_hm is None:
                dep_hm = hm
                continue
            if strict:
                return None

        unknown.append(tok)

    if strict and unknown:
        return None
    if dep_icao is None and dep_date is None and dep_hm is None and cruise_fl is None:
        return None

    return {
        "dep_icao": dep_icao,
        "arr_icao": arr_icao,
        "dep_date": dep_date,
        "dep_hm": dep_hm,
        "cruise_fl": cruise_fl,
    }


def _confirmation_params(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    direct=_parse_flight_params(text,strict=True)
    if direct and not direct.get("dep_icao"):
        return direct
    # Backwards compatibility: explicitly supplied departure and arrival.
    clocks=list(re.finditer(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)",text))
    if len(clocks)==2:
        first,second=clocks
        if all(int(m[1])<24 and int(m[2])<60 for m in clocks):
            rest=text[:second.start()]+text[second.end():]
            parsed=_parse_flight_params(rest,strict=True)
            if parsed and not parsed.get("dep_icao"):
                dur=(int(second[1])*60+int(second[2])-int(first[1])*60-int(first[2]))%1440
                if 0<dur<=1200:
                    parsed["explicit_duration"]=dur
                    return parsed
    return None


def _merge_route_params(previous: str | None, incoming: str | None) -> str | None:
    """Combine valid caption/text parameters without losing separately supplied fields."""
    new = _confirmation_params(incoming)
    if not new:
        return previous
    merged = dict(_confirmation_params(previous) or {})
    if new.get("dep_hm") and not new.get("explicit_duration"):
        merged.pop("explicit_duration", None)
    merged.update({k: v for k, v in new.items() if v is not None})
    parts = []
    if merged.get("dep_date"):
        parts.append(merged["dep_date"].isoformat())
    if merged.get("dep_hm"):
        h, m = merged["dep_hm"]
        parts.append(f"{h:02d}:{m:02d}")
        if merged.get("explicit_duration"):
            ah, am = divmod((h * 60 + m + merged["explicit_duration"]) % 1440, 60)
            parts.append(f"{ah:02d}:{am:02d}")
    if merged.get("cruise_fl"):
        parts.append(f"FL{merged['cruise_fl']}")
    return " ".join(parts)


def _route_param_status(text: str | None, default_fl: int | None = None) -> str:
    params = _confirmation_params(text) or {}
    hm = params.get("dep_hm")
    fl = params.get("cruise_fl") or default_fl
    if hm:
        d = params.get("dep_date") or _today_utc()
        departure = f"{d:%d.%m.%Y}, {hm[0]:02d}:{hm[1]:02d} UTC"
    else:
        departure = "не задан"
    level = f"FL{fl}" if fl else "не задан"
    if fl and not params.get("cruise_fl"):
        level += " (по умолчанию)"
    return f"Вылет: {departure}\nЭшелон: {level}"


def _pending_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✓ Маршрут верный",callback_data=f"confirm:{token}"),
        InlineKeyboardButton("✗ Не верный",callback_data=f"reject:{token}")
    ]])


def _append_custom_points(points: list[tuple[str, float, float]], user_id: int) -> None:
    csv_path=_user_custom_path(user_id)
    os.makedirs(os.path.dirname(csv_path),exist_ok=True)
    with CUSTOM_LOCK:
        existing: dict[str, tuple[float, float]] = {}
        if os.path.exists(csv_path):
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    ident = (row.get("ident") or "").strip().upper()
                    try:
                        existing[ident] = (float(row["lat"]), float(row["lon"]))
                    except (KeyError, TypeError, ValueError):
                        continue

        for ident, lat, lon in points:
            existing[ident.strip().upper()] = (float(lat), float(lon))
        if len(existing) > 10000:
            raise ValueError("Лимит 10 000 пользовательских точек.")

        tmp_path = f"{csv_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["ident", "lat", "lon"])
            for ident, (lat, lon) in sorted(existing.items()):
                writer.writerow([ident, f"{lat:.6f}", f"{lon:.6f}"])
        os.replace(tmp_path, csv_path)


def _merge_route_points(
    base_points: list[tuple[str, float, float]] | None,
    new_points: list[tuple[str, float, float]],
) -> list[tuple[str, float, float]]:
    merged: list[tuple[str, float, float]] = list(base_points or [])
    index_by_ident = {ident.upper(): i for i, (ident, _, _) in enumerate(merged)}
    for ident, lat, lon in new_points:
        key = ident.upper()
        if key in index_by_ident:
            merged[index_by_ident[key]] = (key, lat, lon)
        else:
            index_by_ident[key] = len(merged)
            merged.append((key, lat, lon))
    return merged


def _parse_coords_block(text: str) -> list[tuple[str, float, float]]:
    pts: list[tuple[str, float, float]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = COORD_LINE_RE.match(line)
        if m:
            ident, lat, lon = m.group(1).upper(), float(m.group(2)), float(m.group(3))
            if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                pts.append((ident, lat, lon))
    return pts


def _dmm_to_dec(deg_s: str, min_s: str, hemi: str) -> float | None:
    try:
        deg = float(deg_s)
        minutes = float(str(min_s).replace(",", "."))
    except ValueError:
        return None
    val = deg + minutes / 60.0
    if hemi.upper() in ("S", "W"):
        val = -val
    return val


def _parse_coord_sequence(text: str) -> list[tuple[str, float, float]]:
    """Извлекает все тройки IDENT LAT LON в порядке появления в тексте."""
    found: list[tuple[int, str, float, float]] = []

    pat_dms = re.compile(
        r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]{1,5})\s+"
        r"([NS])\s*(\d{1,2})\s*[°º]\s*(\d{1,2}(?:[.,]\d+)?)\s*['′]?\s+"
        r"([EW])\s*(\d{1,3})\s*[°º]\s*(\d{1,2}(?:[.,]\d+)?)\s*['′]?"
    )
    for m in pat_dms.finditer(text):
        ident = m.group(1).upper()
        if ident in _NON_POINT_IDENTS:
            continue
        lat = _dmm_to_dec(m.group(3), m.group(4), m.group(2))
        lon = _dmm_to_dec(m.group(6), m.group(7), m.group(5))
        if lat is not None and lon is not None and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            found.append((m.start(), ident, lat, lon))

    pat_compact = re.compile(
        r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]{1,5})\s+"
        r"(\d{2})(\d{2}(?:\.\d+)?)([NS])\s+"
        r"(\d{3})(\d{2}(?:\.\d+)?)([EW])"
    )
    for m in pat_compact.finditer(text):
        ident = m.group(1).upper()
        if ident in _NON_POINT_IDENTS:
            continue
        lat = _dmm_to_dec(m.group(2), m.group(3), m.group(4))
        lon = _dmm_to_dec(m.group(5), m.group(6), m.group(7))
        if lat is not None and lon is not None and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            found.append((m.start(), ident, lat, lon))

    pat_dec = re.compile(
        r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]{1,5})[,;\s]+"
        r"(-?\d{1,3}(?:\.\d+)?)[,;\s]+"
        r"(-?\d{1,3}(?:\.\d+)?)(?![A-Za-z0-9])"
    )
    used_spans = [(s, s + 60) for s, _, _, _ in found]
    for m in pat_dec.finditer(text):
        ident = m.group(1).upper()
        if ident in _NON_POINT_IDENTS:
            continue
        if any(abs(m.start() - s) < 10 for s, _ in used_spans):
            continue
        try:
            lat = float(m.group(2))
            lon = float(m.group(3))
        except ValueError:
            continue
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            found.append((m.start(), ident, lat, lon))

    found.sort(key=lambda x: x[0])
    return [(ident, lat, lon) for _, ident, lat, lon in found]


def _clean_route_str_for_points(route_str: str) -> str:
    out: list[str] = []
    for t in (route_str or "").split():
        u = t.strip().upper()
        if not u or u == "DCT":
            continue
        if AIRWAY_RE.fullmatch(u):
            continue
        if u in {"SID", "STAR", "RNP", "RNP1", "RNP5", "FIR", "UTC", "NM", "KT"}:
            continue
        if re.fullmatch(r"FL\d{2,3}", u):
            continue
        if re.fullmatch(r"\d+", u):
            continue
        out.append(u)
    return " ".join(out)


def _order_route_points_by_str(
    route_points: list[tuple[str, float, float]] | None,
    route_str: str,
) -> list[tuple[str, float, float]] | None:
    if not route_points:
        return route_points
    by_name = {str(p[0]).strip().upper(): p for p in route_points}
    tokens = [
        t.strip().upper()
        for t in (route_str or "").split()
        if t.strip() and t.strip().upper() != "DCT" and not AIRWAY_RE.fullmatch(t.strip().upper())
    ]
    ordered: list[tuple[str, float, float]] = []
    seen: set[str] = set()
    for tok in tokens:
        if tok in seen:
            continue
        seen.add(tok)
        if tok in by_name:
            ordered.append(by_name[tok])
    return ordered if len(ordered) >= 2 else route_points


def _parse_route_points_from_ocr(parsed: dict[str, Any]) -> list[tuple[str, float, float]] | None:
    raw = parsed.get("route_points") or parsed.get("extracted_points")
    if not raw:
        return None
    out: list[tuple[str, float, float]] = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) >= 3:
            out.append((str(item[0]).strip().upper(), float(item[1]), float(item[2])))
    return out or None


def _date_row_buttons(selected_date: date | None, start_offset: int = 0, count: int = 4) -> list[InlineKeyboardButton]:
    today = _today_utc()
    btns: list[InlineKeyboardButton] = []
    for i in range(start_offset, start_offset + count):
        d = today + timedelta(days=i)
        wd = _RU_WEEKDAYS[d.weekday()]
        mark = "✓ " if selected_date == d else ""
        label = f"{mark}{wd} {d:%d.%m}"
        btns.append(InlineKeyboardButton(label, callback_data=f"dt:{d.isoformat()}"))
    return btns


def _build_route_card_keyboard(
    dep: str,
    arr: str,
    selected_date: date | None,
    cruise_fl: int,
    dep_hm: tuple[int, int] | None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        _date_row_buttons(selected_date, start_offset=0, count=4),
    ]
    fl_presets = [300, 320, 340, 360]
    fl_row = [
        InlineKeyboardButton(
            f"{'✓ ' if int(cruise_fl) == fl else ''}FL{fl}",
            callback_data=f"fl:{fl}",
        )
        for fl in fl_presets
    ]
    rows.append(fl_row)

    if dep_hm is not None:
        hh, mm = dep_hm
        d_txt = selected_date.strftime("%d.%m") if selected_date else "авто"
        rows.append([
            InlineKeyboardButton(
                f"Построить погоду ({d_txt} {hh:02d}:{mm:02d}Z, FL{int(cruise_fl)})",
                callback_data=f"rt:run:{dep}:{arr}",
            )
        ])

    rows.append([
        InlineKeyboardButton("← К маршрутам", callback_data="rt:list:0"),
        InlineKeyboardButton("Удалить", callback_data=f"rt:delask:{dep}:{arr}"),
    ])
    return InlineKeyboardMarkup(rows)


def _build_route_card_caption(
    dep: str,
    arr: str,
    cruise_fl: int,
    duration_min: int | None,
    selected_date: date | None,
    dep_hm: tuple[int, int] | None,
    map_info: dict[str, Any] | None = None,
) -> str:
    lines = [f"{dep} → {arr} | FL{int(cruise_fl)}" + (f" | прошл. длительность ~{_fmt_duration(duration_min)}" if duration_min else "")]
    if map_info:
        lines.append(
            f"Дистанция: {map_info['total_nm']:.0f} NM "
            f"(прямая: {map_info['gc_nm']:.0f} NM, {map_info['extra_nm']:+.0f} NM)"
        )
        lines.append(
            f"Точек: {len(map_info['waypoints'])} "
            f"(GPS: {map_info['gps_count']}, БД: {map_info['db_count']})"
        )
        if map_info.get("missing"):
            lines.append("Не найдены: " + ", ".join(map_info["missing"][:10]))
        if map_info.get("warnings"):
            lines.append("⚠ " + "; ".join(map_info["warnings"][:3]))

    hm_txt = f"{dep_hm[0]:02d}:{dep_hm[1]:02d} UTC" if dep_hm else "не задано"
    lines.append(f"Дата: {_fmt_date_ru(selected_date)} | Время: {hm_txt}")
    lines.append(
        "Отправь время и эшелон (например 16:20 FL350). Прилёт рассчитает модель."
    )
    return "\n".join(lines)[:1024]


def _build_routes_list_message(
    items: list[dict[str, Any]],
    page: int = 0,
    query_filter: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    if query_filter:
        qf = query_filter.upper()
        items = [
            r for r in items
            if qf in r.get("dep_icao", "").upper() or qf in r.get("arr_icao", "").upper()
        ]

    total = len(items)
    if total == 0:
        msg = (
            f"По фильтру «{query_filter.upper()}» маршруты не найдены."
            if query_filter
            else "Твоя база маршрутов пока пуста. Пришли скриншоты маршрута с координатами."
        )
        return msg, InlineKeyboardMarkup([])

    pages = max(1, (total + ROUTES_PER_PAGE - 1) // ROUTES_PER_PAGE)
    page = max(0, min(pages - 1, page))
    chunk = items[page * ROUTES_PER_PAGE : (page + 1) * ROUTES_PER_PAGE]

    rows: list[list[InlineKeyboardButton]] = []
    for r in chunk:
        dep = r["dep_icao"]
        arr = r["arr_icao"]
        fl = r.get("cruise_fl", 320)
        dur = _fmt_duration_short(r.get("duration_min"))
        pts_cnt = len(r.get("route_points") or [])
        btn_text = f"{dep} → {arr} | FL{fl} | {dur} | {pts_cnt} т."
        rows.append([InlineKeyboardButton(btn_text, callback_data=f"rt:open:{dep}:{arr}")])

    if pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀ Назад", callback_data=f"rt:list:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton("Вперёд ▶", callback_data=f"rt:list:{page + 1}"))
        rows.append(nav)

    hdr = f"Твои маршруты ({total}):"
    if query_filter:
        hdr = f"Маршруты по запросу «{query_filter.upper()}» ({total}):"
    text = f"{hdr}\nНажми на маршрут, чтобы открыть карту по GPS-координатам и выбрать дату/время/эшелон."
    return text, InlineKeyboardMarkup(rows)


def _date_picker_keyboard(selected_date: date | None, include_map: bool = False) -> InlineKeyboardMarkup:
    rows = [
        _date_row_buttons(selected_date, start_offset=0, count=4),
        _date_row_buttons(selected_date, start_offset=4, count=3),
    ]
    if include_map:
        rows.append([InlineKeyboardButton("Карта маршрута", callback_data="rmap_cur")])
    return InlineKeyboardMarkup(rows)


def _resolve_points_for_map(
    dep_icao: str,
    arr_icao: str,
    route_str: str,
    route_points: list[tuple[str, float, float]] | None,
    known_db: dict[str, list[tuple[float, float]]] | None = None,
) -> tuple[list[tuple[str, float, float]], list[str]]:
    db=known_db if known_db is not None else wx_core.load_point_db(BASE_DIR)
    route=wx_core.resolve_route(route_str,db,route_points=route_points)
    if route[0]["name"]!=dep_icao or route[-1]["name"]!=arr_icao:
        raise ValueError("Границы сохранённого маршрута не совпадают с аэропортами.")
    return [(p["name"],p["lat"],p["lon"]) for p in route], []


def _locked_saved_map(*args, **kwargs):
    with wx_core._MPL_LOCK:
        return wx_core.plot_saved_route_map(*args,**kwargs)


async def _send_route_map_card(
    target_msg,
    user_id: int,
    dep: str,
    arr: str,
    *,
    preserve_time: bool = False,
) -> None:
    PENDING_ROUTE_CONFIRM.pop(user_id,None)
    rec = await asyncio.to_thread(route_db.get_route, dep, arr, db_path=_user_db_path(user_id))
    if not rec:
        await target_msg.reply_text(f"Маршрут {dep} → {arr} не найден в базе.")
        return

    route_points = route_db.to_tuple_points(rec)
    alt_c = route_db.to_alt_constraints(rec)
    speed_c = rec.get("speed_constraints_kt") or {}
    cruise_fl = int(rec.get("cruise_fl") or 320)
    duration_min = rec.get("duration_min")

    prev_sess = _get_session(user_id)
    selected_date: date | None = _today_utc()
    dep_hm: tuple[int, int] | None = None
    if prev_sess:
        prev_d = _parse_iso_date(prev_sess.get("dep_date"))
        if preserve_time and prev_d is not None:
            selected_date = prev_d
        if preserve_time and (prev_sess.get("dep"), prev_sess.get("arr")) == (dep, arr):
            dep_hm = prev_sess.get("dep_hm")
            if prev_sess.get("cruise_fl"):
                cruise_fl = int(prev_sess["cruise_fl"])

    sess = {
        "dep": dep,
        "arr": arr,
        "route_str": rec["route_str"],
        "cruise_fl": cruise_fl,
        "dep_date": selected_date.isoformat() if selected_date else None,
        "dep_hm": dep_hm,
        "duration_min": duration_min,
        "route_points": route_points,
        "speed_c": speed_c,
        "alt_c": alt_c,
    }
    _set_session(user_id, sess)

    if hasattr(wx_core, "plot_saved_route_map") and route_points:
        try:
            db = await asyncio.to_thread(_user_point_db, user_id)
            pts, missing = _resolve_points_for_map(dep, arr, rec["route_str"], route_points, db)
            if len(pts) >= 2:
                png_bytes, total_nm = await asyncio.to_thread(
                    _locked_saved_map,
                    dep, arr, pts,
                    cruise_fl=cruise_fl,
                    duration_min=duration_min,
                    missing=missing,
                )
                gc_nm = wx_core.haversine_nm(pts[0][1], pts[0][2], pts[-1][1], pts[-1][2])
                extra_nm = total_nm - gc_nm
                saved_idents = {str(p[0]).upper() for p in (route_points or [])}
                gps_count = sum(1 for p in pts if p[0].upper() in saved_idents)
                db_count = len(pts) - gps_count
                info = {
                    "total_nm": total_nm,
                    "gc_nm": gc_nm,
                    "extra_nm": extra_nm,
                    "waypoints": pts,
                    "gps_count": gps_count,
                    "db_count": db_count,
                    "missing": missing,
                    "warnings": [],
                }
                sess["map_meta"] = {
                    "total_nm": total_nm,
                    "gc_nm": gc_nm,
                    "extra_nm": extra_nm,
                    "waypoints_count": len(pts),
                    "gps_count": gps_count,
                    "db_count": db_count,
                    "missing": missing,
                    "warnings": [],
                }
                _set_session(user_id, sess)
                cap = _build_route_card_caption(
                    dep, arr, cruise_fl, duration_min, selected_date, dep_hm, map_info=info
                )
                kb = _build_route_card_keyboard(dep, arr, selected_date, cruise_fl, dep_hm)
                bio = io.BytesIO(png_bytes)
                bio.name = f"{dep}_{arr}_map.png"
                await target_msg.reply_photo(photo=bio, caption=cap, reply_markup=kb)
                return
        except Exception as exc:
            logger.warning("plot_saved_route_map не сработал (%s), откат на route_map", exc)

    await target_msg.reply_text("Не удалось построить карту по сохранённым координатам. Проверь маршрут или загрузи скриншоты заново.")


async def _run_and_send_weather(update: Update, **kwargs) -> None:
    user=update.effective_user
    if not user: return
    running=WEATHER_JOBS.get(user.id)
    if running and not running.done():
        if FLOOD_GATE.allow_warning(user.id):
            await update.effective_message.reply_text("Уже строю прогноз. Дождись результата и повтори запрос.")
        return
    if len(WEATHER_JOBS)>=MAX_WEATHER_JOBS:
        if FLOOD_GATE.allow_warning(user.id):
            await update.effective_message.reply_text("Сейчас много запросов. Попробуй немного позже.")
        return
    if not await _allow_expensive(update, "forecast"):
        return
    async def job():
        try:
            async with WEATHER_LIMIT:
                await _weather_worker(update,**kwargs)
        except Exception:
            logger.exception("Ошибка фонового задания")
            try: await update.effective_message.reply_text("Не удалось завершить расчёт. Попробуй позже.")
            except Exception: pass
        finally:
            WEATHER_JOBS.pop(user.id,None)
    WEATHER_JOBS[user.id]=asyncio.create_task(job())


def _weather_result_caption(res: dict, dep_utc: str, arr_utc: str | None, cruise_fl: int) -> str:
    dep = wx_core.parse_utc(res.get("dep_utc") or dep_utc).astimezone(timezone.utc)
    arrival = res.get("arr_utc") or arr_utc
    arr = wx_core.parse_utc(arrival).astimezone(timezone.utc) if arrival else None
    estimated = res.get("estimated_arrival", True)
    date_line = f"Дата вылета: {dep:%d.%m.%Y} (UTC)"
    if arr and arr.date() != dep.date():
        arrival_text = f"{arr:%d.%m.%Y %H:%M} UTC"
    else:
        arrival_text = f"{arr:%H:%M} UTC" if arr else "н/д"
    approx = "≈ " if estimated and arr else ""
    duration = f"{approx}{wx_core.format_duration_ru(dep, arr)}" if arr else "н/д"
    return (
        f"✈️ {res.get('dep_code', '?')} → {res.get('arr_code', '?')}  |  FL{res.get('cruise_fl', cruise_fl)}\n"
        f"{date_line}\n\n"
        f"🛫 Вылет: {dep:%H:%M} UTC\n"
        f"🛬 Прилёт: {approx}{arrival_text}\n"
        f"⏱ В пути: {duration}\n\n"
        f"{res.get('summary', '')}"
    )[:1024]


async def _weather_worker(
    update: Update,
    *,
    route_str: str,
    cruise_fl: int,
    dep_utc: str,
    arr_utc: str | None,
    route_points: list[tuple[str, float, float]] | None = None,
    speed_c: dict[str, float] | None = None,
    alt_c: dict[str, tuple[float | None, float | None]] | None = None,
    status_msg=None,
) -> None:
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return

    if status_msg is None:
        status_msg = await msg.reply_text("Собираю погоду и черчу графики (обычно 10–30 сек)...")
    else:
        try:
            await status_msg.edit_text("Собираю погоду и черчу графики (обычно 10–30 сек)...")
        except Exception:
            pass

    out_dir = tempfile.mkdtemp(prefix="wx_bot_")
    try:
        res = await asyncio.to_thread(wx_core.run_weather_analysis,route_str=route_str,
            cruise_fl=cruise_fl,dep_utc=dep_utc,arr_utc=arr_utc,route_points=route_points,
            speed_constraints_kt=speed_c,alt_constraints_ft=alt_c,model=MODEL,
            output_dir=out_dir,base_dir=BASE_DIR,custom_csv_path=_user_custom_path(user.id))
    except Exception as exc:
        shutil.rmtree(out_dir,ignore_errors=True)
        logger.exception("Ошибка расчёта погоды")
        await status_msg.edit_text("Не удалось построить графики. " + (
            str(exc) if isinstance(exc, ValueError) or str(exc).startswith("Общий лимит запросов погоды")
            else "Проверь параметры или попробуй позже."
        ))
        return
    files = res.get("files", [])
    dep_code = res.get("dep_code", "?")
    arr_code = res.get("arr_code", "?")
    caption = _weather_result_caption(res, dep_utc, arr_utc, cruise_fl)

    media = []
    opened = []
    try:
        for i, fp in enumerate(files):
            if os.path.exists(fp):
                f = open(fp, "rb")
                opened.append(f)
                media.append(InputMediaPhoto(media=f, caption=caption if i == 0 else None))
        if media:
            await msg.reply_media_group(media=media)
            try:
                sess = _get_session(user.id)
                sel_date = _parse_iso_date(sess.get("dep_date")) if sess else _today_utc()
                kb = _date_picker_keyboard(sel_date, include_map=True)
                if res.get("wind_check_csv"):
                    token=_remember_wind_report(user.id,res["wind_check_filename"],res["wind_check_csv"])
                    kb=InlineKeyboardMarkup([*kb.inline_keyboard,
                        [InlineKeyboardButton("Данные ветра для проверки",callback_data=f"windcsv:{token}")]])
                await status_msg.edit_text(
                    f"Готово: {dep_code} → {arr_code} | FL{res.get('cruise_fl', cruise_fl)}",
                    reply_markup=kb,
                )
            except Exception:
                try:
                    await status_msg.delete()
                except Exception:
                    pass
        else:
            await status_msg.edit_text("Графики не сформировались.")
    finally:
        for f in opened:
            f.close()
        shutil.rmtree(out_dir,ignore_errors=True)


# Portal login is deliberately opt-in and limited to approved employee IDs.
# The public weather functions never get access to these sessions.
PORTAL_ENABLED = os.getenv("PORTAL_ENABLED", "").lower() in {"1", "true", "yes"}
PORTAL_ALLOWED_USERS = {int(x) for x in os.getenv("PORTAL_ALLOWED_USER_IDS", "").split(",") if x.strip().isdigit()}
PORTAL_FLOW: dict[int, dict[str, Any]] = {}
PORTAL_FLOW_TTL = 300
PORTAL_LOCK = asyncio.Semaphore(1)
PORTAL_REFRESH_ENABLED = os.getenv("PORTAL_REFRESH_ENABLED", "true").lower() in {"1", "true", "yes"}
PORTAL_REFRESH_INTERVAL = 15 * 60
PORTAL_REFRESH_DUE: dict[int, float] = {}
PORTAL_REFRESH_BATCH = 3

MENU_LOGIN = "🔐 Войти на портал"
MENU_CONNECT = "🔐 Подключить портал"
MENU_FLIGHT = "🔎 Найти рейс"
MENU_LOGOUT = "🚪 Выйти из портала"
MENU_ROUTES = "📂 Мои маршруты"
MENU_HELP = "❓ Помощь"
MENU_ACTIONS = {MENU_LOGIN, MENU_CONNECT, MENU_FLIGHT, MENU_LOGOUT, MENU_ROUTES, MENU_HELP}


# Self-service employee enrollment via one-time administrator-issued links.
# Never offer third-party credential collection to a random public visitor.
PORTAL_ADMIN_IDS = {int(x) for x in os.getenv("PORTAL_ADMIN_IDS", "").split(",") if x.strip().isdigit()}
if not PORTAL_ADMIN_IDS and len(ALLOWED_USERS) == 1:
    PORTAL_ADMIN_IDS = set(ALLOWED_USERS)
PORTAL_INVITE_TTL = 48 * 3600
PORTAL_INVITE_MAX = 200
PORTAL_GRANTS_MAX = 1000
PORTAL_INVITE_RE = re.compile(r"pa_[A-Za-z0-9_-]{32}")


def _portal_access_path():
    return os.path.join(os.getenv("DATA_DIR") or BASE_DIR, "portal_access.sqlite3")


def _portal_access_connect():
    path = _portal_access_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    if os.name == "posix":
        os.chmod(path, 0o600)
    conn = sqlite3.connect(path, timeout=3)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS portal_grants(uid INTEGER PRIMARY KEY, granted_at INTEGER NOT NULL, issued_by INTEGER NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS portal_invites(digest TEXT PRIMARY KEY, expires INTEGER NOT NULL, issued_by INTEGER NOT NULL)")
        conn.commit()
        return conn
    except BaseException:
        conn.close()
        raise


def _portal_admin(uid):
    return bool(PORTAL_ENABLED and uid in PORTAL_ADMIN_IDS and _is_allowed(uid))


def _portal_has_grant(uid):
    if not os.path.exists(_portal_access_path()):
        return False
    try:
        # No writes/schema creation for ordinary public traffic.
        with closing(sqlite3.connect(_portal_access_path(), timeout=0.25)) as conn:
            return conn.execute("SELECT 1 FROM portal_grants WHERE uid=?", (uid,)).fetchone() is not None
    except Exception as exc:
        # Fail closed. Never accept access because the database is unavailable.
        _log_portal_failure("проверка доступа", "база приглашений", exc)
        return False


def _portal_allowed(uid):
    if not PORTAL_ENABLED or not _is_allowed(uid):
        return False
    # Keep separation from the old common route database.
    if uid in ALLOWED_USERS and len(ALLOWED_USERS) > 1:
        return False
    return uid in PORTAL_ALLOWED_USERS or _portal_admin(uid) or _portal_has_grant(uid)


def _portal_invite_digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _portal_create_invites(issuer, count=1):
    if not _portal_admin(issuer) or not 1 <= count <= 10:
        raise PermissionError("Invite unavailable")
    now = int(time.time())
    tokens = ["pa_" + secrets.token_urlsafe(24) for _ in range(count)]
    with closing(_portal_access_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM portal_invites WHERE expires <= ?", (now,))
        if conn.execute("SELECT COUNT(*) FROM portal_invites").fetchone()[0] + count > PORTAL_INVITE_MAX:
            raise ValueError("Too many active invites")
        conn.executemany("INSERT INTO portal_invites(digest,expires,issued_by) VALUES (?,?,?)",
                         [(_portal_invite_digest(t), now+PORTAL_INVITE_TTL, issuer) for t in tokens])
    return tokens


def _portal_redeem_invite(uid, token):
    if not PORTAL_ENABLED or not _is_allowed(uid) or not PORTAL_INVITE_RE.fullmatch(token):
        return False
    if uid in ALLOWED_USERS and len(ALLOWED_USERS) > 1:
        return False
    if _portal_allowed(uid):
        return True
    now = int(time.time())
    # Transaction makes the one-use invitation atomic under concurrent requests.
    with closing(_portal_access_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM portal_invites WHERE expires <= ?", (now,))
        if conn.execute("SELECT 1 FROM portal_grants WHERE uid=?", (uid,)).fetchone():
            return True
        digest = _portal_invite_digest(token)
        row = conn.execute("SELECT issued_by FROM portal_invites WHERE digest=? AND expires>?", (digest, now)).fetchone()
        if row is None or not _portal_admin(row[0]):
            return False
        if conn.execute("SELECT COUNT(*) FROM portal_grants").fetchone()[0] >= PORTAL_GRANTS_MAX:
            return False
        conn.execute("INSERT INTO portal_grants(uid,granted_at,issued_by) VALUES(?,?,?)", (uid, now, row[0]))
        conn.execute("DELETE FROM portal_invites WHERE digest=?", (digest,))
        return True


def _portal_revoke_grant(uid):
    if uid in PORTAL_ALLOWED_USERS or uid in PORTAL_ADMIN_IDS:
        return False
    with closing(_portal_access_connect()) as conn, conn:
        return conn.execute("DELETE FROM portal_grants WHERE uid=?", (uid,)).rowcount > 0


def _portal_list_grants():
    with closing(_portal_access_connect()) as conn:
        return [r[0] for r in conn.execute("SELECT uid FROM portal_grants ORDER BY granted_at DESC, uid")]

def _portal_vault():
    return portal_sessions.SessionVault(
        os.path.join(os.getenv("DATA_DIR") or BASE_DIR, "portal_sessions.sqlite3"),
        os.getenv("PORTAL_SESSION_KEY", ""),
    )


def _portal_clear(uid):
    PORTAL_FLOW.pop(uid, None)


def _portal_stage(uid, kind, **kwargs):
    # Credentials waiting for the next step are held briefly in memory only.
    entry = {"stage": kind, "until": time.monotonic() + PORTAL_FLOW_TTL, **kwargs}
    PORTAL_FLOW[uid] = entry
    def expire():
        if PORTAL_FLOW.get(uid) is entry:
            PORTAL_FLOW.pop(uid, None)
    asyncio.get_running_loop().call_later(PORTAL_FLOW_TTL, expire)
    return entry


def _portal_login_session(login, password):
    with portal_ofp.PortalClient() as client:
        logger.info("Портал: запрос формы и отправка авторизации")
        client.login(login, password)
        logger.info("Портал: проверка доступа к суточному плану")
        client.verify_access()
        return client.export_session()


def _log_portal_failure(operation, phase, exc):
    """Diagnostic stack locations only: never write exception text, locals, or HTTP data."""
    frames = traceback.extract_tb(exc.__traceback__)[-8:]
    where = " > ".join(f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" for frame in frames)
    logger.error("Портал: %s | этап=%s | тип=%s | стек=%s",
                 operation, phase, type(exc).__name__, where or "-")


def _portal_lookup_session(cookies, flight, day):
    with portal_ofp.PortalClient() as client:
        client.restore_session(cookies)
        parsed = client.fetch_route(flight, day)
        return parsed, client.export_session()


def _portal_touch(uid, *, reset=False):
    """Schedule an already authorized session, not a new sign-in."""
    if not PORTAL_REFRESH_ENABLED or not _portal_allowed(uid):
        return
    due = time.monotonic() + PORTAL_REFRESH_INTERVAL
    if reset or uid not in PORTAL_REFRESH_DUE:
        PORTAL_REFRESH_DUE[uid] = due


def _portal_refresh_session(cookies):
    with portal_ofp.PortalClient() as client:
        client.restore_session(cookies)
        client.verify_access()
        return client.export_session()


async def _portal_refresh_tick():
    # Only sessions explicitly opened/used in this process are scheduled.
    if not PORTAL_ENABLED or not PORTAL_REFRESH_ENABLED:
        return
    now = time.monotonic()
    for uid in list(PORTAL_REFRESH_DUE):
        if not _portal_allowed(uid):
            PORTAL_REFRESH_DUE.pop(uid, None)
    ready = sorted((due, uid) for uid,due in PORTAL_REFRESH_DUE.items() if due <= now)
    for due, uid in ready[:PORTAL_REFRESH_BATCH]:
        if PORTAL_LOCK.locked():
            break  # user requests take priority
        async with PORTAL_LOCK:
            if PORTAL_REFRESH_DUE.get(uid) != due or not _portal_allowed(uid):
                continue
            try:
                vault = _portal_vault()
                current = await asyncio.to_thread(vault.load, uid)
                if not current:
                    PORTAL_REFRESH_DUE.pop(uid, None)
                    continue
                cookies, expiry = current
                refreshed = await asyncio.to_thread(_portal_refresh_session, cookies)
                # Retain original local expiry; do not extend the 8 hour window.
                if expiry <= time.time():
                    await asyncio.to_thread(vault.delete, uid)
                    PORTAL_REFRESH_DUE.pop(uid, None)
                    continue
                await asyncio.to_thread(vault.save, uid, refreshed, expires=expiry)
                _portal_touch(uid, reset=True)
                logger.info("Портал: активная сессия обновлена")
            except portal_ofp.PortalAuthError:
                PORTAL_REFRESH_DUE.pop(uid, None)
                try:
                    await asyncio.to_thread(_portal_vault().delete, uid)
                except Exception as exc:
                    _log_portal_failure("удаление сессии", "фоновое обновление", exc)
                logger.info("Портал: фоновое обновление завершено, требуется повторный вход")
            except Exception as exc:
                # Do not keep retrying a failed/rejected request. A user's
                # subsequent explicit portal action can schedule a new check.
                PORTAL_REFRESH_DUE.pop(uid, None)
                _log_portal_failure("фоновое обновление", "проверка сессии", exc)


async def _portal_refresh_loop():
    while True:
        await asyncio.sleep(30)
        try:
            await _portal_refresh_tick()
        except Exception as exc:
            _log_portal_failure("фоновое обновление", "планировщик", exc)


async def _portal_post_init(app):
    if PORTAL_ENABLED and PORTAL_REFRESH_ENABLED:
        app.bot_data["_portal_refresh_task"] = asyncio.create_task(_portal_refresh_loop())


async def _portal_post_stop(app):
    task = app.bot_data.pop("_portal_refresh_task", None)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _main_keyboard(uid, signed_in=False):
    rows = []
    if _portal_allowed(uid):
        rows.append([MENU_FLIGHT if signed_in else MENU_LOGIN])
    elif PORTAL_ENABLED and _is_allowed(uid):
        rows.append([MENU_CONNECT])
    rows.append([MENU_ROUTES, MENU_HELP])
    if _portal_allowed(uid) and signed_in:
        rows.append([MENU_LOGOUT])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True,
                               input_field_placeholder="Выбери действие или введи параметры")


async def _portal_reply_menu(update, *, query=None, start=False):
    uid = update.effective_user.id
    msg = update.effective_message
    if not _portal_allowed(uid):
        text = ("Привет! AviaWeather — погода по маршруту.\n"
                "Отправь разрешённый OFP, скриншоты маршрута или открой сохранённые маршруты."
                if start else "Для подключения портала нужна одноразовая ссылка-приглашение от администратора. Обычная погода работает как раньше.")
        if start and PORTAL_ENABLED:
            text += "\nДля входа на корпоративный портал получи ссылку-приглашение."
        await msg.reply_text(text, reply_markup=_main_keyboard(uid))
        return
    try:
        current = await asyncio.to_thread(_portal_vault().load, uid)
    except Exception as exc:
        _log_portal_failure("меню", "загрузка сессии", exc)
        await msg.reply_text("Хранилище сессий временно недоступно. Попробуй позже.",
                             reply_markup=_main_keyboard(uid))
        return
    if current:
        _portal_touch(uid)
        text = "Привет! Ты авторизован на портале. Выбери «Найти рейс»." if start else "Ты авторизован на портале. Выбери «Найти рейс»."
    else:
        PORTAL_REFRESH_DUE.pop(uid, None)
        text = "Привет! Войди на портал, чтобы найти рейс." if start else "Войди на портал, чтобы найти рейс."
    await msg.reply_text(text, reply_markup=_main_keyboard(uid, bool(current)))


async def cmd_portal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user and update.effective_message:
        _portal_clear(update.effective_user.id)
        await _portal_reply_menu(update)


async def _portal_logout(update: Update):
    uid = update.effective_user.id
    _portal_clear(uid)
    try:
        # Even if the employee is no longer allowed, they may remove their session.
        async with PORTAL_LOCK:
            await asyncio.to_thread(_portal_vault().delete, uid)
            PORTAL_REFRESH_DUE.pop(uid, None)
    except Exception:
        await update.effective_message.reply_text("Не удалось удалить локальную сессию. Обратись к администратору.")
        return
    await update.effective_message.reply_text(
        "Сессия удалена из бота. Для нового поиска войди заново. Сессии на самом портале бот не отзывает.",
        reply_markup=_main_keyboard(uid))


async def cmd_portal_logout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user and update.effective_message:
        await _portal_logout(update)


async def _portal_begin_flight(update):
    uid = update.effective_user.id
    if not _portal_allowed(uid):
        await _portal_reply_menu(update)
        return
    try:
        current = await asyncio.to_thread(_portal_vault().load, uid)
    except Exception as exc:
        _log_portal_failure("поиск", "загрузка сессии", exc)
        await update.effective_message.reply_text("Хранилище сессий портала временно недоступно.")
        return
    if not current:
        await _portal_reply_menu(update)
        return
    # Explicitly starting a new lookup cancels only the old unconfirmed preview.
    PENDING_ROUTE_CONFIRM.pop(uid, None)
    _portal_touch(uid)
    _portal_stage(uid, "flight")
    await update.effective_message.reply_text(
        "Введи номер рейса, например 6029. По умолчанию — сегодня UTC. "
        "Можно добавить дату: 6029 22.12.2026.",
        reply_markup=_main_keyboard(uid, True))


async def _allow_portal_lookup(update):
    """Separate modest query budget so an OCR album does not block flight lookup."""
    uid = update.effective_user.id
    try:
        delay = await asyncio.to_thread(abuse_guard.reserve, _quota_path(),
            [(f"portal_lookup:{uid}", 1, ((10, 2), (3600, 12), (86400, 30))),
             ("portal_lookup:all", 1, ((60, 10), (3600, 60), (86400, 200)))])
    except Exception as exc:
        _log_portal_failure("поиск", "проверка лимита", exc)
        await update.effective_message.reply_text("Не удалось проверить лимит поиска. Попробуй позже.")
        return False
    if delay:
        if FLOOD_GATE.allow_warning(uid):
            wait = f"{delay} сек." if delay < 60 else f"{(delay + 59)//60} мин."
            await update.effective_message.reply_text(f"Лимит поиска рейсов. Повтори через {wait}")
        return False
    return True


async def _portal_fetch(update, raw: str):
    uid = update.effective_user.id
    msg = update.effective_message
    if not _portal_allowed(uid):
        _portal_clear(uid)
        await _portal_reply_menu(update)
        return
    # Remain in the search flow until a preview is actually produced.
    _portal_stage(uid, "flight")
    parts = raw.split()
    try:
        if not 1 <= len(parts) <= 2:
            raise ValueError()
        flight = portal_ofp.normalize_flight(parts[0])
        day = _parse_date_token(parts[1]) if len(parts) == 2 else _today_utc()
        if day is None:
            raise ValueError()
    except (ValueError, portal_ofp.PortalSelectionError):
        await msg.reply_text("Формат: 6029 или A46029 22.12.2026. Введи номер ещё раз.",
                             reply_markup=_main_keyboard(uid, True))
        return
    if uid in PHOTO_STATES:
        await msg.reply_text("Дождись завершения обработки предыдущего альбома.")
        return
    PENDING_ROUTE_CONFIRM.pop(uid, None)
    if not await _allow_portal_lookup(update):
        return
    status = await msg.reply_text(f"Ищу {flight} на {day:%d.%m.%Y} и загружаю OFP…")
    phase = "загрузка сессии"
    try:
        # Keep load, request, update together so refresh/logout never races with
        # a request that rotates session cookies.
        async with PORTAL_LOCK:
            vault = _portal_vault()
            current = await asyncio.to_thread(vault.load, uid)
            if not current:
                raise portal_ofp.PortalAuthError("Сессия портала закончилась.")
            cookies, expiry = current
            phase = "загрузка PDF"
            parsed, new_cookies = await asyncio.to_thread(_portal_lookup_session, cookies, flight, day)
            phase = "сохранение сессии"
            if expiry <= time.time():
                raise portal_ofp.PortalAuthError("Сессия портала закончилась.")
            await asyncio.to_thread(vault.save, uid, new_cookies, expires=expiry)
            _portal_touch(uid, reset=True)
        phase = "предпросмотр маршрута"
        async with OCR_LIMIT:
            await _preview_ofp_payload(update, parsed, status, source="Портал")
        if _get_pending(uid):
            _portal_clear(uid)
        else:
            await msg.reply_text("План не удалось подготовить. Введи другой номер рейса.",
                                 reply_markup=_main_keyboard(uid, True))
    except portal_ofp.PortalAuthError as exc:
        _portal_clear(uid)
        async with PORTAL_LOCK:
            PORTAL_REFRESH_DUE.pop(uid, None)
            try:
                await asyncio.to_thread(_portal_vault().delete, uid)
            except Exception as error:
                _log_portal_failure("удаление сессии", phase, error)
        await status.edit_text(f"{exc} Потребуется повторный вход.")
        await _portal_reply_menu(update)
    except (portal_ofp.PortalError, portal_ofp.PortalSelectionError, ofp_text.OFPError) as exc:
        _log_portal_failure("импорт", phase, exc)
        await status.edit_text(f"Маршрут не сохранён. {exc}\nВведи другой номер рейса или попробуй снова.")
    except Exception as exc:
        _log_portal_failure("импорт", phase, exc)
        await status.edit_text("Не удалось загрузить OFP. Введи другой номер рейса или пришли PDF вручную.")


async def cmd_flight(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_message:
        return
    _portal_clear(update.effective_user.id)
    if context.args:
        await _portal_fetch(update, " ".join(context.args))
    else:
        await _portal_begin_flight(update)


async def _portal_auth_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Early text handler; consume only active portal conversations."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not msg.text:
        return
    uid = user.id
    entry = PORTAL_FLOW.get(uid)
    if not entry:
        return
    if time.monotonic() > entry["until"] or not _portal_allowed(uid):
        _portal_clear(uid)
        await _portal_reply_menu(update)
        raise ApplicationHandlerStop
    raw = msg.text
    if raw.strip().lower().split("@", 1)[0] in {"/cancel", "/portal", "/portal_logout", "/start", "/flight"}:
        _portal_clear(uid)
        return
    stage = entry["stage"]
    if stage == "flight":
        await _portal_fetch(update, raw)
        raise ApplicationHandlerStop
    # Delete credential messages before any login request. If Telegram refuses
    # deletion, abort and let the user remove the message themselves.
    try:
        deleted = await msg.delete()
        if not deleted:
            raise RuntimeError("delete failed")
    except Exception:
        _portal_clear(uid)
        await msg.reply_text("Не получилось удалить сообщение. Вход отменён. Удали сообщение вручную и открой /portal заново.", reply_markup=_main_keyboard(uid))
        raise ApplicationHandlerStop
    if len(raw) > 256 or not raw.strip() or "\n" in raw or "\r" in raw:
        _portal_clear(uid)
        await msg.reply_text("Недопустимый формат. Вход отменён. Открой /portal заново.", reply_markup=_main_keyboard(uid))
        raise ApplicationHandlerStop
    if stage == "username":
        _portal_stage(uid, "password", username=raw.strip())
        await msg.reply_text("Теперь введи пароль. Сообщение будет удалено. Пароль не записывается в базу. /cancel — отмена.")
        raise ApplicationHandlerStop
    _portal_clear(uid)
    status = await msg.reply_text("Проверяю вход на портал…")
    phase = "проверка лимита"
    try:
        # Separate durable quota for actual login attempts; no automatic retry.
        delay = await asyncio.to_thread(abuse_guard.reserve, _quota_path(),
            [(f"portal_login:{uid}", 1, ((60, 1), (3600, 3), (86400, 6))),
             ("portal_login:all", 1, ((60, 3), (3600, 20), (86400, 80)))])
        if delay:
            await status.edit_text(f"Лимит попыток входа. Повтори через {max(1, (delay + 59)//60)} мин.")
            await _portal_reply_menu(update)
            raise ApplicationHandlerStop
        phase = "открытие хранилища"
        vault = _portal_vault()
        phase = "вход и проверка доступа"
        async with PORTAL_LOCK:
            cookies = await asyncio.to_thread(_portal_login_session, entry["username"], raw)
            # Cookie rotation and login are mutually exclusive.
            phase = "сохранение сессии"
            await asyncio.to_thread(vault.save, uid, cookies)
            _portal_touch(uid, reset=True)
        phase = "ответ в Telegram"
        await status.edit_text("Вход выполнен. Сессия запомнена на срок до 8 часов (портал может завершить её раньше).")
        await _portal_begin_flight(update)
    except ApplicationHandlerStop:
        # A quota refusal is expected control flow, not an authorization error.
        raise
    except (portal_ofp.PortalError, portal_ofp.PortalSelectionError) as exc:
        _log_portal_failure("авторизация", phase, exc)
        await status.edit_text(f"{exc} Для повторного входа открой /portal.")
        await _portal_reply_menu(update)
    except Exception as exc:
        _log_portal_failure("авторизация", phase, exc)
        await status.edit_text(f"Вход не выполнен. Этап: {phase}. Подробности в журнале бота.")
        await _portal_reply_menu(update)
    finally:
        entry.pop("username", None)
        raw = ""
    raise ApplicationHandlerStop


async def _portal_callback(update):
    query = update.callback_query
    uid = update.effective_user.id
    data = query.data
    if data == "portal:logout":
        await query.answer()
        await _portal_logout(update)
        return
    if not _portal_allowed(uid):
        await query.answer("Вход на портал не разрешён для этого ID.", show_alert=True)
        return
    await query.answer()
    if data == "portal:menu":
        _portal_clear(uid)
        await _portal_reply_menu(update)
    elif data == "portal:flight":
        await _portal_begin_flight(update)
    elif data == "portal:login":
        await _portal_show_consent(update)
    elif data == "portal:consent":
        # Verify the key before asking for any credential data.
        try:
            _portal_vault()
        except Exception:
            await update.effective_message.reply_text("Ключ шифрования сессий не настроен. Обратись к администратору.")
            return
        _portal_stage(uid, "username")
        await update.effective_message.reply_text("Введи логин от портала. /cancel — отмена. Время на ввод — 5 минут.", reply_markup=ReplyKeyboardRemove())



async def _portal_show_consent(update):
    uid = update.effective_user.id
    _portal_clear(uid)
    if not _portal_allowed(uid):
        await _portal_reply_menu(update)
        return
    await update.effective_message.reply_text(
        "Используй только свою учётную запись и только если компания разрешает вход через этого бота. "
        "Логин и пароль проходят через Telegram и сервер; удаление сообщений не гарантирует конфиденциальность. "
        "Бот сохраняет только зашифрованную сессию, не пароль. "
        "Если такой способ не согласован — нажми «Отмена».",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Понимаю, продолжить", callback_data="portal:consent")],
                                           [InlineKeyboardButton("Отмена", callback_data="portal:menu")]]))


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id if update.effective_user else None):
        return
    uid = update.effective_user.id
    _portal_clear(uid)
    args = context.args or []
    if len(args) == 1 and args[0].startswith("pa_"):
        token = args[0]
        if _portal_allowed(uid):
            await update.effective_message.reply_text("Доступ к порталу уже подключён.")
        else:
            try:
                # A new grant must never resurrect cookies left by an earlier grant.
                async with PORTAL_LOCK:
                    granted = await asyncio.to_thread(_portal_redeem_invite, uid, token)
                    if granted:
                        try:
                            await asyncio.to_thread(_portal_vault().delete, uid)
                            PORTAL_REFRESH_DUE.pop(uid, None)
                        except Exception:
                            await asyncio.to_thread(_portal_revoke_grant, uid)
                            raise
            except Exception as exc:
                _log_portal_failure("приглашение", "база доступа", exc)
                granted = False
            if granted:
                await update.effective_message.reply_text("Доступ подключён! Теперь можно войти под своей учётной записью портала.")
            else:
                await update.effective_message.reply_text("Ссылка недействительна или уже использована. Запроси новую у администратора.")
    await _portal_reply_menu(update, start=True)


async def cmd_portal_invite(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, msg = update.effective_user, update.effective_message
    if not user or not msg:
        return
    if not _portal_admin(user.id):
        await msg.reply_text("Создавать приглашения может только администратор.")
        return
    _portal_clear(user.id)
    args = context.args or []
    try:
        count = int(args[0]) if args else 1
        if len(args) > 1 or not 1 <= count <= 10:
            raise ValueError()
    except (TypeError, ValueError):
        await msg.reply_text("Укажи количество ссылок от 1 до 10: /portal_invite 5")
        return
    try:
        username = context.bot.username
        if not username or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
            raise RuntimeError("Bot username unavailable")
        tokens = await asyncio.to_thread(_portal_create_invites, user.id, count)
    except Exception as exc:
        _log_portal_failure("создание приглашений", "база доступа", exc)
        await msg.reply_text("Не удалось создать приглашения. Проверь журнал или попробуй позже.")
        return
    links = "\n".join(f"https://t.me/{username}?start={token}" for token in tokens)
    await msg.reply_text(
        f"Приглашения ({count} шт.). Каждая ссылка действует 48 часов и только один раз. "
        "Передавай их лично сотрудникам, которым компания разрешает использовать интеграцию. Не публикуй ссылки в общедоступном чате.\n\n"
        + links, disable_web_page_preview=True)


async def cmd_portal_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, msg = update.effective_user, update.effective_message
    if not user or not msg:
        return
    if not _portal_admin(user.id):
        await msg.reply_text("Список доступен только администратору.")
        return
    _portal_clear(user.id)
    try:
        users = await asyncio.to_thread(_portal_list_grants)
    except Exception as exc:
        _log_portal_failure("список доступа", "база приглашений", exc)
        await msg.reply_text("Не удалось получить список.")
        return
    text = f"Подключённых по приглашениям: {len(users)}.\n"
    if users:
        text += "Telegram ID (последние 100):\n" + "\n".join(map(str, users[:100]))
    text += "\n/portal_revoke ID — отменить выданный доступ."
    await msg.reply_text(text)


async def cmd_portal_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, msg = update.effective_user, update.effective_message
    if not user or not msg:
        return
    if not _portal_admin(user.id):
        await msg.reply_text("Отменять приглашённый доступ может только администратор.")
        return
    _portal_clear(user.id)
    args = context.args or []
    if len(args) != 1 or not args[0].isdigit() or len(args[0]) > 18:
        await msg.reply_text("Формат: /portal_revoke 123456")
        return
    uid = int(args[0])
    if uid in PORTAL_ADMIN_IDS or uid in PORTAL_ALLOWED_USERS:
        await msg.reply_text("Этот ID задан в настройках хостинга. Удали его оттуда, если нужно отключить доступ.")
        return
    try:
        async with PORTAL_LOCK:
            removed = await asyncio.to_thread(_portal_revoke_grant, uid)
            PORTAL_REFRESH_DUE.pop(uid, None)
            _portal_clear(uid)
            PENDING_ROUTE_CONFIRM.pop(uid, None)
            await asyncio.to_thread(_portal_vault().delete, uid)
    except Exception as exc:
        _log_portal_failure("отмена доступа", "база или сессия", exc)
        await msg.reply_text("При отмене доступа произошла ошибка. Проверь список /portal_users и журнал.")
        return
    await msg.reply_text("Приглашённый доступ и сохранённая сессия удалены." if removed else
                         "Не найдено выданного доступа для этого ID. Сохранённая сессия удалена.")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id if update.effective_user else None):
        return
    had_portal = update.effective_user.id in PORTAL_FLOW
    _portal_clear(update.effective_user.id)
    text = (
        "Привет! Я строю справочный прогноз погоды по маршруту.\n\n"
        "1. Пришли одним альбомом скриншоты маршрута SkyBAG с координатами. "
        "В подписи к фото или отдельным сообщением укажи время UTC и эшелон: 1010 340 или 340 1010.\n"
        "2. Проверь карту и нажми «Маршрут верный». Если параметры ещё не введены, "
        "напиши их после проверки карты.\n"
        "Можно также прислать разрешённый к передаче OFP файлом PDF или TXT — без OCR. "
        "Бот покажет основной маршрут, плановое время и эшелон для подтверждения.\n"
        "3. Для следующего полёта выбери маршрут через /routes и введи новое время и эшелон.\n"
        "Можно также написать URMM LTFM 10:10 FL340 или URMM LTFM завтра 10:10 FL340.\n\n"
        "/routes — твои сохранённые маршруты\n"
        "/date — дата вылета\n"
        "/cancel — отменить текущий выбор\n\n"
        "Источники: Open-Meteo.com (прогноз), AviationWeather.gov (ISIGMET).\n"
        "Прогноз рассчитывается на время пролёта точек. "
        "Справочный инструмент, не заменяет официальное метеообеспечение."
    )
    await update.effective_message.reply_text(text + "\n\n/portal — меню портала, /flight — поиск рейса.")
    if _portal_admin(update.effective_user.id):
        await update.effective_message.reply_text("/portal_invite [1–10] — создать ссылки сотрудникам\n/portal_users — список подключённых по ссылкам\n/portal_revoke ID — отключить приглашённого пользователя.")
    if had_portal:
        await _portal_reply_menu(update)


async def cmd_routes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id if update.effective_user else None):
        return
    _portal_clear(update.effective_user.id)
    items = await asyncio.to_thread(route_db.list_routes, db_path=_user_db_path(update.effective_user.id))
    qf = " ".join(context.args).strip() if context.args else ""
    text, kb = _build_routes_list_message(items, page=0, query_filter=qf)
    await update.effective_message.reply_text(text, reply_markup=kb)


async def cmd_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not _is_allowed(user.id):
        return
    _portal_clear(user.id)
    sess = _get_session(user.id)
    cur_date = _parse_iso_date(sess.get("dep_date")) if sess else _today_utc()

    if context.args:
        parsed = _parse_date_token(" ".join(context.args))
        if parsed is None:
            await update.effective_message.reply_text(
                "Не понял дату. Примеры: /date 22.12, /date 22.12.2026, /date 2026-12-22, /date завтра"
            )
            return
        if sess is None:
            sess = {"dep": None, "arr": None, "route_str": None, "cruise_fl": 320, "dep_hm": None}
        sess["dep_date"] = parsed.isoformat()
        _set_session(user.id, sess)
        await update.effective_message.reply_text(f"Выбрана дата вылета: {parsed:%d.%m.%Y} UTC.")
        if sess.get("route_str") and sess.get("dep_hm"):
            hh, mm = sess["dep_hm"]
            dep_utc, arr_utc = _build_dep_arr_utc(hh, mm, dep_date=parsed, duration_min=None)
            await _run_and_send_weather(
                update,
                route_str=sess["route_str"],
                cruise_fl=int(sess.get("cruise_fl", 320)),
                dep_utc=dep_utc,
                arr_utc=arr_utc,
                route_points=sess.get("route_points"),
                speed_c=sess.get("speed_c"),
                alt_c=sess.get("alt_c"),
            )
        return

    has_route = bool(sess and sess.get("route_str"))
    await update.effective_message.reply_text(
        f"Текущая дата вылета: {_fmt_date_ru(cur_date)} (UTC).\n"
        f"Выбери кнопкой или отправь текстом (например 25.12 или 2026-12-25):",
        reply_markup=_date_picker_keyboard(cur_date, include_map=has_route),
    )


async def cmd_delroute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not _is_allowed(user.id):
        return
    args = context.args or []
    if len(args) != 2:
        await update.effective_message.reply_text("Формат: /delroute URKK UZTT")
        return
    if not hasattr(route_db, "delete_route"):
        await update.effective_message.reply_text("В route_db.py нет функции delete_route.")
        return
    dep, arr = args[0].upper(), args[1].upper()
    deleted = await asyncio.to_thread(route_db.delete_route, dep, arr, db_path=_user_db_path(user.id))
    sess = _get_session(user.id)
    if sess and (sess.get("dep"), sess.get("arr")) == (dep, arr):
        USER_SESSIONS.pop(user.id, None)
    PENDING_ROUTE_CONFIRM.pop(user.id, None)
    if deleted:
        await update.effective_message.reply_text(f"Маршрут {dep} → {arr} удалён из базы.")
    else:
        await update.effective_message.reply_text(f"Маршрут {dep} → {arr} не найден в базе.")


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not _is_allowed(user.id):
        return
    had_portal = PORTAL_FLOW.pop(user.id, None) is not None
    state=PHOTO_STATES.get(user.id)
    if state:
        state["cancelled"]=True
    had_pending = PENDING_ROUTE_CONFIRM.pop(user.id, None) is not None
    had_sess = USER_SESSIONS.pop(user.id, None) is not None
    if had_portal:
        await _portal_reply_menu(update)
    elif had_pending or had_sess or state:
        await update.effective_message.reply_text("Сбросил ожидание маршрута и текущий выбор.")
    else:
        await _portal_reply_menu(update)


async def _refresh_callback_card(query, sess: dict[str, Any]) -> None:
    dep = sess.get("dep")
    arr = sess.get("arr")
    sel_date = _parse_iso_date(sess.get("dep_date"))
    cruise_fl = int(sess.get("cruise_fl", 320))
    dep_hm = sess.get("dep_hm")
    if dep and arr and sess.get("route_str"):
        kb = _build_route_card_keyboard(dep, arr, sel_date, cruise_fl, dep_hm)
        mm = sess.get("map_meta")
        info = None
        if mm:
            info = {
                "total_nm": mm["total_nm"],
                "gc_nm": mm["gc_nm"],
                "extra_nm": mm["extra_nm"],
                "waypoints": [0] * mm["waypoints_count"],
                "gps_count": mm["gps_count"],
                "db_count": mm["db_count"],
                "missing": mm["missing"],
                "warnings": mm["warnings"],
            }
        cap = _build_route_card_caption(dep, arr, cruise_fl, sess.get("duration_min"), sel_date, dep_hm, map_info=info)
        try:
            if query.message.photo:
                await query.edit_message_caption(caption=cap, reply_markup=kb)
            else:
                await query.edit_message_text(text=cap, reply_markup=kb)
        except Exception:
            try:
                await query.edit_message_reply_markup(reply_markup=kb)
            except Exception:
                pass
    else:
        try:
            await query.edit_message_text(
                text=f"Выбрана дата вылета: {_fmt_date_ru(sel_date)} (UTC).\nВыбери маршрут через /routes или отправь запрос (например LLBG URMM 1620 330).",
                reply_markup=_date_picker_keyboard(sel_date),
            )
        except Exception:
            pass


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not _is_allowed(user.id) or update.effective_chat.type!="private":
        if query:
            await query.answer()
        return

    data = query.data or ""
    if data.startswith("portal:"):
        await _portal_callback(update)
        return
    if data == "noop":
        await query.answer()
        return

    if data.startswith(("confirm:","reject:")):
        pending=_get_pending(user.id)
        if not pending or data.split(":",1)[1]!=pending.get("token"):
            await query.answer("Эта карта устарела. Пришли маршрут заново.",show_alert=True)
            return
        PENDING_ROUTE_CONFIRM.pop(user.id,None)
        await query.answer()
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        if data.startswith("reject:"):
            await query.message.reply_text("Не сохранил маршрут. Пришли исправленный альбом.")
        else:
            await _apply_saved_route(update,user.id,pending,caption=pending.get("caption"))
        return

    if data.startswith("windcsv:"):
        key=(user.id,data.split(":",1)[1])
        entry=WIND_REPORTS.get(key)
        if not entry or time.monotonic()-entry[0]>WIND_REPORT_TTL_SEC:
            WIND_REPORTS.pop(key,None)
            await query.answer("Данные устарели. Построй прогноз заново.",show_alert=True)
            return
        await query.answer()
        _,filename,content=entry
        await query.message.reply_document(document=io.BytesIO(content),filename=filename,
            caption="Данные прогнозной модели для сверки с OFP. WD — откуда дует ветер, WS — скорость, tailwind_kt — вдоль курса. Справочно.")
        return

    if data == "rmap_cur":
        sess = _get_session(user.id)
        if not sess or not sess.get("dep") or not sess.get("arr"):
            await query.answer("Нет активного маршрута", show_alert=True)
            return
        await query.answer("Открываю карту...")
        await _send_route_map_card(query.message, user.id, sess["dep"], sess["arr"],preserve_time=True)
        return

    if data.startswith("rt:list:"):
        page = int(data.split(":")[2]) if data.split(":")[2].isdigit() else 0
        await query.answer()
        items = await asyncio.to_thread(route_db.list_routes, db_path=_user_db_path(user.id))
        text, kb = _build_routes_list_message(items, page=page)
        if query.message and not query.message.photo:
            try:
                await query.edit_message_text(text, reply_markup=kb)
                return
            except Exception:
                pass
        await query.message.reply_text(text, reply_markup=kb)
        return

    if data.startswith("rt:open:"):
        parts = data.split(":")
        if len(parts) == 4:
            dep, arr = parts[2].upper(), parts[3].upper()
            await query.answer(f"Открываю {dep} → {arr}...")
            await _send_route_map_card(query.message, user.id, dep, arr)
            return

    if data.startswith("dt:"):
        iso_d = data[3:]
        parsed_d = _parse_iso_date(iso_d)
        if not parsed_d:
            await query.answer("Некорректная дата", show_alert=True)
            return
        sess = _get_session(user.id) or {
            "dep": None,
            "arr": None,
            "route_str": None,
            "cruise_fl": 320,
            "dep_hm": None,
        }
        sess["dep_date"] = parsed_d.isoformat()
        _set_session(user.id, sess)
        await query.answer(f"Дата: {parsed_d:%d.%m.%Y} UTC")
        await _refresh_callback_card(query, sess)
        return

    if data.startswith("fl:"):
        raw_fl = data[3:]
        if not raw_fl.isdigit():
            await query.answer()
            return
        new_fl = int(raw_fl)
        sess = _get_session(user.id)
        if not sess or not sess.get("route_str"):
            await query.answer("Сначала выбери маршрут (/routes).", show_alert=True)
            return
        sess["cruise_fl"] = new_fl
        _set_session(user.id, sess)
        if sess.get("dep") and sess.get("arr"):
            await asyncio.to_thread(
                route_db.save_route,
                db_path=_user_db_path(user.id),
                dep_icao=sess["dep"],
                arr_icao=sess["arr"],
                route_str=sess["route_str"],
                cruise_fl=new_fl,
                duration_min=sess.get("duration_min"),
                route_points=sess.get("route_points"),
                speed_constraints_kt=sess.get("speed_c"),
                alt_constraints_ft=sess.get("alt_c"),
            )
        await query.answer(f"Эшелон: FL{new_fl}")
        await _refresh_callback_card(query, sess)
        return

    if data.startswith("rt:run:"):
        sess = _get_session(user.id)
        parts=data.split(":")
        if sess and (len(parts)!=4 or (sess.get("dep"),sess.get("arr"))!=tuple(parts[2:])):
            await query.answer("Эта карточка устарела. Открой актуальный маршрут.",show_alert=True)
            return
        if not sess or not sess.get("route_str") or not sess.get("dep_hm"):
            await query.answer("Укажи время вылета (например 1620).", show_alert=True)
            return
        await query.answer("Строю прогноз...")
        hh, mm = sess["dep_hm"]
        sel_date = _parse_iso_date(sess.get("dep_date"))
        dep_utc, arr_utc = _build_dep_arr_utc(hh, mm, dep_date=sel_date, duration_min=None)
        await _run_and_send_weather(
            update,
            route_str=sess["route_str"],
            cruise_fl=int(sess.get("cruise_fl", 320)),
            dep_utc=dep_utc,
            arr_utc=arr_utc,
            route_points=sess.get("route_points"),
            speed_c=sess.get("speed_c"),
            alt_c=sess.get("alt_c"),
        )
        return

    if data.startswith("rt:delask:"):
        parts = data.split(":")
        if len(parts) == 4:
            dep, arr = parts[2].upper(), parts[3].upper()
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(f"Да, удалить {dep} → {arr}", callback_data=f"rt:delyes:{dep}:{arr}"),
                    InlineKeyboardButton("Отмена", callback_data=f"rt:delcancel:{dep}:{arr}"),
                ]
            ])
            await query.answer()
            try:
                await query.edit_message_reply_markup(reply_markup=kb)
            except Exception:
                pass
            return

    if data.startswith("rt:delcancel:"):
        sess = _get_session(user.id)
        await query.answer("Отменено")
        if sess:
            await _refresh_callback_card(query, sess)
        return

    if data.startswith("rt:delyes:"):
        parts = data.split(":")
        if len(parts) == 4:
            dep, arr = parts[2].upper(), parts[3].upper()
            deleted = await asyncio.to_thread(route_db.delete_route, dep, arr, db_path=_user_db_path(user.id))
            sess = _get_session(user.id)
            if sess and (sess.get("dep"), sess.get("arr")) == (dep, arr):
                USER_SESSIONS.pop(user.id, None)
            PENDING_ROUTE_CONFIRM.pop(user.id, None)
            await query.answer("Удалён" if deleted else "Не найден")
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("← К маршрутам", callback_data="rt:list:0")]])
            msg_txt = f"Маршрут {dep} → {arr} удалён из базы." if deleted else f"Маршрут {dep} → {arr} не найден."
            try:
                if query.message and query.message.photo:
                    await query.edit_message_caption(caption=msg_txt, reply_markup=kb)
                else:
                    await query.edit_message_text(text=msg_txt, reply_markup=kb)
            except Exception:
                await query.message.reply_text(msg_txt, reply_markup=kb)
            return

    await query.answer()


async def _apply_saved_route(
    update: Update,
    user_id: int,
    payload: dict[str, Any],
    caption: str | None = None,
    status_msg=None,
) -> None:
    dep_icao = payload["dep_icao"]
    arr_icao = payload["arr_icao"]
    route_str = payload["route_str"]
    cruise_fl = int(payload["cruise_fl"])
    duration_min = payload["duration_min"]
    route_points = payload["route_points"]
    speed_c = payload["speed_c"]
    alt_c = payload["alt_c"]

    cap_parsed = _confirmation_params(caption)
    dep_date = (cap_parsed or {}).get("dep_date") or _today_utc()
    dep_hm = (cap_parsed or {}).get("dep_hm")
    # OCR time is shown as a reference but isn't used until the user selects
    # their departure. With parameters in the album caption confirmation can run immediately.
    if cap_parsed and cap_parsed.get("cruise_fl"):
        cruise_fl=int(cap_parsed["cruise_fl"])
    explicit_duration=(cap_parsed or {}).get("explicit_duration")
    if explicit_duration:
        duration_min=explicit_duration
    plan={"dep_utc":None,"arr_utc":None}
    if dep_hm:
        plan["dep_utc"],plan["arr_utc"]=_build_dep_arr_utc(*dep_hm,dep_date=dep_date,duration_min=explicit_duration)

    try:
        await asyncio.to_thread(
            route_db.save_route,
            db_path=_user_db_path(user_id),
            dep_icao=dep_icao,
            arr_icao=arr_icao,
            route_str=route_str,
            cruise_fl=cruise_fl,
            duration_min=duration_min,
            route_points=route_points,
            speed_constraints_kt=speed_c,
            alt_constraints_ft=alt_c,
            last_plan=plan,
        )
    except Exception:
        logger.exception("Не удалось сохранить маршрут")
        await update.effective_message.reply_text("Не удалось сохранить маршрут. База не изменена; попробуй ещё раз.")
        return

    if dep_hm is None:
        sel_date = dep_date or _today_utc()
        _set_session(user_id, {
            "dep": dep_icao,
            "arr": arr_icao,
            "route_str": route_str,
            "cruise_fl": cruise_fl,
            "dep_date": sel_date.isoformat(),
            "dep_hm": None,
            "duration_min": duration_min,
            "route_points": route_points,
            "speed_c": speed_c,
            "alt_c": alt_c,
        })
        text = (
            f"Маршрут {dep_icao} → {arr_icao} (FL{cruise_fl}) сохранён в базу!\n"
            f"Дата: {sel_date:%d.%m.%Y} UTC.\n"
            f"Напиши время вылета UTC и эшелон (например 14:10 FL340). Прилёт рассчитает модель."
        )
        kb = _build_route_card_keyboard(dep_icao, arr_icao, sel_date, cruise_fl, None)
        if status_msg:
            await status_msg.edit_text(text, reply_markup=kb)
        else:
            await update.effective_message.reply_text(text, reply_markup=kb)
        return

    await update.effective_message.reply_text(f"Маршрут {dep_icao} → {arr_icao} сохранён ({len(route_points or [])} точек).")
    hh, mm = dep_hm
    _set_session(user_id, {
        "dep": dep_icao,
        "arr": arr_icao,
        "route_str": route_str,
        "cruise_fl": cruise_fl,
        "dep_date": dep_date.isoformat() if dep_date else None,
        "dep_hm": (hh, mm),
        "duration_min": duration_min,
        "route_points": route_points,
        "speed_c": speed_c,
        "alt_c": alt_c,
    })
    dep_utc, arr_utc = _build_dep_arr_utc(hh, mm, dep_date=dep_date, duration_min=explicit_duration)
    await _run_and_send_weather(
        update,
        route_str=route_str,
        cruise_fl=cruise_fl,
        dep_utc=dep_utc,
        arr_utc=arr_utc,
        route_points=route_points,
        speed_c=speed_c,
        alt_c=alt_c,
        status_msg=status_msg,
    )


async def _dispatch_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """One route for each text message. Never fall through after portal input."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not _is_allowed(user.id):
        return
    uid = user.id
    text = (msg.text or "").strip()
    if text in MENU_ACTIONS:
        _portal_clear(uid)
        if text == MENU_LOGIN:
            await _portal_show_consent(update)
        elif text == MENU_CONNECT:
            await _portal_reply_menu(update)
        elif text == MENU_FLIGHT:
            await _portal_begin_flight(update)
        elif text == MENU_LOGOUT:
            await _portal_logout(update)
        elif text == MENU_ROUTES:
            await cmd_routes(update, context)
        elif text == MENU_HELP:
            await cmd_help(update, context)
        return
    if uid in PORTAL_FLOW:
        stage = PORTAL_FLOW[uid].get("stage")
        try:
            await _portal_auth_text(update, context)
        except ApplicationHandlerStop:
            pass
        except Exception as exc:
            _log_portal_failure("ввод", stage or "неизвестно", exc)
            if stage == "flight":
                _portal_stage(uid, "flight")
                await msg.reply_text("Не удалось обработать запрос. Введи номер рейса снова.",
                                     reply_markup=_main_keyboard(uid, True))
            else:
                _portal_clear(uid)
                await msg.reply_text("Вход прерван. Открой /portal для повторного входа.",
                                     reply_markup=_main_keyboard(uid))
        return
    # Explicit airline prefixes cannot be confused with UTC times. Four-digit
    # numbers still mean weather time unless the user chose Find flight.
    if _portal_allowed(uid) and re.fullmatch(r"(?:A4|AZO)\d{1,5}(?:\s+\d{2}\.\d{2}(?:\.\d{4})?)?", text, re.I):
        await _portal_fetch(update, text)
        return
    if not text.startswith("/"):
        await handle_text(update, context)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not _is_allowed(user.id):
        return
    msg = update.effective_message
    if not msg:
        return
    text = (msg.text or "").strip()
    if not text:
        return

    if ofp_text.looks_like_ofp(text):
        if user.id in PHOTO_STATES:
            await msg.reply_text("Дождись обработки предыдущего альбома.")
            return
        if await _allow_expensive(update, "album"):
            status = await msg.reply_text("Читаю OFP…")
            async with OCR_LIMIT:
                await _preview_ofp(update, text, status)
        return

    state=PHOTO_STATES.get(user.id)
    if state and not state.get("cancelled") and not _get_pending(user.id):
        params=_confirmation_params(text)
        if params:
            state["params"] = _merge_route_params(state.get("params"), text)
            await msg.reply_text("Параметры приняты:\n" + _route_param_status(state["params"]) +
                                 "\nДождись карты и проверь маршрут.")
        else:
            await msg.reply_text("Пока распознаю маршрут. Можно прислать время UTC и эшелон: 1010 340 или 340 1010.")
        return

    pending = _get_pending(user.id)
    if pending:
        low=text.lower()
        if low in {"нет","no","отмена","не надо"}:
            PENDING_ROUTE_CONFIRM.pop(user.id,None)
            await msg.reply_text("Не сохранил маршрут. Пришли исправленный альбом.")
            return
        explicit=low in {"да","ок","ok","yes","заменить","подтверждаю"} or low.startswith("да ")
        supplied=text[3:].strip() if low.startswith("да ") else (None if explicit else text)
        params=_confirmation_params(supplied)
        if supplied and not params:
            await msg.reply_text("Проверь карту. Напиши «да 10:10 FL340», «10:10 FL340» или «нет».")
            return
        pending["caption"] = _merge_route_params(pending.get("caption"), supplied)
        if explicit or (params and params.get("dep_hm")):
            PENDING_ROUTE_CONFIRM.pop(user.id,None)
            await _apply_saved_route(update,user.id,pending,caption=pending.get("caption"))
            return
        await msg.reply_text(_route_param_status(pending.get("caption"), pending["cruise_fl"]) +
                             "\nПроверь карту и нажми «Маршрут верный» или укажи время UTC (например 1010).")
        return

    coord_seq = _parse_coord_sequence(text)
    if coord_seq:
        if len(coord_seq) >= 2:
            dep_icao = coord_seq[0][0].upper()
            arr_icao = coord_seq[-1][0].upper()
            route_str_seq = " ".join(c[0] for c in coord_seq)

            parsed_meta = _parse_flight_params(text, strict=False) or {}
            prev_sess = _get_session(user.id) or {}
            p_date = parsed_meta.get("dep_date") or _parse_iso_date(prev_sess.get("dep_date"))
            p_hm = parsed_meta.get("dep_hm") or prev_sess.get("dep_hm")
            p_fl = parsed_meta.get("cruise_fl") or prev_sess.get("cruise_fl") or 320

            await asyncio.to_thread(_append_custom_points, coord_seq, user.id)

            same_route=(prev_sess.get("dep"),prev_sess.get("arr"))==(dep_icao,arr_icao)
            speed_c = (prev_sess.get("speed_c") or {}) if same_route else {}
            alt_c = (prev_sess.get("alt_c") or {}) if same_route else {}
            duration_min = prev_sess.get("duration_min") if same_route else None

            if ICAO_RE.fullmatch(dep_icao) and ICAO_RE.fullmatch(arr_icao) and dep_icao != arr_icao:
                try:
                    await asyncio.to_thread(
                        route_db.save_route,
                        db_path=_user_db_path(user.id),
                        dep_icao=dep_icao,
                        arr_icao=arr_icao,
                        route_str=route_str_seq,
                        cruise_fl=int(p_fl),
                        duration_min=duration_min,
                        route_points=coord_seq,
                        speed_constraints_kt=speed_c,
                        alt_constraints_ft=alt_c,
                    )
                except Exception:
                    logger.exception("Ошибка сохранения маршрута по координатам")
                    await msg.reply_text("Не удалось сохранить маршрут; проверь базу.")
                    return

            sel_date = p_date or _today_utc()
            _set_session(user.id, {
                "dep": dep_icao,
                "arr": arr_icao,
                "route_str": route_str_seq,
                "cruise_fl": int(p_fl),
                "dep_date": sel_date.isoformat(),
                "dep_hm": p_hm,
                "duration_min": duration_min,
                "route_points": coord_seq,
                "speed_c": speed_c,
                "alt_c": alt_c,
            })

            if p_hm is None:
                kb = _build_route_card_keyboard(dep_icao, arr_icao, sel_date, int(p_fl), None)
                await msg.reply_text(
                    f"Маршрут по координатам сохранён: {dep_icao} → {arr_icao} ({len(coord_seq)} точек).\n"
                    f"Напиши время вылета UTC (например 1620 или 16:20) или эшелон (350/FL350).",
                    reply_markup=kb,
                )
                return

            hh, mm = p_hm
            dep_utc, arr_utc = _build_dep_arr_utc(hh, mm, dep_date=sel_date, duration_min=None)
            await _run_and_send_weather(
                update,
                route_str=route_str_seq,
                cruise_fl=int(p_fl),
                dep_utc=dep_utc,
                arr_utc=arr_utc,
                route_points=coord_seq,
                speed_c=speed_c,
                alt_c=alt_c,
            )
            return
        else:
            await asyncio.to_thread(_append_custom_points, coord_seq, user.id)
            sess = _get_session(user.id)
            if sess and sess.get("route_str") and sess.get("dep") and sess.get("arr"):
                merged = _merge_route_points(sess.get("route_points"), coord_seq)
                sess["route_points"] = merged
                _set_session(user.id, sess)
                await asyncio.to_thread(
                    route_db.save_route,
                    db_path=_user_db_path(user.id),
                    dep_icao=sess["dep"],
                    arr_icao=sess["arr"],
                    route_str=sess["route_str"],
                    cruise_fl=sess.get("cruise_fl", 320),
                    duration_min=sess.get("duration_min"),
                    route_points=merged,
                    speed_constraints_kt=sess.get("speed_c"),
                    alt_constraints_ft=sess.get("alt_c"),
                )
                if sess.get("dep_hm"):
                    hh, mm = sess["dep_hm"]
                    sel_date = _parse_iso_date(sess.get("dep_date"))
                    dep_utc, arr_utc = _build_dep_arr_utc(
                        hh, mm, dep_date=sel_date, duration_min=None
                    )
                    await _run_and_send_weather(
                        update,
                        route_str=sess["route_str"],
                        cruise_fl=int(sess.get("cruise_fl", 320)),
                        dep_utc=dep_utc,
                        arr_utc=arr_utc,
                        route_points=merged,
                        speed_c=sess.get("speed_c"),
                        alt_c=sess.get("alt_c"),
                    )
                    return
            await msg.reply_text(
                f"Сохранил точку {coord_seq[0][0]} в custom_points.csv."
            )
            return

    coords = _parse_coords_block(text)
    if coords:
        await asyncio.to_thread(_append_custom_points, coords, user.id)
        sess = _get_session(user.id)
        if sess and sess.get("route_str") and sess.get("dep") and sess.get("arr"):
            merged = _merge_route_points(sess.get("route_points"), coords)
            sess["route_points"] = merged
            _set_session(user.id, sess)
            await asyncio.to_thread(
                route_db.save_route,
                db_path=_user_db_path(user.id),
                dep_icao=sess["dep"],
                arr_icao=sess["arr"],
                route_str=sess["route_str"],
                cruise_fl=sess.get("cruise_fl", 320),
                duration_min=sess.get("duration_min"),
                route_points=merged,
                speed_constraints_kt=sess.get("speed_c"),
                alt_constraints_ft=sess.get("alt_c"),
            )
            if sess.get("dep_hm"):
                hh, mm = sess["dep_hm"]
                sel_date = _parse_iso_date(sess.get("dep_date"))
                dep_utc, arr_utc = _build_dep_arr_utc(
                    hh, mm, dep_date=sel_date, duration_min=None
                )
                await _run_and_send_weather(
                    update,
                    route_str=sess["route_str"],
                    cruise_fl=int(sess.get("cruise_fl", 320)),
                    dep_utc=dep_utc,
                    arr_utc=arr_utc,
                    route_points=merged,
                    speed_c=sess.get("speed_c"),
                    alt_c=sess.get("alt_c"),
                )
                return
        await msg.reply_text(
            f"Сохранил {len(coords)} точек в базу custom_points.csv. Теперь можно запускать маршрут!"
        )
        return

    parsed = _parse_flight_params(text, strict=True)
    if parsed is not None:
        dep_icao = parsed["dep_icao"]
        arr_icao = parsed["arr_icao"]
        p_date = parsed["dep_date"]
        p_hm = parsed["dep_hm"]
        p_fl = parsed["cruise_fl"]

        if dep_icao and arr_icao:
            rec = await asyncio.to_thread(route_db.get_route, dep_icao, arr_icao, db_path=_user_db_path(user.id))
            if not rec:
                _set_session(user.id, {
                    "dep": dep_icao,
                    "arr": arr_icao,
                    "route_str": None,
                    "cruise_fl": p_fl or 320,
                    "dep_date": p_date.isoformat() if p_date else _today_utc().isoformat(),
                    "dep_hm": p_hm,
                    "duration_min": None,
                    "route_points": None,
                    "speed_c": {},
                    "alt_c": {},
                })
                await msg.reply_text(
                    f"Маршрута {dep_icao} → {arr_icao} пока нет в базе.\n"
                    f"Скинь скриншот OFP/плана (или маршрут с координатами), и я сохраню его на будущее."
                )
                return

            cruise_fl = int(p_fl) if p_fl is not None else int(rec.get("cruise_fl", 320))
            duration_min = rec.get("duration_min")
            route_points = route_db.to_tuple_points(rec)
            alt_c = route_db.to_alt_constraints(rec)
            speed_c = rec.get("speed_constraints_kt") or {}

            if p_fl is not None and p_fl != rec.get("cruise_fl"):
                await asyncio.to_thread(
                    route_db.save_route,
                    db_path=_user_db_path(user.id),
                    dep_icao=dep_icao,
                    arr_icao=arr_icao,
                    route_str=rec["route_str"],
                    cruise_fl=cruise_fl,
                    duration_min=duration_min,
                    route_points=route_points,
                    speed_constraints_kt=speed_c,
                    alt_constraints_ft=alt_c,
                )

            if p_hm is None:
                prev_d = p_date or _today_utc()
                _set_session(user.id, {
                    "dep": dep_icao,
                    "arr": arr_icao,
                    "route_str": rec["route_str"],
                    "cruise_fl": cruise_fl,
                    "dep_date": prev_d.isoformat(),
                    "dep_hm": None,
                    "duration_min": duration_min,
                    "route_points": route_points,
                    "speed_c": speed_c,
                    "alt_c": alt_c,
                })
                await _send_route_map_card(msg, user.id, dep_icao, arr_icao, preserve_time=True)
                return

            hh, mm = p_hm
            _set_session(user.id, {
                "dep": dep_icao,
                "arr": arr_icao,
                "route_str": rec["route_str"],
                "cruise_fl": cruise_fl,
                "dep_date": (p_date or _today_utc()).isoformat(),
                "dep_hm": (hh, mm),
                "duration_min": duration_min,
                "route_points": route_points,
                "speed_c": speed_c,
                "alt_c": alt_c,
            })
            dep_utc, arr_utc = _build_dep_arr_utc(hh, mm, dep_date=p_date or _today_utc(), duration_min=None)
            await _run_and_send_weather(
                update,
                route_str=rec["route_str"],
                cruise_fl=cruise_fl,
                dep_utc=dep_utc,
                arr_utc=arr_utc,
                route_points=route_points,
                speed_c=speed_c,
                alt_c=alt_c,
            )
            return

        sess = _get_session(user.id)
        if not sess or not sess.get("route_str"):
            await msg.reply_text(
                "Нет активного маршрута. Выбери его через /routes или напиши например: LLBG URMM 1620 330"
            )
            return

        if p_date is not None:
            sess["dep_date"] = p_date.isoformat()
        if p_hm is not None:
            sess["dep_hm"] = p_hm
        if p_fl is not None:
            sess["cruise_fl"] = int(p_fl)
            if sess.get("dep") and sess.get("arr"):
                await asyncio.to_thread(
                    route_db.save_route,
                    db_path=_user_db_path(user.id),
                    dep_icao=sess["dep"],
                    arr_icao=sess["arr"],
                    route_str=sess["route_str"],
                    cruise_fl=int(p_fl),
                    duration_min=sess.get("duration_min"),
                    route_points=sess.get("route_points"),
                    speed_constraints_kt=sess.get("speed_c"),
                    alt_constraints_ft=sess.get("alt_c"),
                )
        _set_session(user.id, sess)

        sel_date = _parse_iso_date(sess.get("dep_date"))
        if sess.get("dep_hm") is None:
            kb = _build_route_card_keyboard(
                sess["dep"], sess["arr"], sel_date, int(sess.get("cruise_fl", 320)), None
            )
            await msg.reply_text(
                f"Активный маршрут {sess['dep']} → {sess['arr']} | FL{int(sess.get('cruise_fl', 320))} | "
                f"дата {_fmt_date_ru(sel_date)}.\n"
                f"Теперь отправь время вылета UTC (например 1620 или 16:20).",
                reply_markup=kb,
            )
            return

        hh, mm = sess["dep_hm"]
        dep_utc, arr_utc = _build_dep_arr_utc(
            hh, mm, dep_date=sel_date, duration_min=None
        )
        await _run_and_send_weather(
            update,
            route_str=sess["route_str"],
            cruise_fl=int(sess.get("cruise_fl", 320)),
            dep_utc=dep_utc,
            arr_utc=arr_utc,
            route_points=sess.get("route_points"),
            speed_c=sess.get("speed_c"),
            alt_c=sess.get("alt_c"),
        )
        return

    await msg.reply_text(
        "Не понял формат. Примеры:\n"
        "• /routes — открыть список маршрутов и карту GPS\n"
        "• LLBG URMM 22.12 1620 330 (или 16:20 FL330)\n"
        "• 1745 (время без двоеточия для текущего маршрута)\n"
        "• 350 или FL350 (эшелон для текущего маршрута)\n"
        "• 22.12 или завтра (дата для текущего маршрута)\n"
        "• или скинь скриншот OFP / плана с координатами."
    )


async def _process_photo_batch(update: Update, image_paths: list[str], caption: str | None) -> None:
    user = update.effective_user
    if not user or not update.effective_message:
        return

    PENDING_ROUTE_CONFIRM.pop(user.id,None)
    status_msg = await update.effective_message.reply_text(f"Получено изображений: {len(image_paths)}. Распознаю маршрут…")
    try:
        if ocr_parser is None:
            await status_msg.edit_text("Модуль ocr_parser.py не подключён.")
            return

        if hasattr(ocr_parser, "combine_flight_data"):
            known_db = await asyncio.to_thread(_user_point_db, user.id)
            parsed = await asyncio.to_thread(
                ocr_parser.combine_flight_data,
                image_paths,
                known_db,
                None,
            )
        elif hasattr(ocr_parser, "parse_flight_images"):
            parsed = await asyncio.to_thread(ocr_parser.parse_flight_images, image_paths)
        elif hasattr(ocr_parser, "parse_ofp_images"):
            parsed = await asyncio.to_thread(ocr_parser.parse_ofp_images, image_paths)
        elif hasattr(ocr_parser, "parse_image"):
            parsed = await asyncio.to_thread(ocr_parser.parse_image, image_paths[0])
        else:
            await status_msg.edit_text("В ocr_parser.py не найдена функция распознавания.")
            return
    except Exception as exc:
        logger.exception("Ошибка OCR")
        await status_msg.edit_text(f"Не удалось распознать скрин: {exc}")
        return
    finally:
        for p in image_paths:
            try:
                os.remove(p)
            except OSError:
                pass

    await _preview_parsed_route(update, parsed, caption, status_msg,
                                source_description=f"Распознано: {parsed.get('unique_screens',len(image_paths))} из {len(image_paths)} изображений.")


async def _preview_parsed_route(update: Update, parsed: dict, caption: str | None,
                                status_msg, *, source_description: str, is_ofp: bool = False):
    user = update.effective_user
    if not user or not update.effective_message:
        return
    extracted = _parse_route_points_from_ocr(parsed)
    if len(extracted or []) > 350:
        await status_msg.edit_text("Слишком много точек: максимум 350 на маршрут. Маршрут не сохранён.")
        return
    route_str=(parsed.get("route_str") or "").strip().upper()
    route_points=extracted
    dep_icao=(parsed.get("dep_code") or "").upper()
    arr_icao=(parsed.get("arr_code") or "").upper()
    warnings=parsed.get("warnings") or []
    debug = parsed.get("route_debug") or ""
    if not route_str or not dep_icao or not arr_icao or dep_icao==arr_icao:
        reason="\n".join(warnings) or "Не удалось определить границы или порядок маршрута."
        await status_msg.edit_text((f"Маршрут не сохранён. {source_description}\n{reason}\n\n{debug}")[:3500])
        return
    if warnings:
        await status_msg.edit_text(("Проверь скриншоты: " + "\n".join(warnings) +
            f"\n{source_description}\n{debug}\nМаршрут не сохранён. Перешли полный документ или весь альбом.")[:3500])
        return
    try:
        db=await asyncio.to_thread(_user_point_db,user.id)
        resolved=wx_core.resolve_route(route_str,db,route_points=route_points)
        if resolved[0]["name"]!=dep_icao or resolved[-1]["name"]!=arr_icao:
            raise ValueError("Нет границ маршрута.")
        route_points=[(p["name"],p["lat"],p["lon"]) for p in resolved]
        route_str=" ".join(p[0] for p in route_points)
    except Exception as exc:
        await status_msg.edit_text(f"Маршрут не сохранён: {exc}")
        return

    cruise_fl = int(parsed.get("cruise_fl") or 320)
    duration_min = parsed.get("duration_min") or parsed.get("trip_time_min")
    speed_c = parsed.get("speed_constraints_kt") or {}
    alt_c = parsed.get("alt_constraints_ft") or {}

    payload = {
        "dep_icao": dep_icao,
        "arr_icao": arr_icao,
        "route_str": route_str,
        "cruise_fl": cruise_fl,
        "duration_min": duration_min,
        "route_points": route_points,
        "speed_c": speed_c,
        "alt_c": alt_c,
        "dep_utc": parsed.get("dep_utc"),
        "caption": caption,
    }

    state=PHOTO_STATES.get(user.id,{})
    if state.get("cancelled"):
        await status_msg.edit_text("Распознавание отменено. Маршрут не сохранён.")
        return
    if state.get("params"):
        payload["caption"] = _merge_route_params(caption, state["params"])
    token=secrets.token_urlsafe(8)
    payload["token"]=token
    payload["created_ts"]=time.time()
    names=" → ".join(p[0] for p in route_points)
    computed_nm=sum(wx_core.haversine_nm(*a[1:],*b[1:]) for a,b in zip(route_points,route_points[1:]))
    header_nm=parsed.get("header_distance_nm")
    distance_line=f"Длина по координатам: {computed_nm:.0f} NM."
    if header_nm:
        distance_line+=f"\n{'OFP (план)' if is_ofp else 'SkyBAG (заголовок)'}: {header_nm:.0f} NM."
    if header_nm and abs(computed_nm-header_nm)>max(15,.08*header_nm):
        distance_line+=" (SID/STAR могут отличаться)"
    dep_time=parsed.get("dep_utc")
    arr_time=parsed.get("arr_utc")
    if is_ofp:
        eobt = parsed.get("eobt_utc")
        suggested = parsed.get("suggested_dep_utc")
        time_line = f"EOBT: {eobt:%H:%M} UTC" if eobt else "EOBT не найден."
        if suggested:
            time_line += f"; оценка времени взлёта: {suggested:%H:%M} UTC (EOBT + руление)."
        else:
            time_line += " Укажи время взлёта."
        if duration_min:
            time_line += f" Время полёта по OFP: {_fmt_duration(duration_min)}."
        if len(set(parsed.get("planned_levels", []))) > 1:
            time_line += " Эшелон по умолчанию — первый крейсерский; ступенчатые наборы не моделируются."
    else:
        time_line=f"Время на скринах: {dep_time or 'не найдено'} → {arr_time or 'не найдено'} (справочно)."
    try:
        # Draw from the exact sequence that will be saved and used in forecast.
        png_bytes,_=await asyncio.to_thread(_locked_saved_map,dep_icao,arr_icao,route_points,
                                             cruise_fl=None,duration_min=None)
        if state.get("cancelled"):
            await status_msg.edit_text("Распознавание отменено. Маршрут не сохранён.")
            return
        # The user may have sent parameters during map generation.
        if state.get("params"): payload["caption"] = _merge_route_params(caption, state["params"])
        flight = f"{parsed['flight']} | " if is_ofp else ""
        caption_text = (f"Проверь маршрут {flight}{dep_icao} → {arr_icao} ({len(route_points)} точек).\n"
                        f"{distance_line}\n\n"
                        + (time_line + "\n\n" if is_ofp else "")
                        + f"{_route_param_status(payload.get('caption'), cruise_fl)}\n\n")
        if (_confirmation_params(payload.get("caption")) or {}).get("dep_hm"):
            caption_text += "Если всё верно, нажми «Маршрут верный» для запуска."
            if is_ofp:
                caption_text += "\nИли напиши другое время взлёта UTC и эшелон: 1500 350 или 350 1500."
        else:
            caption_text += "Если маршрут верный, укажи время UTC и эшелон: 1010 340 или 340 1010. Можно также подтвердить кнопкой."
        bio=io.BytesIO(png_bytes)
        bio.name=f"{dep_icao}_{arr_icao}_preview.png"
        await update.effective_message.reply_photo(photo=bio,caption=caption_text,
                                                    reply_markup=_pending_keyboard(token))
    except Exception:
        logger.exception("Ошибка карты предварительного просмотра")
        await status_msg.edit_text("Не удалось построить карту проверки. Маршрут не сохранён. Пришли скрины заново.")
        return
    # No DB write until confirmation.
    if state.get("cancelled"): return
    if state.get("params"): payload["caption"] = _merge_route_params(caption, state["params"])
    for uid in list(PENDING_ROUTE_CONFIRM):
        _get_pending(uid)
    if len(PENDING_ROUTE_CONFIRM)>=500:
        PENDING_ROUTE_CONFIRM.pop(min(PENDING_ROUTE_CONFIRM,key=lambda uid:PENDING_ROUTE_CONFIRM[uid].get("created_ts",0)),None)
    PENDING_ROUTE_CONFIRM[user.id]=payload
    # Map + list: the map labels are intentionally sparse on long routes.
    prefix=f"{source_description}\n{distance_line}\n{time_line}\n"
    await status_msg.edit_text((prefix+names)[:4000])

async def _preview_ofp(update: Update, text: str, status_msg, caption: str | None = None):
    try:
        parsed = await asyncio.to_thread(ofp_text.parse_text, text)
    except ofp_text.OFPError as exc:
        await status_msg.edit_text(f"Маршрут не сохранён. {exc}")
        return
    await _preview_ofp_payload(update, parsed, status_msg, caption)


async def _preview_ofp_payload(update, parsed, status_msg, caption=None, source="OFP"):
    suggested = parsed.get("suggested_dep_utc")
    date_for_plan = suggested.date().isoformat() if suggested else parsed["date"]
    default = f"{date_for_plan} FL{parsed['cruise_fl']}"
    if suggested:
        default += f" {suggested:%H:%M}"
    if caption and not _confirmation_params(caption):
        await status_msg.edit_text("Не понял подпись. Пришли OFP без подписи или укажи время UTC и эшелон (1500 350).")
        return
    combined = _merge_route_params(default, caption)
    PENDING_ROUTE_CONFIRM.pop(update.effective_user.id, None)
    await _preview_parsed_route(update, parsed, combined, status_msg,
                                source_description=f"{source}: {parsed['flight']} · {parsed['date']}. Основной маршрут.",
                                is_ofp=True)


async def handle_ofp_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not _is_allowed(user.id) or not msg.document:
        return
    if user.id in PHOTO_STATES:
        await msg.reply_text("Дождись обработки предыдущего альбома.")
        return
    source = msg.document
    if (source.file_size or 0) > ofp_text.MAX_FILE_BYTES:
        await msg.reply_text("Максимальный размер OFP — 5 МБ.")
        return
    if not await _allow_expensive(update, "album"):
        return
    status = await msg.reply_text("Читаю OFP…")
    try:
        tg_file = await asyncio.wait_for(source.get_file(), timeout=30)
        blob = bytes(await asyncio.wait_for(tg_file.download_as_bytearray(), timeout=60))
        if len(blob) > ofp_text.MAX_FILE_BYTES:
            raise ofp_text.OFPError("Файл слишком большой (максимум 5 МБ).")
        is_pdf = (source.mime_type == "application/pdf" or
                  (source.file_name or "").lower().endswith(".pdf"))
        async with OCR_LIMIT:
            text = await asyncio.to_thread(ofp_text.extract_pdf if is_pdf else ofp_text.extract_txt, blob)
            # No file is written to persistent storage; only route geometry is saved after confirmation.
            await _preview_ofp(update, text, status, msg.caption)
    except ofp_text.OFPError as exc:
        await status.edit_text(f"Маршрут не сохранён. {exc}")
    except Exception:
        logger.error("Ошибка импорта OFP (без содержимого документа).")
        await status.edit_text("Не удалось прочитать OFP. Попробуй полный TXT или PDF с текстовым слоем.")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user=update.effective_user
    if not user or not _is_allowed(user.id): return
    msg=update.effective_message
    if not msg: return
    source=msg.photo[-1] if msg.photo else msg.document
    if not source: return
    if (source.file_size or 0)>MAX_IMAGE_BYTES:
        await msg.reply_text("Изображение слишком большое (максимум 12 МБ). Пришли обычное фото.")
        return
    mg_id=msg.media_group_id
    group_id=f"{msg.chat_id}:{mg_id}" if mg_id else f"{msg.chat_id}:single:{msg.message_id}"
    state=PHOTO_STATES.get(user.id)
    if state and (state["group_id"]!=group_id or state.get("processing")):
        if FLOOD_GATE.allow_warning(user.id):
            await msg.reply_text("Предыдущий альбом ещё обрабатывается. Дождись результата и пришли новый.")
        return
    if not state:
        if len(PHOTO_STATES)>=MAX_PHOTO_USERS:
            if FLOOD_GATE.allow_warning(user.id):
                await msg.reply_text("Сейчас много альбомов. Попробуй немного позже.")
            return
        if not await _allow_expensive(update, "album"):
            return
        state={"group_id":group_id,"processing":False,"cancelled":False,"params":None}
        PHOTO_STATES[user.id]=state
        PENDING_ROUTE_CONFIRM.pop(user.id,None)
    tmp_dir=os.path.join(tempfile.gettempdir(),"aviaweather_uploads")
    os.makedirs(tmp_dir,exist_ok=True)
    fd,path=tempfile.mkstemp(prefix=f"{user.id}_",suffix=".img",dir=tmp_dir)
    os.close(fd)
    def validate_image(p):
        from PIL import Image
        if os.path.getsize(p)>MAX_IMAGE_BYTES: raise ValueError("Размер")
        with Image.open(p) as im:
            if im.width*im.height>MAX_IMAGE_PIXELS: raise ValueError("Разрешение")
            im.verify()
    async def download():
        try:
            tg_file=await asyncio.wait_for(source.get_file(), timeout=30)
            await asyncio.wait_for(tg_file.download_to_drive(path), timeout=60)
            await asyncio.to_thread(validate_image,path)
            return path
        except Exception:
            logger.warning("Не удалось скачать или проверить изображение")
            try: os.remove(path)
            except OSError: pass
            return None
    entry=MEDIA_GROUPS.get(group_id)
    if not entry:
        entry={"items":[],"caption":msg.caption,"update":update,"task":None}
        MEDIA_GROUPS[group_id]=entry
    if len(entry["items"])>=10:
        try: os.remove(path)
        except OSError: pass
        return
    entry["items"].append((msg.message_id,asyncio.create_task(download())))
    if msg.caption:
        entry["caption"] = _merge_route_params(entry["caption"], msg.caption)
        state["params"] = _merge_route_params(state.get("params"), msg.caption)
    async def flush():
        try: await asyncio.sleep(MEDIA_GROUP_DEBOUNCE_SEC if mg_id else 0)
        except asyncio.CancelledError: return
        data=MEDIA_GROUPS.pop(group_id,None)
        if not data: return
        state["processing"]=True
        paths=[]
        try:
            items=sorted(data["items"],key=lambda item:item[0])
            paths=await asyncio.gather(*(task for _,task in items))
            if state.get("cancelled"): return
            if any(p is None for p in paths):
                await msg.reply_text("Не все изображения скачались или размер превышает лимит. Пришли альбом заново.")
                return
            async with OCR_LIMIT:
                if not state.get("cancelled"):
                    await _process_photo_batch(data["update"],paths,data["caption"])
        except Exception:
            logger.exception("Ошибка обработки альбома")
            await msg.reply_text("Не получилось обработать альбом. Попробуй снова.")
        finally:
            for p in paths:
                if p:
                    try: os.remove(p)
                    except OSError: pass
            if PHOTO_STATES.get(user.id) is state: PHOTO_STATES.pop(user.id,None)
    if entry["task"] and not entry["task"].done(): entry["task"].cancel()
    entry["task"]=asyncio.create_task(flush())


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN (или BOT_TOKEN) в .env")
    if not ALLOWED_USERS and not ALLOW_PUBLIC:
        raise RuntimeError("Укажи ALLOWED_USER_IDS в .env (числовой ID Telegram).")
    if ALLOW_PUBLIC and not ALLOWED_USERS and os.path.exists(route_db.DEFAULT_DB_PATH):
        raise RuntimeError("Укажи ALLOWED_USER_IDS владельца старой базы в .env перед публичным запуском.")
    if PORTAL_ENABLED:
        if not PORTAL_ALLOWED_USERS and not PORTAL_ADMIN_IDS:
            raise RuntimeError("Укажи PORTAL_ADMIN_IDS (администратор приглашений) или единственный ALLOWED_USER_IDS.")
        try:
            _portal_vault()
        except Exception:
            raise RuntimeError("PORTAL_SESSION_KEY отсутствует или неверен. Настрой ключ шифрования сессий.") from None
    storage_dir = os.getenv("DATA_DIR") or BASE_DIR
    os.makedirs(storage_dir, exist_ok=True)
    # Verify a real write, not just file permissions, before accepting requests.
    with tempfile.NamedTemporaryFile(prefix=".wx_check_", dir=storage_dir):
        pass
    if ocr_parser is None:
        logger.warning("OCR module unavailable; screenshots cannot be parsed.")
    else:
        try:
            logger.info("Tesseract OCR %s", ocr_parser.pytesseract.get_tesseract_version())
        except Exception:
            logger.warning("Tesseract not found. Install tesseract-ocr and English language data.")
    app = (Application.builder().token(BOT_TOKEN)
           .post_init(_portal_post_init).post_stop(_portal_post_stop)
           .post_shutdown(_portal_post_stop).build())
    async def on_error(update, context):
        logger.error("Ошибка обработки Telegram: %s",type(context.error).__name__)
    app.add_error_handler(on_error)
    app.add_handler(TypeHandler(Update, _anti_flood), group=-2)
    app.add_handler(CommandHandler("portal", cmd_portal, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("portal_invite", cmd_portal_invite, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("portal_users", cmd_portal_users, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("portal_revoke", cmd_portal_revoke, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("portal_logout", cmd_portal_logout, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("flight", cmd_flight, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("start", cmd_start,filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("help", cmd_help,filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("routes", cmd_routes,filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("date", cmd_date,filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("delroute", cmd_delroute,filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("cancel", cmd_cancel,filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & (filters.Document.PDF | filters.Document.FileExtension("txt") | filters.Document.FileExtension("pdf")), handle_ofp_document))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & (filters.PHOTO | filters.Document.IMAGE), handle_photo))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT, _dispatch_text))
    logger.info("AviaWeather %s | DATA_DIR=%s | anti-flood enabled", BOT_VERSION, os.getenv("DATA_DIR") or BASE_DIR)
    logger.info(
        "Бот запущен (доступ открыт: %s). Ожидание сообщений...",
        "публичный" if ALLOW_PUBLIC else f"ID={ALLOWED_USERS}",
    )
    app.run_polling(drop_pending_updates=True, allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
