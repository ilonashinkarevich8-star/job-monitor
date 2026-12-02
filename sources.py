"""Парсеры сайтов вакансий: rabota.by, praca.by, belmeta.com.

Каждая функция возвращает список Vacancy. Ошибки одного запроса не роняют
остальные: они пишутся в лог и в счётчик ошибок источника.
"""
from __future__ import annotations

import html
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import requests

log = logging.getLogger("sources")

MINSK_TZ = timezone(timedelta(hours=3))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
REQUEST_PAUSE = 1.5  # секунд между запросами, чтобы не нагружать сайты

PRACA_METRO_LINES = {"1": "Московская", "2": "Автозаводская", "3": "Зеленолужская"}
RU_MONTHS = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
             "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11,
             "декабря": 12}


@dataclass
class Vacancy:
    source: str
    id: str
    title: str
    url: str
    company: str = ""
    salary: str = ""
    location: str = ""
    metro: list[str] = field(default_factory=list)
    metro_lines: list[str] = field(default_factory=list)
    employment: str = "unknown"      # part / project / part_or_project / full / unknown
    remote: bool = False
    no_experience: bool = False
    snippet: str = ""
    published: datetime | None = None
    extra: list[str] = field(default_factory=list)  # теги вроде «Подработка»

    @property
    def key(self) -> str:
        return f"{self.source}:{self.id}"


class Fetcher:
    def __init__(self) -> None:
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA,
                               "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5"})
        self.errors: dict[str, int] = {}
        self.requests: dict[str, int] = {}

    def get(self, source: str, url: str, params=None) -> str | None:
        self.requests[source] = self.requests.get(source, 0) + 1
        for attempt in range(3):
            try:
                time.sleep(REQUEST_PAUSE)
                r = self.s.get(url, params=params, timeout=25, allow_redirects=True)
                if r.status_code == 200:
                    r.encoding = r.encoding or "utf-8"
                    return r.text
                log.warning("%s: HTTP %s %s", source, r.status_code, r.url)
                if r.status_code in (403, 404):
                    break
            except requests.RequestException as e:
                log.warning("%s: %s (попытка %d)", source, e, attempt + 1)
            time.sleep(3 * (attempt + 1))
        self.errors[source] = self.errors.get(source, 0) + 1
        return None


# ---------------------------------------------------------------- helpers
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def clean(s: str | None) -> str:
    if not s:
        return ""
    return _WS.sub(" ", html.unescape(_TAG.sub(" ", s))).strip()


def _first(pattern: str, text: str, flags=re.S) -> str:
    m = re.search(pattern, text, flags)
    return m.group(1) if m else ""


def parse_ru_date(text: str, now: datetime | None = None) -> datetime | None:
    """«сегодня», «Вчера», «2 дня назад», «5 часов назад», «16 ноября», «14:35»."""
    now = now or datetime.now(MINSK_TZ)
    t = clean(text).lower()
    if not t:
        return None
    if "сегодня" in t or re.fullmatch(r"\d{1,2}:\d{2}", t):
        return now
    if "вчера" in t:
        return now - timedelta(days=1)
    m = re.search(r"(\d+)\s*(минут|час|дн|день|недел)", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"минут": timedelta(minutes=n), "час": timedelta(hours=n),
                 "дн": timedelta(days=n), "день": timedelta(days=n),
                 "недел": timedelta(weeks=n)}[unit]
        return now - delta
    m = re.search(r"(\d{1,2})\s+([а-я]+)", t)
    if m and m.group(2) in RU_MONTHS:
        month, day = RU_MONTHS[m.group(2)], int(m.group(1))
        year = now.year if month <= now.month else now.year - 1
        try:
            return datetime(year, month, day, 12, tzinfo=MINSK_TZ)
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------- rabota.by
RABOTA_URL = "https://rabota.by/search/vacancy"
_LUX = re.compile(r'<template[^>]*id="HH-Lux-InitialState"[^>]*>(.*?)</template>', re.S)


def _rabota_period(days: int) -> int:
    for p in (1, 3, 7, 30):
        if days <= p:
            return p
    return 30


def _rabota_salary(c: dict | None) -> str:
    if not c:
        return ""
    lo, hi = c.get("from"), c.get("to")
    cur = {"BYR": "BYN", "RUR": "RUB"}.get(c.get("currencyCode"), c.get("currencyCode") or "")
    mode = {"MONTH": "/мес", "HOUR": "/час", "SHIFT": "/смена", "DAY": "/день",
            "FLY_IN_FLY_OUT": "/вахта"}.get(c.get("mode") or "", "")
    if lo and hi:
        s = f"{lo}–{hi}"
    elif lo:
        s = f"от {lo}"
    elif hi:
        s = f"до {hi}"
    else:
        return ""
    return f"{s} {cur}{mode}".strip()


def _rabota_items(page: str) -> list[dict]:
    m = _LUX.search(page)
    if not m:
        return []
    raw = m.group(1)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = json.loads(html.unescape(raw))
    return (data.get("vacancySearchResult") or {}).get("vacancies") or []


def _rabota_to_vacancy(v: dict) -> Vacancy | None:
    vid = v.get("vacancyId")
    if not vid:
        return None
    addr = v.get("address") or {}
    metros = ((addr.get("metroStations") or {}).get("metro")) or []
    formats = []
    for wf in v.get("workFormats") or []:
        formats += wf.get("workFormatsElement") or []
    form = (v.get("employmentForm") or (v.get("employment") or {}).get("@type") or "").upper()
    employment = {"PART": "part", "PROJECT": "project", "FULL": "full"}.get(form, "unknown")
    tags = [t.get("text", "") for t in (v.get("tags") or []) + (v.get("labels") or [])]
    if v.get("sideJob"):
        tags.append("Подработка")
    pub = (v.get("publicationTime") or {}).get("$")
    published = None
    if pub:
        try:
            published = datetime.fromisoformat(pub)
        except ValueError:
            pass
    snippet = v.get("snippet") or {}
    snippet_text = clean(" ".join(str(x) for x in snippet.values())) if isinstance(snippet, dict) else ""
    return Vacancy(
        source="rabota.by",
        id=str(vid),
        title=clean(v.get("name")),
        url=((v.get("links") or {}).get("desktop")) or f"https://rabota.by/vacancy/{vid}",
        company=clean((v.get("company") or {}).get("visibleName") or (v.get("company") or {}).get("name")),
        salary=_rabota_salary(v.get("compensation")),
        location=clean(addr.get("displayName") or (v.get("area") or {}).get("name")),
        metro=[clean(m.get("name")) for m in metros if m.get("name")],
        metro_lines=[clean((m.get("line") or {}).get("name")) for m in metros if (m.get("line") or {}).get("name")],
        employment=employment,
        remote=any(f in ("REMOTE", "HYBRID") for f in formats),
        no_experience=(v.get("workExperience") == "noExperience"),
        snippet=snippet_text,
        published=published,
        extra=[t for t in tags if t],
    )


def fetch_rabota(f: Fetcher, queries: list[str], remote_queries: list[str], max_age_days: int) -> list[Vacancy]:
    out: list[Vacancy] = []
    period = _rabota_period(max_age_days)
    jobs = [(q, False) for q in queries] + [(q, True) for q in remote_queries]
    for q, remote in jobs:
        params = [("text", q), ("employment_form", "PART"), ("employment_form", "PROJECT"),
                  ("order_by", "publication_time"), ("items_on_page", "50"),
                  ("search_period", str(period))]
        params += [("area", "16"), ("work_format", "REMOTE")] if remote else [("area", "1002")]
        page = f.get("rabota.by", RABOTA_URL, params)
        if not page:
            continue
        try:
            items = _rabota_items(page)
        except Exception as e:  # структура страницы поменялась
            log.error("rabota.by: не удалось разобрать страницу (%s)", e)
            f.errors["rabota.by"] = f.errors.get("rabota.by", 0) + 1
            continue
        for item in items:
            vac = _rabota_to_vacancy(item)
            if vac:
                out.append(vac)
        log.info("rabota.by «%s»%s: %d", q, " (удалёнка)" if remote else "", len(items))
    return out


# ---------------------------------------------------------------- praca.by
PRACA_URL = "https://praca.by/search/vacancies/"
_PRACA_CARD = re.compile(r'<li\s+class="[^"]*\bvac-small\b[^"]*"')


def parse_praca(page: str, remote: bool = False) -> list[Vacancy]:
    out = []
    starts = [m.start() for m in _PRACA_CARD.finditer(page)] + [len(page)]
    for a, b in zip(starts, starts[1:]):
        card = page[a:b]
        m = re.search(r'class="vac-small__title-link"\s+href="(/vacancy/(\d+)/)[^"]*"[^>]*>(.*?)</a>', card, re.S)
        if not m:
            continue
        path, vid, title_html = m.groups()
        metro_pairs = re.findall(r'<span class="metro-line-(\d+)[^"]*">([^<]+)</span>', card)
        exp = clean(_first(r'class="vac-small__experience">(.*?)</div>', card)).lower()
        desc = clean(_first(r'class="vacancy__search-description">(.*?)</div>', card))
        searched = clean(_first(r'class="vac-small__searched">(.*?)</div>', card))
        out.append(Vacancy(
            source="praca.by",
            id=vid,
            title=clean(title_html),
            url="https://praca.by" + path,
            company=clean(_first(r'class="vac-small__organization"[^>]*>(.*?)</a>', card)),
            salary=clean(_first(r'class="vac-small__salary">(.*?)</div>', card)),
            location=clean(_first(r'class="vac-small__city">(.*?)</div>', card)),
            metro=[clean(n) for _, n in metro_pairs],
            metro_lines=sorted({PRACA_METRO_LINES.get(l, "") for l, _ in metro_pairs} - {""}),
            employment="part_or_project",   # запрос уже отфильтрован по занятости
            remote=remote,
            no_experience=("не имеет значения" in exp or "без опыта" in exp),
            snippet=f"{desc} {searched}".strip(),
            published=parse_ru_date(_first(r'vac-small__upped-time[^"]*">([^<]+)<', card)),
        ))
    return out


def fetch_praca(f: Fetcher, queries: list[str], remote_queries: list[str], max_age_days: int) -> list[Vacancy]:
    out: list[Vacancy] = []
    period = next((p for p in (1, 3, 7, 30) if max_age_days <= p), 30)
    jobs = [(q, False) for q in queries] + [(q, True) for q in remote_queries]
    for q, remote in jobs:
        params = {"search[query]": q, "search[occupation][part]": "part",
                  "search[occupation][project]": "project",
                  "sort-field": "time", "upped_period": str(period)}
        if remote:
            params["search[nature][remote]"] = "remote"
        else:
            params["search[c_rad][Минск]"] = "1"
        page = f.get("praca.by", PRACA_URL, params)
        if not page:
            continue
        items = parse_praca(page, remote)
        out += items
        log.info("praca.by «%s»%s: %d", q, " (удалёнка)" if remote else "", len(items))
    return out


# ---------------------------------------------------------------- belmeta.com
BELMETA_URL = "https://belmeta.com/vacansii"
_BELMETA_CARD = re.compile(r'<article\s+data-id="(\d+)"\s+class="job[^"]*">(.*?)</article>', re.S)


def parse_belmeta(page: str) -> list[Vacancy]:
    out = []
    for vid, card in _BELMETA_CARD.findall(page):
        title = clean(_first(r'class="job-title"[^>]*>(.*?)</a>', card))
        if not title:
            continue
        region = _first(r'class="job-data region"\s+title="([^"]*)"', card)
        out.append(Vacancy(
            source="belmeta.com",
            id=vid,
            title=title,
            url=f"https://belmeta.com/jobdesc?id={vid}",
            company=clean(_first(r'class="job-data company">(.*?)</div>', card)),
            salary=clean(_first(r'class="job-data salary">(.*?)</div>', card)),
            location=clean(region) or clean(_first(r'class="job-data region"[^>]*>(.*?)</div>', card)),
            employment="part",            # запрос с фильтром «неполный день»
            snippet=clean(_first(r'<div class="desc">(.*?)</div>', card)),
            published=parse_ru_date(_first(r'<div class="from">(.*?)</div>', card)),
        ))
    return out


def fetch_belmeta(f: Fetcher, queries: list[str], max_age_days: int) -> list[Vacancy]:
    out: list[Vacancy] = []
    df = next((p for p in (1, 3, 7) if max_age_days <= p), 7)
    for q in queries:
        params = {"q": q, "l": "Минск", "jt": "parttime", "sort": "date", "df": str(df)}
        page = f.get("belmeta.com", BELMETA_URL, params)
        if not page:
            continue
        items = parse_belmeta(page)
        out += items
        log.info("belmeta.com «%s»: %d", q, len(items))
    return out


def fetch_all(cfg: dict) -> tuple[list[Vacancy], Fetcher]:
    f = Fetcher()
    q = cfg.get("search_queries") or []
    rq = cfg.get("remote_queries") or []
    age = int(cfg.get("max_age_days", 3))
    vacancies: list[Vacancy] = []
    # Порядок важен: при дублях остаётся первое (оригинальные сайты раньше агрегатора).
    for name, fn in (("rabota.by", lambda: fetch_rabota(f, q, rq, age)),
                     ("praca.by", lambda: fetch_praca(f, q, rq, age)),
                     ("belmeta.com", lambda: fetch_belmeta(f, q, age))):
        try:
            vacancies += fn()
        except Exception:
            log.exception("%s: источник упал целиком", name)
            f.errors[name] = f.errors.get(name, 0) + 1
    return vacancies, f
