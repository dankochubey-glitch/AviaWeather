"""Portal-specific flight lookup and PDF import.

Read-only, same-origin client for an individually authorized pilot.
No passenger/crew detail request, no document/cookie/credential logging or
persistence. The caller must enforce the Telegram-user access policy.
"""
from datetime import date
from http.cookiejar import Cookie
import time
import re
from urllib.parse import urlsplit, urljoin

import httpx
import ofp_text
from ofp_text import flight_key, looks_like_ofp

ORIGIN = "https://links.azimuth.ru"
DAILY_PLAN_URL = ORIGIN + "/ops/viewLineOps-1/sm-15"
DETAIL = re.compile(
    r"^/ops/ops_info_detail-1/id-\d+/nr-([A-Z0-9]+)/dtv-(\d{2}\.\d{2}\.\d{4})/nu-\d+/id_reis-\d+$",
    re.I,
)
ONCLICK = re.compile(r"""\bload_content_to_dialog\s*\(\s*(['"])([^'"]+)\1""")
MAX_HTML = 8 * 1024 * 1024


class PortalSelectionError(ValueError):
    """Fixed, non-sensitive diagnostic."""


class PortalError(ValueError):
    """Fixed, non-sensitive diagnostic."""


class PortalAuthError(PortalError):
    """Portal rejected or expired a session."""


def normalize_flight(value: str) -> str:
    name = value.strip().upper()
    if re.fullmatch(r"\d{1,5}", name):
        name = "A4" + name
    name = flight_key(name)
    if not re.fullmatch(r"A4\d{1,5}", name):
        raise PortalSelectionError("Введи номер рейса, например 6029, A46029 или AZO6029.")
    return name


def _html(content):
    from bs4 import BeautifulSoup
    if len(content) > MAX_HTML:
        raise PortalSelectionError("Страница портала слишком большая.")
    return BeautifulSoup(content, "html.parser")


def find_flight_detail(page_html, flight: str, flight_date: date) -> str:
    """Find exactly one matching detail path in a supplied daily-plan page."""
    soup = _html(page_html)
    wanted = normalize_flight(flight)
    wanted_day = flight_date.strftime("%d.%m.%Y")
    matches = set()
    for row in soup.select("tr[onclick]"):
        call = ONCLICK.search(row.get("onclick") or "")
        if not call:
            continue
        path = call[2]
        parsed = urlsplit(path)
        # A document-supplied link must never change the origin or endpoint.
        if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
            continue
        m = DETAIL.fullmatch(parsed.path)
        if m and flight_key(m[1]) == wanted and m[2] == wanted_day:
            matches.add(path)
    if not matches:
        raise PortalSelectionError("Рейс с этой датой не найден в загруженном суточном плане. Пока читается только доступный на странице план, без переключения дат.")
    if len(matches) != 1:
        raise PortalSelectionError("Найдено несколько участков рейса. Нужен однозначный выбор участка.")
    return matches.pop()


def pdf_path_from_detail(path: str) -> str:
    """The OFP-PDF button uses the same id, flight and date, not the leg id."""
    if not DETAIL.fullmatch(path):
        raise PortalSelectionError("Неподдерживаемый адрес рейса.")
    return path.split("/nu-", 1)[0] + "/ajax-1/ofp-1/"


def extract_ofp_text(detail_html) -> str:
    """Offline selector only; never request a detail dialog in this client."""
    soup = _html(detail_html)
    texts = []
    for el in soup.select("pre.print-content"):
        text = el.get_text()
        if looks_like_ofp(text):
            texts.append(text)
    if len(texts) != 1:
        raise PortalSelectionError("Не найден единственный OFP в карточке рейса.")
    return texts[0]


def _same_origin(url: str) -> bool:
    try:
        p = urlsplit(url)
        return (p.scheme == "https" and p.hostname == "links.azimuth.ru" and
                p.port in (None, 443) and p.username is None and p.password is None)
    except ValueError:
        return False


class PortalClient:
    """Short-lived HTTPS session; no disk cookies or stored passwords.

    Login form handling follows the user's existing schedule parser.
    Transport injection is for offline tests only.
    """
    def __init__(self, *, transport=None):
        self.client = httpx.Client(
            timeout=httpx.Timeout(20.0, connect=10.0),
            follow_redirects=False, trust_env=False,
            transport=transport,
            headers={"User-Agent": "AviaWeather/2026.12", "Accept": "*/*"},
        )

    def __enter__(self):
        return self

    def close(self):
        self.client.close()

    def __exit__(self, *exc):
        self.close()

    def _request(self, method, url, *, limit=MAX_HTML, **kwargs):
        # TLS is verified; follow only same-origin redirects. Never replay a
        # credential-bearing POST after a redirect.
        for _ in range(5):
            if not _same_origin(url):
                raise PortalError("Портал перенаправил запрос за пределы разрешённого адреса. Операция остановлена.")
            try:
                with self.client.stream(method, url, **kwargs) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location or (method == "POST" and resp.status_code in (307, 308)):
                            raise PortalError("Неожиданное перенаправление портала.")
                        url = urljoin(url, location)
                        if method == "POST":
                            method, kwargs = "GET", {}
                        continue
                    if resp.status_code in (401, 403):
                        raise PortalAuthError("Портал отказал в доступе. Проверь разрешения учётной записи.")
                    if resp.status_code == 429:
                        raise PortalError("Портал ограничил запросы. Повтори позже.")
                    if not 200 <= resp.status_code < 300:
                        raise PortalError("Портал вернул ошибку. Повтори позже.")
                    size = resp.headers.get("content-length", "")
                    if size.isdigit() and int(size) > limit:
                        raise PortalError("Ответ портала превышает допустимый размер.")
                    result = bytearray()
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if len(result) + len(chunk) > limit:
                            raise PortalError("Ответ портала превышает допустимый размер.")
                        result.extend(chunk)
                    return bytes(result)
            except httpx.HTTPError:
                raise PortalError("Нет связи с порталом или превышено время ожидания. Повтори позже.") from None
        raise PortalError("Слишком много перенаправлений портала.")

    def login(self, username: str, password: str):
        if not username or not password:
            raise PortalError("Не настроены параметры авторизации портала.")
        form = _html(self._request("GET", ORIGIN + "/")).find("form", attrs={"name": "login"})
        if form is None:
            raise PortalError("Форма входа не найдена. Возможно, портал изменил авторизацию.")
        inputs = {}
        password_field = False
        for inp in form.find_all("input", limit=100):
            name = inp.get("name")
            if not name:
                continue
            if (inp.get("type") or "").lower() == "password":
                inputs[name] = password
                password_field = True
            elif name == "username":
                inputs[name] = username
            elif (inp.get("type") or "").lower() not in ("checkbox", "radio", "reset", "button") or inp.has_attr("checked"):
                inputs[name] = inp.get("value", "")
        if not password_field or inputs.get("username") != username:
            raise PortalError("Не найдены ожидаемые поля формы входа.")
        # Same multipart encoding as the existing schedule bot.
        resp = self._request("POST", ORIGIN + "/", files={k: (None, v) for k,v in inputs.items()})
        if _html(resp).find("form", attrs={"name": "login"}):
            raise PortalAuthError("Вход не выполнен. Проверь параметры авторизации. Автоповтор отключён.")

    def _daily_plan(self):
        page = self._request("GET", DAILY_PLAN_URL)
        soup = _html(page)
        if soup.find("form", attrs={"name": "login"}) or soup.find("input", attrs={"type": "password"}):
            raise PortalAuthError("Сессия портала закончилась или вход не выполнен.")
        if not soup.select_one("tr[onclick]") and "суточный план" not in soup.get_text(" ", strip=True).lower():
            raise PortalError("Не удалось подтвердить, что получен суточный план. Возможно, нет необходимых разрешений.")
        return page

    def verify_access(self):
        self._daily_plan()
        if not self.export_session():
            raise PortalAuthError("Портал не выдал сессию.")

    def export_session(self):
        now = time.time()
        cookies = []
        for c in self.client.cookies.jar:
            if c.domain.lower().lstrip(".") not in {"azimuth.ru", "links.azimuth.ru"}:
                continue
            if c.expires is not None and c.expires <= now:
                continue
            if not c.name or not c.value or len(c.name) > 256 or len(c.value) > 8192:
                continue
            cookies.append({"name": c.name, "value": c.value, "domain": c.domain,
                            "path": c.path or "/", "expires": c.expires,
                            "domain_specified": c.domain_specified,
                            "domain_initial_dot": c.domain_initial_dot})
        return cookies

    def restore_session(self, cookies):
        if not isinstance(cookies, list) or not 1 <= len(cookies) <= 64:
            raise PortalAuthError("Сессия недействительна.")
        now = time.time()
        for c in cookies:
            if (not isinstance(c, dict) or c.get("domain", "").lower().lstrip(".") not in {"azimuth.ru", "links.azimuth.ru"}
                or not isinstance(c.get("name"), str) or not 1 <= len(c["name"]) <= 256
                or not isinstance(c.get("value"), str) or not 1 <= len(c["value"]) <= 8192):
                raise PortalAuthError("Сессия недействительна.")
            expiry = c.get("expires")
            if expiry is not None and expiry <= now:
                continue
            self.client.cookies.jar.set_cookie(Cookie(
                version=0, name=c["name"], value=c["value"], port=None, port_specified=False,
                domain=c["domain"], domain_specified=bool(c.get("domain_specified")),
                domain_initial_dot=bool(c.get("domain_initial_dot")), path=c.get("path") or "/",
                path_specified=True, secure=True, expires=expiry, discard=expiry is None,
                comment=None, comment_url=None, rest={"HttpOnly": None}, rfc2109=False))
        if not self.export_session():
            raise PortalAuthError("Сессия истекла.")

    def fetch_route(self, flight: str, flight_date: date) -> dict:
        wanted = normalize_flight(flight)
        page = self._daily_plan()
        path = find_flight_detail(page, wanted, flight_date)
        del page
        pdf = self._request("GET", ORIGIN + pdf_path_from_detail(path),
                            limit=ofp_text.MAX_FILE_BYTES,
                            headers={"Referer": DAILY_PLAN_URL, "Accept": "application/pdf,*/*"})
        if not pdf.startswith((b"%PDF-", b"\xef\xbb\xbf%PDF-")):
            if _html(pdf).find("form", attrs={"name": "login"}):
                raise PortalAuthError("Сессия портала закончилась.")
            raise PortalError("Вместо PDF портал вернул другую страницу. OFP может быть ещё не готов или доступ ограничен. Пришли PDF вручную.")
        text = ofp_text.extract_pdf(pdf)
        del pdf
        parsed = ofp_text.parse_text(text)
        if parsed["flight"] != wanted or parsed["date"] != flight_date.isoformat():
            raise PortalError("Номер или дата в полученном OFP не совпадает с выбранным рейсом. Маршрут не сохранён.")
        return parsed
