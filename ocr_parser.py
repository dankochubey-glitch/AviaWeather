from __future__ import annotations

import csv
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageOps
import pytesseract
from pytesseract import Output
from route_order import merge_pages

_WIN_TESS = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
if os.getenv("TESSERACT_CMD"):
    pytesseract.pytesseract.tesseract_cmd = os.environ["TESSERACT_CMD"]
elif os.name == "nt" and os.path.exists(_WIN_TESS):
    pytesseract.pytesseract.tesseract_cmd = _WIN_TESS

AIRWAY_RE = re.compile(r"^[A-Z]{1,2}\d{1,4}$")
ICAO_RE = re.compile(r"^[A-Z]{4}$")
APPROACH_FIX_RE = re.compile(r"^[A-Z]{2}\d{3}$")
FIX_RE = re.compile(r"^(?:[A-Z]{5}|[A-Z]{2}\d{3}|[A-Z]{3}\d{2}|[A-Z]{3,4})$")

HDR_FLT_RE = re.compile(
    r"\b([A-Z]{4})\s+(?:(?:[A-Z]{2,4}|[A-Z]\d)\s*)?(?:[A-Z]{2,4}|[A-Z]\d)\d{1,4}[A-Z]?\s+([A-Z]{4})\b"
)
OFP_PAIR_RE = re.compile(
    r"\bFLT\s+[A-Z0-9]+\s+([A-Z]{4})/[A-Z]{3,4}\s+TO\s+([A-Z]{4})/[A-Z]{3,4}\b"
)

STOP_WORDS = {
    "SID", "DCT", "STAR", "RNP", "FIR", "UIR", "ALTN", "MAX", "MIN",
    "NOTAM", "ROUTE", "BRIEF", "SPEED", "CHECK", "CLOSE", "GROUND",
    "CLOCK", "TAXI", "OUT", "APCH", "SELECT", "LOCAL", "TOTAL", "EXTRA",
    "FINAL", "DELAY", "TRACK", "NOTES", "CHART", "RADIO", "TIMER", "MORA",
    "DEPART", "FUEL", "USED", "NATO", "ATO", "TO", "FL", "CLB", "DSC",
    "WPT", "AWY", "LAT", "LONG", "FREQ", "TTK", "MTK", "DIST", "DTGO",
    "TDEV", "TAS", "MAC", "WS", "ET", "EST", "ETO", "NAME", "NAVLOG",
    "TIME", "GFS", "LRC", "NIL", "ACT", "MAPT", "SU95", "FDPA",
}

_OCR_GROUPS = (
    set("0O"),
    set("1IL"),
    set("2Z"),
    set("4A"),
    set("5S"),
    set("6G"),
    set("8B"),
    set("VY"),
    set("KX"),
    set("CG"),
    set("EF"),
)

_DIGIT_TRANS = str.maketrans({
    "O": "0",
    "o": "0",
    "I": "1",
    "l": "1",
    "|": "1",
    "B": "8",
})


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_nm = 3440.065
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r_nm * math.asin(min(1.0, math.sqrt(a)))


def _detect_dark(gray: Image.Image) -> bool:
    hist = gray.histogram()
    return sum(hist[:128]) > sum(hist[128:])


def _preprocess_full(gray: Image.Image, is_dark: bool) -> Image.Image:
    img = ImageOps.invert(gray) if is_dark else gray.copy()
    img = ImageOps.autocontrast(img, cutoff=0)
    w, h = img.size
    if w < 1600:
        img = img.resize((w * 2, h * 2), Image.Resampling.LANCZOS)
    return img


def _make_ocr_crop(
    gray: Image.Image,
    is_dark: bool,
    x0f: float,
    y0f: float,
    x1f: float,
    y1f: float,
) -> tuple[Image.Image, int, int, float, int]:
    fw, fh = gray.size
    x0 = max(0, int(round(x0f * fw)))
    y0 = max(0, int(round(y0f * fh)))
    x1 = min(fw, int(round(x1f * fw)))
    y1 = min(fh, int(round(y1f * fh)))
    crop = gray.crop((x0, y0, x1, y1))

    if is_dark:
        lut = [
            255 if p <= 55 else (0 if p >= 180 else int(round(255.0 * (180 - p) / 125.0)))
            for p in range(256)
        ]
        crop = crop.point(lut)
    else:
        crop = ImageOps.autocontrast(crop, cutoff=0)

    scale = 3.0 if crop.width < 550 else (2.0 if crop.width < 1100 else 1.0)
    if scale > 1.0:
        crop = crop.resize(
            (int(round(crop.width * scale)), int(round(crop.height * scale))),
            Image.Resampling.LANCZOS,
        )
    pad = 24
    crop = ImageOps.expand(crop, border=pad, fill=255)
    return crop, x0, y0, scale, pad


def _ocr_crop_words(
    gray: Image.Image,
    is_dark: bool,
    x0f: float,
    y0f: float,
    x1f: float,
    y1f: float,
    config: str,
) -> list[dict]:
    fw, fh = gray.size
    crop, x0, y0, scale, pad = _make_ocr_crop(gray, is_dark, x0f, y0f, x1f, y1f)
    data = pytesseract.image_to_data(crop, lang="eng", config=config, output_type=Output.DICT, timeout=30)

    words: list[dict] = []
    n = len(data["text"])
    for i in range(n):
        txt = (data["text"][i] or "").strip()
        if not txt:
            continue
        try:
            conf = int(float(str(data["conf"][i])))
        except (TypeError, ValueError):
            conf = -1
        if conf < 0:
            continue
        ww = int(data["width"][i])
        hh = int(data["height"][i])
        if ww <= 0 or hh <= 0:
            continue
        left = int(data["left"][i])
        top = int(data["top"][i])
        wx0 = x0 + (left - pad) / scale
        wy0 = y0 + (top - pad) / scale
        wx1 = x0 + (left + ww - pad) / scale
        wy1 = y0 + (top + hh - pad) / scale
        words.append({
            "text": txt,
            "x0f": wx0 / fw,
            "x1f": wx1 / fw,
            "cyf": 0.5 * (wy0 + wy1) / fh,
        })
    return words


def _ocr_crop_rows(
    gray: Image.Image,
    is_dark: bool,
    x0f: float,
    y0f: float,
    x1f: float,
    y1f: float,
    config: str,
) -> list[dict]:
    words = _ocr_crop_words(gray, is_dark, x0f, y0f, x1f, y1f, config)
    words.sort(key=lambda d: (d["cyf"], d["x0f"]))
    rows: list[dict] = []
    for wd in words:
        if rows and abs(wd["cyf"] - rows[-1]["cyf"]) <= 0.008:
            rows[-1]["words"].append(wd)
            rows[-1]["cyf"] = sum(x["cyf"] for x in rows[-1]["words"]) / len(rows[-1]["words"])
        else:
            rows.append({"cyf": wd["cyf"], "words": [wd]})

    out: list[dict] = []
    for r in rows:
        rw = sorted(r["words"], key=lambda d: d["x0f"])
        out.append({"cyf": r["cyf"], "text": " ".join(x["text"] for x in rw), "words": rw})
    return out


def _ocr_plain_text(gray: Image.Image, is_dark: bool) -> str:
    img = _preprocess_full(gray, is_dark)
    return pytesseract.image_to_string(img, lang="eng", config="--oem 3 --psm 6", timeout=30)


def _extract_header_airports(
    plain_text: str,
    known_db: dict[str, list[tuple[float, float]]] | None = None,
) -> tuple[str | None, str | None]:
    up = plain_text.upper()

    m_flt = OFP_PAIR_RE.search(up)
    if m_flt and all(c not in STOP_WORDS and (not known_db or c in known_db) for c in m_flt.groups()):
        return m_flt.group(1), m_flt.group(2)

    m_hdr = HDR_FLT_RE.search("\n".join(up.splitlines()[:5]))
    if m_hdr:
        dep, arr = m_hdr.group(1), m_hdr.group(2)
        if dep != arr and all(c not in STOP_WORDS and (not known_db or c in known_db) for c in (dep,arr)):
            return dep, arr

    head = "\n".join(up.splitlines()[:5])
    codes = [
        c for c in re.findall(r"\b([A-Z]{4})\b", head)
        if c not in STOP_WORDS and (not known_db or c in known_db)
    ]
    if len(codes) >= 2 and codes[0] != codes[1]:
        return codes[0], codes[1]

    if known_db:
        top_lines = " ".join(up.splitlines()[:6])
        codes2 = [
            c for c in re.findall(r"\b([A-Z]{4})\b", top_lines)
            if c not in STOP_WORDS and c in known_db
        ]
        if len(codes2) >= 2 and codes2[0] != codes2[1]:
            return codes2[0], codes2[1]

    return None, None


def _clean_route_line(raw: str) -> str:
    up = re.sub(r"[^A-Z0-9\s]", " ", raw.upper())
    tokens = [
        t for t in up.split()
        if len(t) >= 2 and t != "DCT" and not AIRWAY_RE.fullmatch(t)
    ]
    return " ".join(tokens)


def _route_point_tokens(route_str: str | None) -> list[str]:
    if not route_str:
        return []
    return [t for t in route_str.upper().split() if t != "DCT" and (not AIRWAY_RE.fullmatch(t) or APPROACH_FIX_RE.fullmatch(t))]


def _enforce_icao_bounds(
    tokens: list[str],
    dep_code: str | None,
    arr_code: str | None,
    known_db: dict[str, list[tuple[float, float]]] | None = None,
) -> tuple[str | None, str | None, str | None]:
    dep = dep_code.upper() if dep_code and ICAO_RE.fullmatch(dep_code.upper()) else None
    arr = arr_code.upper() if arr_code and ICAO_RE.fullmatch(arr_code.upper()) else None

    if known_db:
        if dep and dep not in known_db:
            dep = None
        if arr and arr not in known_db:
            arr = None

    seq = [t.upper() for t in tokens if t and t.upper() != "DCT"]
    if dep is None and seq and ICAO_RE.fullmatch(seq[0]) and (not known_db or seq[0] in known_db):
        dep = seq[0]
    if arr is None and seq and ICAO_RE.fullmatch(seq[-1]) and (not known_db or seq[-1] in known_db):
        arr = seq[-1]

    if not dep or not arr or dep == arr:
        return None, None, None

    if not seq or seq[0] != dep:
        seq.insert(0, dep)
    if seq[-1] != arr:
        seq.append(arr)

    dedup_seq: list[str] = []
    for t in seq:
        if not dedup_seq or dedup_seq[-1] != t:
            dedup_seq.append(t)

    if len(dedup_seq) < 2:
        return None, None, None
    return dep, arr, " ".join(dedup_seq)


def parse_ofp_text(
    text: str,
    known_db: dict[str, list[tuple[float, float]]] | None = None,
) -> dict:
    res: dict = {
        "date": None,
        "eobt": None,
        "trip_min": None,
        "cruise_fl": None,
        "route_str": None,
        "step_climbs": None,
        "dep_code": None,
        "arr_code": None,
    }
    up = text.upper()

    m_date = re.search(r"\b(\d{2})[./-](\d{2})[./-](\d{2,4})\b", up)
    if m_date:
        dd, mm, yy = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
        if yy < 100:
            yy += 2000
        try:
            date(yy, mm, dd)
            res["date"] = (yy, mm, dd)
        except ValueError:
            pass

    m_eobt = re.search(r"EOBT[:\s]*(\d{2})[:.]?(\d{2})Z?\b", up)
    if not m_eobt:
        m_eobt = re.search(r"\bTIME\s+(\d{2})[:.]?(\d{2})Z?\b", up)
    if m_eobt:
        hh, mm = int(m_eobt.group(1)), int(m_eobt.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            res["eobt"] = (hh, mm)

    m_trip = re.search(r"TRIP\s+(?:FUEL\s+)?[A-Z]{4}\s+(\d{2})[.:](\d{2})", up)
    if not m_trip:
        m_trip = re.search(r"\bTRIP\s+(\d{2})[.:](\d{2})\b", up)
    if m_trip:
        res["trip_min"] = int(m_trip.group(1)) * 60 + int(m_trip.group(2))

    m_fl = re.search(r"\bFL\s*(\d{3})([^\n]*)", up)
    if m_fl:
        res["cruise_fl"] = int(m_fl.group(1))
        tail = m_fl.group(2).strip()
        if tail:
            res["step_climbs"] = f"FL{m_fl.group(1)}{tail}"

    dep_hdr, arr_hdr = _extract_header_airports(up, known_db=known_db)
    if dep_hdr and arr_hdr:
        res["dep_code"] = dep_hdr
        res["arr_code"] = arr_hdr

    m_fms = re.search(
        r"(?:FMS\s+ROUTING|FLIGHT\s+PLAN\s+ROUTE)\s*:\s*\n?(.*?)"
        r"(?=\n\s*\n|\n\s*(?:ERA\s+|FL\s*\d{3}|TAKE\s*OFF|NAVLOG\b|ALTN\b|TRIP\b|DEST\b|AVG\b|DIST\b|FUEL\b|TOTAL\b|MIN\b|EXTRA\b|TAXI\b|FINAL\b|WIND\b)|\Z)",
        up,
        re.S,
    )
    if m_fms:
        raw_route = " ".join(m_fms.group(1).splitlines())
        cleaned = _clean_route_line(raw_route)
        if len(cleaned.split()) >= 2:
            res["route_str"] = cleaned

    return res


def _normalize_coord_text(text: str, map_digits: bool = False) -> str:
    s = (
        text.upper()
        .replace("’", "'")
        .replace("‘", "'")
        .replace("`", "'")
        .replace("′", "'")
        .replace("º", "°")
        .replace(",", ".")
    )
    if map_digits:
        s = s.translate(_DIGIT_TRANS)
    return s


def _parse_dm_chunk(text: str, is_lat: bool, map_digits: bool = False) -> float | None:
    s = _normalize_coord_text(text.strip(), map_digits=map_digits)
    hemi_cls = "NS" if is_lat else "EW"
    max_deg = 90 if is_lat else 180
    deg_lim = "1,2" if is_lat else "1,3"
    deg_glued = "2" if is_lat else "3"
    deg_glued_m = "2" if is_lat else "2,3"
    sep = r"[\s°ºo*'`.,:-]+"

    patterns = (
        rf"(?:^|[^A-Z])([{hemi_cls}])\s*([0-9]{{{deg_lim}}}){sep}([0-9]{{1,2}})\.([0-9])",
        rf"(?:^|[^A-Z])([{hemi_cls}])\s*([0-9]{{{deg_lim}}}){sep}([0-9]{{2}})[\s°ºo*'`.,:-]*([0-9])",
        rf"(?:^|[^A-Z])([{hemi_cls}])\s*([0-9]{{{deg_glued}}})([0-9]{{2}})\.([0-9])",
        rf"(?:^|[^A-Z])([{hemi_cls}])\s*([0-9]{{{deg_glued_m}}})[089]([0-9]{{2}})\.([0-9])",
        rf"(?:^|[^A-Z])([{hemi_cls}])\s*([0-9]{{{deg_glued}}})([0-9]{{2}})([0-9])(?:\D|$)",
    )
    for pat in patterns:
        m = re.search(pat, s)
        if not m:
            continue
        hemi = m.group(1)
        deg_s = m.group(2)
        min_s = f"{m.group(3)}.{m.group(4)}"
        try:
            deg = int(deg_s)
            mins = float(min_s)
        except ValueError:
            continue
        if not (0 <= deg <= max_deg and 0.0 <= mins < 60.0):
            continue
        val = deg + mins / 60.0
        if hemi in ("S", "W"):
            val = -val
        return round(val, 5)
    return None


def _is_bad_name_row(text: str) -> bool:
    low = text.lower()
    if re.search(r"(?:\d+\s*nm\b|\bnm\b|\bkt\b|\bkmh\b)", low) or "°" in text or "º" in text:
        return True
    toks = set(re.findall(r"[A-Z]+", text.upper()))
    if toks & {"DCT", "RNP", "SID", "STAR", "FIR", "UIR", "MORA", "GND"}:
        return True
    return False


def _normalize_ident_digits(tok: str) -> str:
    """MMO31 -> MM031, MMO3I -> MM031, B4SKA -> BASKA (только цифровая часть)."""
    if not tok or not any(c.isdigit() for c in tok):
        return tok
    m = re.match(r"^([A-Z]+?)([0-9OISB]{2,3})$", tok)
    if not m:
        return tok
    letters, tail = m.group(1), m.group(2)
    tail_fixed = (
        tail.replace("O", "0")
            .replace("I", "1")
            .replace("S", "5")
            .replace("B", "8")
    )
    return letters + tail_fixed


def _extract_ident(chunk_text: str) -> str | None:
    if _is_bad_name_row(chunk_text):
        return None
    tokens: list[str] = []
    for raw in chunk_text.strip().split():
        tok = re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", raw).upper()
        if not tok:
            continue
        tok_n = _normalize_ident_digits(tok)
        if not tok_n:
            continue
        if not (tok_n.isalpha() or re.fullmatch(r"[A-Z]{2,4}\d{2,3}", tok_n)):
            continue
        if tok_n in STOP_WORDS:
            continue
        if FIX_RE.fullmatch(tok_n):
            tokens.append(tok_n)
    if not tokens:
        return None
    for t in tokens:
        if ICAO_RE.fullmatch(t):
            return t
    for t in tokens:
        if re.fullmatch(r"[A-Z]{2,4}\d{2,3}", t):
            return t
    return tokens[0]


def _pair_lat_lon_rows(coord_rows: list[dict], map_digits: bool = False) -> list[tuple[float, float, float, float]]:
    lats: list[tuple[float, float]] = []
    lons: list[tuple[float, float]] = []
    for r in coord_rows:
        lv = _parse_dm_chunk(r["text"], is_lat=True, map_digits=map_digits)
        if lv is not None:
            lats.append((r["cyf"], lv))
        ov = _parse_dm_chunk(r["text"], is_lat=False, map_digits=map_digits)
        if ov is not None:
            lons.append((r["cyf"], ov))

    pairs: list[tuple[float, float, float, float]] = []
    used_lon_idx: set[int] = set()
    for idx, (ly, lv) in enumerate(lats):
        next_ly = lats[idx + 1][0] if idx + 1 < len(lats) else 1.1
        best_lon_i = None
        best_oy = None
        best_ov = None
        for lon_i, (oy, ov) in enumerate(lons):
            if lon_i in used_lon_idx:
                continue
            dy = oy - ly
            if -0.010 <= dy <= 0.090 and oy < next_ly:
                best_lon_i = lon_i
                best_oy = oy
                best_ov = ov
                break
        if best_lon_i is not None and best_oy is not None and best_ov is not None:
            used_lon_idx.add(best_lon_i)
            pairs.append((ly, best_oy, lv, best_ov))
    return pairs


def _detect_screen_kind(plain_upper: str) -> str:
    has_ofp_summary = any(
        k in plain_upper
        for k in ("FMS ROUTING", "FLIGHT PLAN ROUTE", "TRIP FUEL", "EOBT", "MIN FUEL MAPT", "TOTAL RESERVES")
    )
    has_navlog = (
        ("AWY" in plain_upper and ("LAT" in plain_upper or "LONG" in plain_upper))
        or ("NAVLOG ROUTE" in plain_upper and "WPT" in plain_upper)
        or (
            len(re.findall(r"\b[NS]\d{4}\.\d\b", plain_upper)) >= 2
            and len(re.findall(r"\b[EW]\d{5}\.\d\b", plain_upper)) >= 2
        )
    )
    if has_navlog and not has_ofp_summary:
        return "navlog"
    if has_ofp_summary:
        return "ofp_summary"
    return "route_screen"


def _extract_right_distances(gray: Image.Image, is_dark: bool) -> list[tuple[float, float]]:
    dist_rows = _ocr_crop_rows(
        gray, is_dark, 0.80, 0.13, 0.99, 0.97,
        config="--oem 3 --psm 6 -c tessedit_char_whitelist=0123456789nmNM./|",
    )
    dists: list[tuple[float, float]] = []
    for r in dist_rows:
        txt = r["text"].upper().replace("NM", " ").replace("|", " ").replace("/", " ")
        m = re.search(r"\b(\d{1,4}(?:\.\d)?)\b", txt)
        if not m:
            continue
        val = float(m.group(1))
        if 0.0 <= val <= 5000.0:
            dists.append((r["cyf"], val))
    return dists


def parse_navlog_image(
    gray: Image.Image,
    is_dark: bool,
    plain_text: str = "",
    known_db: dict[str, list[tuple[float, float]]] | None = None,
) -> dict:
    full_rows = _ocr_crop_rows(gray, is_dark, 0.04, 0.14, 0.96, 0.93, config="--oem 3 --psm 6")

    cut_y = 1.0
    for r in full_rows:
        up_r = r["text"].upper()
        if "NAVLOG ROUTE TO THE 1ST ALTERNATE" in up_r or "1ST ALTERNATE" in up_r:
            cut_y = r["cyf"]
            break
    rows = [r for r in full_rows if r["cyf"] < cut_y]

    coord_rows: list[dict] = []
    name_candidates: list[tuple[float, str]] = []
    awy_candidates: list[tuple[float, str]] = []
    fl_values: list[int] = []

    for r in rows:
        up_r = r["text"].upper()
        if "AWY" in up_r and "LAT" in up_r:
            continue
        if "GREAT CIRCLE DISTANCE" in up_r:
            continue

        for m_fl in re.finditer(r"\b(1[0-9]{4}|2[0-9]{4}|3[0-9]{4}|4[0-9]{4})\b", up_r):
            fl_values.append(int(m_fl.group(1)) // 100)

        if (
            _parse_dm_chunk(r["text"], is_lat=True, map_digits=True) is not None
            or _parse_dm_chunk(r["text"], is_lat=False, map_digits=True) is not None
        ):
            coord_rows.append(r)

        for w in r["words"]:
            tok = re.sub(r"[^A-Z0-9]", "", w["text"].upper())
            if not tok or tok in STOP_WORDS:
                continue
            if AIRWAY_RE.fullmatch(tok):
                awy_candidates.append((r["cyf"], tok))
            elif FIX_RE.fullmatch(tok) and not ICAO_RE.fullmatch(tok):
                if 0.14 <= w["x0f"] <= 0.36:
                    name_candidates.append((r["cyf"], tok))
            elif ICAO_RE.fullmatch(tok) and tok not in {"DEPART", "URRV", "LTBB", "LTAA", "UKBB"}:
                if 0.14 <= w["x0f"] <= 0.36:
                    name_candidates.append((r["cyf"], tok))

    pairs = _pair_lat_lon_rows(coord_rows, map_digits=True)
    points: list[tuple[str, float, float, float | None]] = []
    route_items: list[str] = []

    for ly, oy, lv, ov in pairs:
        mid_y = 0.5 * (ly + oy)
        best_ident = None
        best_dy = 999.0
        for ny, ident in name_candidates:
            if ny > oy + 0.015:
                continue
            dy = abs(ny - mid_y)
            if dy <= 0.045 and dy < best_dy:
                best_dy = dy
                best_ident = ident
        if not best_ident:
            continue

        best_awy = None
        best_awy_dy = 999.0
        for ay, awy in awy_candidates:
            if ay <= ly + 0.010 and (ly - ay) <= 0.045:
                dy = ly - ay
                if dy < best_awy_dy:
                    best_awy_dy = dy
                    best_awy = awy

        points.append((best_ident, lv, ov, None))
        if best_awy and (not route_items or route_items[-1] != best_awy):
            route_items.append(best_awy)
        if not route_items or route_items[-1] != best_ident:
            route_items.append(best_ident)

    dep_hdr, arr_hdr = _extract_header_airports(plain_text, known_db=known_db)
    cruise_fl = max(fl_values) if fl_values else None
    route_str = " ".join(route_items) if len(route_items) >= 2 else None

    return {
        "dep_code": dep_hdr,
        "arr_code": arr_hdr,
        "cruise_fl": cruise_fl,
        "route_str": route_str,
        "points": points,
        "debug": f"navlog пар: {len(points)}, имён: {len(name_candidates)}",
    }


def parse_route_screen_crops(gray: Image.Image, is_dark: bool) -> dict:
    """SkyBAGPro: match coordinates, name and distance by actual row position."""
    names = _ocr_crop_rows(gray, is_dark, .09, .145, .38, 1, "--oem 3 --psm 6")
    coords = _ocr_crop_rows(gray, is_dark, .59, .145, .80, 1,
                            "--oem 3 --psm 6 -c tessedit_char_whitelist=NSEW0123456789.°")
    dist_rows = _ocr_crop_rows(gray, is_dark, .80, .145, .995, 1, "--oem 3 --psm 6")
    # Require latitude and longitude to form a close pair; reject mismatched rows.
    pairs = [p for p in _pair_lat_lon_rows(coords, map_digits=True) if 0 <= p[1]-p[0] < .035]
    idents, airport_rows = [], []
    for r in names:
        txt = r["text"].upper().strip(" |~_~—-")
        airport = re.match(r"^([A-Z]{4})\s+([A-Z]{3})(?:\s|$)", txt)
        if airport:
            airport_rows.append((r["cyf"], airport.group(1)))
        # A two-letter navaid with printed frequency is valid (e.g. BT 353.0).
        freq = re.match(r"^([A-Z]{2,3})\s+\d{3}\.\d", txt)
        ident = freq.group(1) if freq else _extract_ident(txt)
        if ident:
            idents.append((r["cyf"], ident))
    # Cross-check the narrow waypoint column independently. In compressed
    # images the full-column OCR may drop a name or its coordinate entirely.
    narrow = _ocr_crop_rows(gray, is_dark, .103, .145, .25, 1, "--oem 3 --psm 6")
    expected_names = []
    for r in names + narrow:
        txt = r["text"].upper().strip(" |~_~—-")
        first = txt.split()[0] if txt.split() else ""
        name = _normalize_ident_digits(first)
        if not (re.fullmatch(r"[A-Z]{5}|[A-Z]{2}\d{3}|[A-Z]{3}\d{2}", name)
                or re.match(r"^[A-Z]{2,3}\s+\d{3}\.\d", txt)):
            continue
        if name in STOP_WORDS: continue
        y = r["cyf"]
        # A visible leg/course immediately above confirms this is a route row.
        if not any(.010 < y-q["cyf"] < .048 and re.search(r"\d{1,3}[°º]", q["text"])
                   for q in names+narrow):
            continue
        if any(abs(y-ny)<.012 for ny,_ in airport_rows): continue
        if any(abs(y-ny)<.012 for ny,_ in expected_names): continue
        nearby = [(abs(y-ny), i) for i,(ny,_) in enumerate(idents) if abs(y-ny)<.012]
        if nearby:
            _, i = min(nearby)
            y,name=idents[i]  # retain first-pass reading when available
        else:
            idents.append((y,name))
        expected_names.append((y,name))

    recovered = []
    missing_names = []
    for y,name in expected_names:
        if any(abs(y-ly)<.024 for ly,_,_,_ in pairs):
            continue
        # The last row may be cropped by the viewport. It must appear on
        # another overlapping page before the combined route can be saved.
        rows = _ocr_crop_rows(gray,is_dark,.615,max(.145,y-.010),.78,min(1,y+.034),
                             "--oem 3 --psm 6 -c tessedit_char_whitelist=NSEW0123456789.°")
        candidates=[q for q in _pair_lat_lon_rows(rows, map_digits=True)
                    if abs(q[0]-y)<.019 and 0<=q[1]-q[0]<.025
                    and not any(abs(q[0]-old[0])<.010 or abs(q[1]-old[1])<.010 for old in pairs)]
        if len(candidates)==1:
            pairs.append(candidates[0])
            recovered.append(name)
        else:
            missing_names.append(name)
    pairs.sort(key=lambda q:q[0])
    # The header distance is informational; never scale actual legs to fit it.
    header_rows = _ocr_crop_rows(gray, True, .42, .022, .56, .044, "--oem 3 --psm 7")
    header_distances = [int(m[1]) for r in header_rows
                        if (m:=re.search(r"\b(\d{1,5})\s*NM\b",r["text"],re.I))]
    header_distance_nm=header_distances[0] if len(header_distances)==1 else None
    distance_pairs, times, speed_rows = [], [], []
    def nm_word(txt):
        m=re.search(r"([0-9OIL]{1,4})\s*[NM]{2}",txt.upper())
        if not m: return None
        return float(m[1].translate(str.maketrans("OIL","011")))
    for r in dist_rows:
        txt = r["text"].upper()
        left=right=None
        for word in r["words"]:
            num=nm_word(word["text"])
            if num is not None:
                if .80 <= word["x0f"] < .89: left=num
                elif .91 <= word["x0f"] < .98: right=num
        if left is not None or right is not None:
            distance_pairs.append((r["cyf"],left,right))
        t = re.search(r"\b(\d{2}):(\d{2})\b",txt)
        if t and 0 <= int(t[1]) < 24 and 0 <= int(t[2]) < 60:
            times.append((r["cyf"], (int(t[1]), int(t[2]))))
        sp = re.search(r"(?:MAX\s*)?(\d{2,3})\s*KT",txt)
        if sp and 100<=int(sp[1])<=400:
            speed_rows.append((r["cyf"],float(sp[1])))
    sums=[left+right for _,left,right in distance_pairs if left is not None and right is not None]
    total=None
    if len(sums)>=2:
        # Pick the most-supported sum; rounded values vary slightly between rows.
        center=max(sums,key=lambda v:sum(abs(v-x)<=3 for x in sums))
        close=[v for v in sums if abs(v-center)<=3]
        if len(close)>=2:
            total=sorted(close)[len(close)//2]
    distances=[]
    for y,left,right in distance_pairs:
        if total is None:
            if left is not None: distances.append((y,left))
        elif left is not None and right is not None and abs(left+right-total)<=5:
            distances.append((y,left))
        elif right is not None and 0<=right<=total and (left is None or left>total):
            distances.append((y,total-right))
        elif left is not None and 0<=left<=total and (right is None or right>total):
            distances.append((y,left))
        # If both columns were recognized but inconsistent, omit anchor instead of inventing an order.
    # Per-leg distance is useful for detecting OCR coordinate typos, also on SID/STAR.
    leg_rows=[]
    for r in names:
        if re.search(r"\d{1,3}[°º]",r["text"]):
            m=re.search(r"\b(\d{1,3})\s*nm",r["text"],re.I)
            if m and int(m[1])>0: leg_rows.append((r["cyf"],float(m[1])))
    points, speed, alt, used_names = [], {}, {}, set()
    point_rows=[]
    for ly, oy, lv, ov in pairs:
        matches = [(abs(ny-ly),i,ident) for i,(ny,ident) in enumerate(idents)
                   if i not in used_names and abs(ny-ly) < .024]
        if not matches:
            continue
        _, i, name = min(matches)
        used_names.add(i)
        mid = (ly+oy)/2
        close = [(abs(y-mid),v) for y,v in distances if abs(y-mid)<.019]
        remaining = min(close)[1] if close else None
        points.append((name, lv, ov, remaining))
        point_rows.append((ly,oy))
        caps = [(abs(y-mid),v) for y,v in speed_rows if abs(y-mid)<.02]
        if caps: speed[name]=min(caps)[1]
    # Retry a suspicious coordinate using tightly cropped single-line OCR.
    # Only accept a new reading if the independent distance evidence improves.
    corrections=[]
    def expected_leg(i):
        if i<=0: return None
        prev,cur=points[i-1][3],points[i][3]
        if prev is not None and cur is not None and prev>cur: return prev-cur
        y=point_rows[i][0]
        candidates=[(y-ry,nm) for ry,nm in leg_rows if .008<y-ry<.055]
        return min(candidates)[1] if candidates else None
    def geometry_error(i,lat,lon):
        errors=[]
        for neighbor,leg_i in ((i-1,i),(i+1,i+1)):
            if not 0<=neighbor<len(points): continue
            exp=expected_leg(leg_i)
            if exp is None: continue
            _,nlat,nlon,_=points[neighbor]
            gd=_haversine_nm(lat,lon,nlat,nlon)
            errors.append(abs(gd-exp)/max(6,.22*exp))
        return sum(errors), max(errors,default=0)
    for i,(name,lat,lon,remaining) in enumerate(points):
        before,peak=geometry_error(i,lat,lon)
        if peak<2: continue
        ly,oy=point_rows[i]
        variants=[]
        for y,is_lat,old in ((ly,True,lat),(oy,False,lon)):
            rows=_ocr_crop_rows(gray,is_dark,.615,max(.145,y-.009),.755,min(1,y+.009),
                "--oem 3 --psm 7 -c tessedit_char_whitelist=NSEW0123456789.°")
            val=next((v for r in rows if (v:=_parse_dm_chunk(r["text"],is_lat,True)) is not None),old)
            variants.append(val)
        after,peak_after=geometry_error(i,*variants)
        if before-after>1.5 and peak_after<1.6:
            points[i]=(name,*variants,remaining)
            corrections.append(name)
    airport_times = {}
    for y, ident in airport_rows:
        candidates = [(abs(ty-y),hm) for ty,hm in times if abs(ty-y)<.025]
        if candidates: airport_times[ident]=min(candidates)[1]
    # Altitude constraints appear in the middle column of the approach rows.
    if speed or any(p[3] is None for p in points):
        alt_rows = _ocr_crop_rows(gray,is_dark,.40,.09,.58,1,"--oem 3 --psm 6")
        for r in alt_rows:
            m=re.search(r"([+-])\s*(FL)?\s*(\d{2,5})", r["text"],re.I)
            if not m: continue
            candidates=[(abs((ly+oy)/2-r["cyf"]), name) for (ly,oy,_,_),name in
                        [(pair, next((p[0] for p in points if abs(p[1]-pair[2])<.00001 and abs(p[2]-pair[3])<.00001), "")) for pair in pairs]
                        if name and abs((ly+oy)/2-r["cyf"])<.02]
            if candidates:
                name=min(candidates)[1]; v=float(m[3])*(100 if m[2] else 1)
                alt[name]=(v,None) if m[1]=="+" else (None,v)
    warnings=["Не все координаты сопоставлены с именами; проверь полноту маршрута."] if len(points)<len(pairs) else []
    # Route boundaries can be read independently of the dark header.
    airport_roles={}
    if point_rows:
        for y,code in airport_rows:
            if y<point_rows[0][0]-.018: airport_roles["dep"]=code
            elif y>point_rows[-1][1]+.018: airport_roles["arr"]=code
    return {"dep_times": [], "arr_times": [], "airport_times": airport_times, "visible_airports":[a for _,a in airport_rows],
            "airport_roles":airport_roles, "points": points, "speed_constraints_kt": speed, "alt_constraints_ft":alt,
            "debug": f"координаты: {len(pairs)}, сопоставлено: {len(points)}, времена аэропортов: {len(airport_times)}"
                     + (f", уточнены координаты: {', '.join(corrections)}" if corrections else ""),
            "warnings": warnings, "missing_names": missing_names,
            "header_distance_nm":header_distance_nm,
            "recovered_names":recovered}


def _is_ocr_match(a: str, b: str) -> bool:
    if len(a) != len(b) or len(a) < 4:
        return False
    diffs = [(ca, cb) for ca, cb in zip(a, b) if ca != cb]
    if len(diffs) != 1:
        return False
    c1, c2 = diffs[0]
    if any(c1 in grp and c2 in grp for grp in _OCR_GROUPS):
        return True
    if len(a) >= 5 and c1.isalpha() and c2.isalpha():
        return True
    return False


def _read_existing_custom_csv(csv_path: Path) -> tuple[list[str], list[dict[str, str]], str, str, str]:
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return ["ident", "lat", "lon"], [], "ident", "lat", "lon"

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return ["ident", "lat", "lon"], [], "ident", "lat", "lon"
        fieldnames = list(reader.fieldnames)
        cols = {c.strip().lower(): c for c in fieldnames}
        id_col = next((cols[k] for k in ("ident", "id", "name", "code", "fix") if k in cols), fieldnames[0])
        lat_col = next((cols[k] for k in ("latitude_deg", "latitude", "lat") if k in cols), fieldnames[1] if len(fieldnames) > 1 else "lat")
        lon_col = next((cols[k] for k in ("longitude_deg", "longitude", "lon", "lng") if k in cols), fieldnames[2] if len(fieldnames) > 2 else "lon")
        rows = [dict(r) for r in reader if any((v or "").strip() for v in r.values())]
        return fieldnames, rows, id_col, lat_col, lon_col


def save_new_custom_points(
    extracted_points: list[tuple[str, float, float]],
    known_db: dict[str, list[tuple[float, float]]],
    custom_csv_path: Path | str,
    route_tokens: list[str] | None = None,
    dep_arr_coords: tuple[tuple[float, float], tuple[float, float]] | None = None,
) -> tuple[list[tuple[str, float, float]], list[str]]:
    csv_path = Path(custom_csv_path)
    fieldnames, existing_rows, id_col, lat_col, lon_col = _read_existing_custom_csv(csv_path)
    existing_custom = {
        (r.get(id_col) or "").strip().upper()
        for r in existing_rows
        if (r.get(id_col) or "").strip()
    }
    route_set = set(route_tokens or [])
    missing_route_tokens = [t for t in route_set if t not in known_db]

    mid_lat = mid_lon = max_dist_nm = None
    if dep_arr_coords is not None:
        (d_lat, d_lon), (a_lat, a_lon) = dep_arr_coords
        mid_lat = 0.5 * (d_lat + a_lat)
        mid_lon = 0.5 * (d_lon + a_lon)
        max_dist_nm = max(900.0, _haversine_nm(d_lat, d_lon, a_lat, a_lon) + 600.0)

    to_add: dict[str, tuple[float, float]] = {}
    skipped_outliers: list[str] = []

    for raw_ident, lat, lon in extracted_points:
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue

        ident = raw_ident.strip().upper()
        is_approach_fix = bool(APPROACH_FIX_RE.fullmatch(ident))
        if route_set and not is_approach_fix:
            if ident not in route_set and ident not in known_db:
                fuzzy_hits = [t for t in missing_route_tokens if _is_ocr_match(ident, t)]
                if len(fuzzy_hits) == 1:
                    ident = fuzzy_hits[0]
            if ident not in route_set and not FIX_RE.fullmatch(ident):
                continue
        else:
            if not FIX_RE.fullmatch(ident):
                continue

        if ident in existing_custom or ident in known_db or ident in to_add:
            continue

        if mid_lat is not None and mid_lon is not None and max_dist_nm is not None:
            dist_from_mid = _haversine_nm(mid_lat, mid_lon, lat, lon)
            if dist_from_mid > max_dist_nm:
                skipped_outliers.append(f"{ident} ({lat:.2f}, {lon:.2f})")
                continue

        to_add[ident] = (lat, lon)

    if not to_add:
        return [], skipped_outliers

    added_list = [(k, v[0], v[1]) for k, v in to_add.items()]
    for ident, lat, lon in added_list:
        row = {col: "" for col in fieldnames}
        row[id_col] = ident
        row[lat_col] = f"{lat:.5f}"
        row[lon_col] = f"{lon:.5f}"
        existing_rows.append(row)

    csv_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = csv_path.with_suffix(".csv.tmp")
    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(existing_rows)
    os.replace(tmp_path, csv_path)
    return added_list, skipped_outliers


def combine_flight_data(
    image_paths: list[str | Path],
    known_db: dict[str, list[tuple[float, float]]] | None = None,
    custom_csv_path: Path | str | None = None,
) -> dict:
    ofp_data: dict = {}
    hdr_dep: str | None = None
    hdr_arr: str | None = None
    all_dep_times: list[tuple[str | None, tuple[int, int]]] = []
    all_arr_times: list[tuple[str | None, tuple[int, int]]] = []
    extracted_points: list[tuple[str, float, float, float | None]] = []
    navlog_routes: list[str] = []
    route_debug_lines: list[str] = []
    ofp_count = 0
    route_count = 0
    pages = []
    airport_times = {}
    visible_airports=set()
    airport_roles={"dep":set(),"arr":set()}
    seen_images=set()
    sky_count=0
    warnings = []
    speed_constraints, alt_constraints = {}, {}
    missing_names, header_distances = set(), []

    for idx, p in enumerate(image_paths, start=1):
        import hashlib
        digest=hashlib.sha256(Path(p).read_bytes()).digest()
        if digest in seen_images:
            route_debug_lines.append(f"Скрин {idx}: дубликат, пропущен")
            continue
        seen_images.add(digest)
        with Image.open(p) as im:
            gray = im.convert("L")
        is_dark = _detect_dark(gray)
        plain = _ocr_plain_text(gray, is_dark)
        kind = _detect_screen_kind(plain.upper())

        dep_s, arr_s = _extract_header_airports(plain, known_db=known_db)
        if (dep_s and arr_s) and hdr_dep and (dep_s,arr_s)!=(hdr_dep,hdr_arr):
            warnings.append("Скриншоты содержат разные пары аэропортов.")
        if dep_s and arr_s:
            if kind == "ofp_summary" or not hdr_dep:
                hdr_dep, hdr_arr = dep_s, arr_s

        if kind == "ofp_summary":
            ofp_count += 1
            parsed = parse_ofp_text(plain, known_db=known_db)
            for k, v in parsed.items():
                if v is not None and not ofp_data.get(k):
                    ofp_data[k] = v
        elif kind == "navlog":
            route_count += 1
            n_parsed = parse_navlog_image(gray, is_dark, plain_text=plain, known_db=known_db)
            extracted_points.extend(n_parsed["points"])
            pages.append(n_parsed["points"])
            if n_parsed.get("route_str"):
                navlog_routes.append(n_parsed["route_str"])
            if n_parsed.get("cruise_fl") and not ofp_data.get("cruise_fl"):
                ofp_data["cruise_fl"] = n_parsed["cruise_fl"]
            route_debug_lines.append(f"Скрин {idx} (navlog): {n_parsed['debug']}")
        else:
            route_count += 1
            sky_count += 1
            r_parsed = parse_route_screen_crops(gray, is_dark)
            all_dep_times.extend(r_parsed["dep_times"])
            all_arr_times.extend(r_parsed["arr_times"])
            extracted_points.extend(r_parsed["points"])
            pages.append(r_parsed["points"])
            warnings.extend(r_parsed.get("warnings", []))
            missing_names.update(r_parsed.get("missing_names", []))
            if r_parsed.get("header_distance_nm"):
                header_distances.append(r_parsed["header_distance_nm"])
            visible_airports.update(r_parsed.get("visible_airports",[]))
            for role,code in r_parsed.get("airport_roles",{}).items():
                if not known_db or code in known_db: airport_roles[role].add(code)
            for code, hm in r_parsed.get("airport_times", {}).items():
                if code in airport_times and airport_times[code]!=hm: warnings.append(f"Разное время для {code}; проверь время.")
                airport_times[code]=hm
            speed_constraints.update(r_parsed.get("speed_constraints_kt", {}))
            alt_constraints.update(r_parsed.get("alt_constraints_ft", {}))
            route_debug_lines.append(f"Скрин {idx}: {r_parsed['debug']}")

    dedup_points, order_warnings = merge_pages(pages)
    warnings.extend(order_warnings)
    missing_names.difference_update(p[0] for p in dedup_points)
    if missing_names:
        warnings.append("Не прочитаны координаты точек: " + ", ".join(sorted(missing_names)) +
                        ". Пришли страницы с этими точками в хорошем качестве.")
    header_distance_nm = (max(set(header_distances),key=header_distances.count)
                          if header_distances else None)
    if header_distance_nm is not None and header_distances.count(header_distance_nm) < len(header_distances)/2+0.5:
        header_distance_nm = None
    if extracted_points and not dedup_points:
        warnings.append("Маршрут не может быть восстановлен автоматически.")
    for role, codes in airport_roles.items():
        if len(codes)>1: warnings.append(f"Обнаружено несколько вариантов аэропорта ({role}): {', '.join(sorted(codes))}.")
    raw_dep = (next(iter(airport_roles["dep"])) if len(airport_roles["dep"])==1 else None) or ofp_data.get("dep_code") or hdr_dep
    raw_arr = (next(iter(airport_roles["arr"])) if len(airport_roles["arr"])==1 else None) or ofp_data.get("arr_code") or hdr_arr
    if not raw_dep: warnings.append("Не распознан аэропорт вылета.")
    if not raw_arr: warnings.append("Не распознан аэропорт прилёта.")

    raw_route = ofp_data.get("route_str")
    if not raw_route and navlog_routes:
        merged_tokens: list[str] = []
        for r_str in navlog_routes:
            for tok in r_str.split():
                if not merged_tokens or merged_tokens[-1] != tok:
                    merged_tokens.append(tok)
        raw_route = " ".join(merged_tokens) if len(merged_tokens) >= 2 else None

    if dedup_points and len(dedup_points) >= 2:
        raw_route = " ".join(ident for ident, _, _ in dedup_points if ident)
    elif not raw_route and dedup_points:
        raw_route = " ".join(ident for ident, _, _ in dedup_points if ident)

    ofp_dep, ofp_arr, route_str = _enforce_icao_bounds(
        (raw_route or "").split(),
        raw_dep,
        raw_arr,
        known_db=known_db,
    )
    if not route_str:
        route_debug_lines.append("Ошибка: маршрут должен начинаться и заканчиваться кодами ICAO.")

    route_tokens = _route_point_tokens(route_str)

    dep_arr_coords = None
    if known_db is not None and ofp_dep in known_db and ofp_arr in known_db:
        dep_arr_coords = (known_db[ofp_dep][0], known_db[ofp_arr][0])

    if sky_count and not ofp_count and not navlog_routes:
        for code in (ofp_dep,ofp_arr):
            if code and code not in visible_airports:
                warnings.append(f"Не видна строка аэропорта {code}. Пришли начало и конец маршрута.")
    if ofp_dep and ofp_arr and dedup_points and known_db:
        for code, at_start in ((ofp_dep, True),(ofp_arr, False)):
            if (dedup_points[0 if at_start else -1][0] != code):
                if code not in known_db:
                    warnings.append(f"Нет координат аэропорта {code}.")
                    continue
                # Airports use the first database entry (airports.csv is loaded first).
                point=(code,*known_db[code][0])
                dedup_points=[p for p in dedup_points if p[0]!=code]
                if at_start: dedup_points.insert(0,point)
                else: dedup_points.append(point)
        route_str=" ".join(p[0] for p in dedup_points)
    # Check distances against actual coordinate differences between numbered points.
    anchor_by_name={n:r for n,_,_,r in extracted_points if r is not None}
    for a,b in zip(dedup_points,dedup_points[1:]):
        ra,rb=anchor_by_name.get(a[0]),anchor_by_name.get(b[0])
        if ra is not None and rb is not None:
            gd=_haversine_nm(a[1],a[2],b[1],b[2])
            if abs((ra-rb)-gd)>max(10,.25*gd):
                warnings.append(f"Удаление {a[0]} → {b[0]} не совпадает с координатами; проверь пропуски.")
    if not dedup_points and not ofp_data.get("route_str"):
        warnings.append("Не распознаны координаты маршрута.")
    added_points, skipped_outliers = [], []
    if ofp_data.get("date"):
        yy, mm, dd = ofp_data["date"]
    else:
        now = datetime.now(timezone.utc)
        yy, mm, dd = now.year, now.month, now.day

    dep_hm = ofp_data.get("eobt") or airport_times.get(ofp_dep) or (all_dep_times[0][1] if all_dep_times else None)
    dep_dt = datetime(yy, mm, dd, dep_hm[0], dep_hm[1], tzinfo=timezone.utc) if dep_hm else None
    arr_dt = None
    trip_min = ofp_data.get("trip_min")
    arr_hm = airport_times.get(ofp_arr)
    if dep_dt and arr_hm:
        arr_dt=dep_dt.replace(hour=arr_hm[0],minute=arr_hm[1])
        if arr_dt<=dep_dt: arr_dt+=timedelta(days=1)
        trip_min=int((arr_dt-dep_dt).total_seconds()/60)
        if trip_min>1200: warnings.append("Продолжительность по OCR подозрительная; проверь время.")
    elif dep_dt and trip_min:
        arr_dt = dep_dt + timedelta(minutes=trip_min)

    return {
        "route_str": route_str,
        "header_distance_nm":header_distance_nm,
        "dep_code": ofp_dep,
        "arr_code": ofp_arr,
        "cruise_fl": ofp_data.get("cruise_fl"),
        "step_climbs": ofp_data.get("step_climbs"),
        "trip_time_min": trip_min,
        "airport_times": airport_times,
        "warnings": list(dict.fromkeys(warnings)),
        "speed_constraints_kt": speed_constraints,
        "alt_constraints_ft": alt_constraints,
        "dep_utc": dep_dt.strftime("%Y-%m-%dT%H:%MZ") if dep_dt else None,
        "arr_utc": arr_dt.strftime("%Y-%m-%dT%H:%MZ") if arr_dt else None,
        "ofp_count": ofp_count,
        "route_count": route_count,
        "found_points_count": len(dedup_points),
        "extracted_points": dedup_points,
        "added_points": added_points,
        "skipped_outliers": skipped_outliers,
        "route_debug": "\n".join(route_debug_lines),
        "airport_candidates":{"dep": raw_dep, "arr": raw_arr},
        "unique_screens":len(seen_images),
        "received_screens":len(image_paths),
    }