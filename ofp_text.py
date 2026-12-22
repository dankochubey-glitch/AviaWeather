"""Parse text-layout OFPs, keeping only the main-route navigation data.

Never resolve missing waypoints from another route or append alternates.
An incomplete navlog is rejected instead of being saved.
"""
from __future__ import annotations

import io
import math
import re
from datetime import datetime, timedelta, timezone

MAX_TEXT = 1_000_000
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_PDF_PAGES = 60

HEADER = re.compile(
    r"START\s+OF\s+OFP\s*/\s*([A-Z0-9]+)\s*/\s*([A-Z]{4})\s+([A-Z]{4})\s*/\s*DATE\s+(\d{2}-\d{2}-\d{4})\s+TIME\s+(\d{4})",
    re.I,
)
TABLE = re.compile(r"\bAWY\s+ROUTE\s+LAT\s+MTK\s+DIST\s+FL\b", re.I)
LAT = re.compile(r"(?<![A-Z0-9])([NS])(\d{2})(\d{2}\.\d+)\b")
LON = re.compile(r"(?<![A-Z0-9])([EW])(\d{3})(\d{2}\.\d+)\b")
STOP = re.compile(r"GREAT\s+CIRCLE\s+DISTANCE|ROUTE\s+TO\s+THE\s+.*ALTERNATE|END\s+OF\s+OFP", re.I)
IDENT = re.compile(r"^[A-Z][A-Z0-9]{0,9}$")


class OFPError(ValueError):
    """Only fixed, non-sensitive diagnostic messages."""


def flight_key(value: str) -> str:
    name = value.strip().upper()
    if name.startswith("AZO") and name[3:].isdigit():
        return "A4" + name[3:]
    return name


def looks_like_ofp(text: str) -> bool:
    return bool(re.search(r"START\s+OF\s+OFP\s*/", text[:4000], re.I))


def _coordinate(match, limit: int) -> float:
    degrees, minutes = int(match[2]), float(match[3])
    if degrees > limit or not 0 <= minutes < 60 or (degrees == limit and minutes != 0):
        raise OFPError("Недопустимые градусы или минуты в координатах OFP.")
    return (degrees + minutes / 60) * (-1 if match[1] in ("S", "W") else 1)


def _distance(a, b):
    p, q = math.radians(a[1]), math.radians(b[1])
    dlat = q - p
    dlon = math.radians(b[2] - a[2])
    h = math.sin(dlat / 2)**2 + math.cos(p) * math.cos(q) * math.sin(dlon / 2)**2
    return 3440.065 * 2 * math.asin(min(1, math.sqrt(h)))


def _integer(token):
    if not token.isdigit():
        raise OFPError("Не удалось прочитать DIST/DTGO в таблице OFP.")
    return int(token)


def _minutes(pattern, text):
    m = re.search(pattern, text, re.I | re.M)
    if not m:
        return None
    h, mm = map(int, m.groups())
    if mm >= 60 or h > 23:
        raise OFPError("Некорректное время в OFP.")
    return h * 60 + mm


def _clock(value, day):
    try:
        return datetime.strptime(day + " " + value, "%d-%m-%Y %H%M").replace(tzinfo=timezone.utc)
    except ValueError:
        raise OFPError("Некорректная дата или время в OFP.") from None


def parse_text(text: str) -> dict:
    if len(text) > MAX_TEXT:
        raise OFPError("Документ OFP слишком большой.")
    up = text.upper().replace("\u00a0", " ").replace("\r", "")
    header = HEADER.search(up)
    if not header:
        raise OFPError("В документе не найден заголовок START OF OFP.")
    raw_flight, dep, arr, day, issue = header.groups()
    if dep == arr:
        raise OFPError("Одинаковые аэропорты в заголовке OFP.")
    issued = _clock(issue, day)
    table = TABLE.search(up, header.end())
    if not table:
        raise OFPError("Не найдена таблица координат основного маршрута OFP.")
    preamble = up[header.end():table.start()]
    fl = re.search(r"(?m)^\s*FL\s+(\d{3})([^\n]*)", preamble)
    if not fl or not 30 <= int(fl[1]) <= 380:
        raise OFPError("Не найден поддерживаемый крейсерский эшелон OFP.")
    levels = [int(fl[1])] + [int(x) for x in re.findall(r"\b(\d{3})\b", fl[2]) if 30 <= int(x) <= 380]
    eobt_match = re.search(r"\bEOBT\s*:\s*(\d{4})(?!\d)", preamble)
    eobt = _clock(eobt_match[1], day) if eobt_match else None
    taxi = _minutes(r"^\s*TAXI\s+(\d{2})[.:](\d{2})\b", preamble)
    trip = _minutes(r"^\s*TRIP\s+(?:FUEL\s+)?"+arr+r"\s+(\d{2})[.:](\d{2})\b", preamble)
    if trip is not None and not 0 < trip <= 1200:
        raise OFPError("Недопустимая длительность полёта в OFP.")
    # EOBT means off-block; never pass it off as actual takeoff.
    suggested = eobt + timedelta(minutes=taxi) if eobt is not None and taxi is not None else None
    rows = []
    pending = None
    departure_seen = False
    completed = False
    last_remaining = None
    for line in up[table.start():].splitlines():
        if STOP.search(line):
            break
        if not rows and re.search(r"\b"+dep+r"\b.*\bDEPART\b", line):
            departure_seen = True
        la, lo = LAT.search(line), LON.search(line)
        if la and lo:
            raise OFPError("Неизвестный формат строк координат OFP.")
        if la:
            if pending is not None:
                raise OFPError("В OFP отсутствует долгота одной из точек; нужен полный документ.")
            suffix = line[la.end():].split()
            leg = None if not rows else _integer(suffix[1]) if len(suffix) >= 2 else None
            if rows and leg is None:
                raise OFPError("Строка маршрута OFP обрезана.")
            pending = (_coordinate(la, 90), leg)
        elif lo:
            if pending is None:
                raise OFPError("В OFP отсутствует широта одной из точек.")
            latitude, leg = pending
            pending = None
            prefix = line[:lo.start()].split()
            suffix = line[lo.end():].split()
            if not rows:
                if not departure_seen or prefix or not suffix:
                    raise OFPError("Не удалось подтвердить начальную точку OFP.")
                if not suffix[0].isdigit():
                    raise OFPError("Нет начального DTGO в OFP.")
                remaining = int(suffix[0])
                if remaining <= 0:
                    raise OFPError("Некорректная длина основного маршрута OFP.")
                planned = remaining
                name = dep
            else:
                if len(suffix) < 2:
                    raise OFPError("Нет DTGO в строке OFP.")
                remaining = _integer(suffix[1])
                prefix = [x for x in prefix if not x.replace(".", "").isdigit()]
                if len(prefix) != 1:
                    raise OFPError("Не удалось однозначно определить название точки OFP.")
                name = prefix[0]
                if name.startswith("*"):
                    name = "FIR" + name[1:]
                elif name in {"TOC", "TOD"}:
                    name = "OFP" + name
                if not IDENT.fullmatch(name):
                    raise OFPError("Неизвестный формат имени точки OFP.")
                # Rounded NM can differ by one or two NM between rows.
                if remaining > last_remaining or abs(last_remaining - remaining - leg) > 2:
                    raise OFPError("Нарушена последовательность DIST/DTGO; нужен полный OFP.")
            pt = (name, latitude, _coordinate(lo, 180))
            if rows and _distance(rows[-1], pt) > (leg or 0) + max(3, (leg or 0) * 0.12):
                raise OFPError("Координаты одного участка не совпадают с расстоянием OFP.")
            rows.append(pt)
            if len(rows) > 350:
                raise OFPError("Слишком много точек: максимум 350.")
            last_remaining = remaining
            if remaining == 0:
                if name != arr:
                    raise OFPError("Последняя точка OFP не совпадает с аэропортом прилёта.")
                completed = True
                break
    if not completed or pending is not None or len(rows) < 2:
        raise OFPError("Основной маршрут OFP неполный: нет аэропорта прилёта с DTGO=0. Пришли полный файл.")
    # FIR entries often duplicate the next or preceding waypoint; do not
    # create artificial short legs when they are co-located. Distinct FIR
    # coordinates are retained as geometry anchors, not navigation fixes.
    points = []
    for i, p in enumerate(rows):
        if p[0].startswith("FIR") and (
            (i and _distance(rows[i-1], p) < 0.1) or
            (i+1 < len(rows) and _distance(p, rows[i+1]) < 0.1)
        ):
            continue
        points.append(p)
    return {
        "flight": flight_key(raw_flight), "dep_code": dep, "arr_code": arr,
        "date": issued.date().isoformat(), "issued_utc": issued,
        "eobt_utc": eobt, "taxi_minutes": taxi, "suggested_dep_utc": suggested,
        "trip_time_min": trip, "cruise_fl": levels[0], "planned_levels": levels,
        "route_points": points, "route_str": " ".join(p[0] for p in points),
        "header_distance_nm": planned,
    }


def extract_pdf(data: bytes) -> str:
    if len(data) > MAX_FILE_BYTES:
        raise OFPError("PDF слишком большой (максимум 5 МБ).")
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    if not data.startswith(b"%PDF-"):
        raise OFPError("Файл не является PDF.")
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted or not 1 <= len(reader.pages) <= MAX_PDF_PAGES:
            raise OFPError("PDF защищён или превышает 60 страниц.")
        parts = []
        size = 0
        for page in reader.pages:
            chunk = page.extract_text(extraction_mode="layout") or ""
            size += len(chunk)
            if size > MAX_TEXT:
                raise OFPError("Документ OFP слишком большой.")
            parts.append(chunk)
        return "\n".join(parts)
    except OFPError:
        raise
    except Exception:
        raise OFPError("Не удалось извлечь текст из PDF. Пришли текстовый OFP.") from None


def extract_txt(data: bytes) -> str:
    if len(data) > MAX_FILE_BYTES:
        raise OFPError("Файл слишком большой (максимум 5 МБ).")
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise OFPError("Не удалось прочитать TXT. Сохрани файл в UTF-8.")
