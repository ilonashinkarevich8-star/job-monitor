"""Оценка релевантности вакансии по правилам из config.yaml."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sources import MINSK_TZ, Vacancy


def norm(s: str) -> str:
    return (s or "").lower().replace("ё", "е")


def _has(text: str, words) -> str | None:
    for w in words or []:
        if norm(w) in text:
            return w
    return None


@dataclass
class Scored:
    vac: Vacancy
    score: int = 0
    category: str = ""
    reasons: list[str] = field(default_factory=list)
    rejected: str = ""   # причина отказа, если отброшена


PART_MARKERS = ["подработ", "неполн", "частичн", "гибкий график", "свободный график",
                "для студент", "студент", "проектн", "фриланс", "по выходным", "вечерн"]
NOEXP_MARKERS = ["без опыта", "опыт не важен", "опыт не обязателен", "не имеет значения",
                 "обучим", "обучение"]


def score(vac: Vacancy, cfg: dict) -> Scored:
    s = Scored(vac)
    title = norm(vac.title)
    body = norm(" ".join([vac.snippet, vac.company, " ".join(vac.extra)]))
    full = f"{title} {body}"

    if w := _has(title, cfg.get("exclude_title")):
        s.rejected = f"стоп-слово в названии: {w}"
        return s
    if w := _has(full, cfg.get("exclude_text")):
        s.rejected = f"подозрительное: {w}"
        return s
    if vac.employment == "full" and not _has(full, ["подработ"]):
        s.rejected = "полная занятость"
        return s

    # --- направление: берём лучшее совпадение
    best, best_cat = 0, ""
    for cat_id, cat in (cfg.get("categories") or {}).items():
        w = int(cat.get("weight", 50))
        ctx = cat.get("context")
        for where, text, k in (("title", title, 1.0), ("body", body, 0.5)):
            if not _has(text, cat.get("keywords")):
                continue
            if ctx and not _has(full, ctx):
                continue
            pts = int(w * k)
            if pts > best:
                best, best_cat = pts, cat_id
            break
    if not best:
        s.rejected = "не по профилю"
        return s
    s.score = best
    s.category = best_cat
    s.reasons.append((cfg["categories"][best_cat].get("label") or best_cat))

    # --- бонусы
    b = cfg.get("bonus") or {}
    if vac.employment in ("part", "project", "part_or_project") or _has(full, PART_MARKERS):
        s.score += int(b.get("part_or_project", 0))
    if vac.remote or _has(full, ["удален", "удалён", "remote", "из дома"]):
        s.score += int(b.get("remote", 0))
        s.reasons.append("удалёнка/гибрид")
    if vac.no_experience or _has(full, NOEXP_MARKERS):
        s.score += int(b.get("no_experience", 0))
        s.reasons.append("можно без опыта")
    if _has(full, ["студент", "гибкий график", "свободный график", "подработ", "по выходным"]):
        s.score += int(b.get("student_friendly", 0))
    if vac.salary:
        s.score += int(b.get("salary_shown", 0))

    # --- метро
    pm = [norm(x) for x in cfg.get("preferred_metro") or []]
    pl = [norm(x) for x in cfg.get("preferred_metro_lines") or []]
    if pm or pl:
        st = [norm(x) for x in vac.metro]
        ln = [norm(x) for x in vac.metro_lines]
        near = any(x in st for x in pm) or any(x in ln for x in pl)
        if near:
            s.score += int(cfg.get("metro_bonus", 0))
            s.reasons.append("рядом с твоим метро")
        elif cfg.get("metro_strict") and not vac.remote:
            s.rejected = "не у выбранного метро"
            return s

    # --- свежесть
    max_age = int(cfg.get("max_age_days", 3))
    if vac.published and vac.published < datetime.now(MINSK_TZ) - timedelta(days=max_age + 0.5):
        s.rejected = "старое объявление"
        return s

    if s.score < int(cfg.get("min_score", 60)):
        s.rejected = f"низкий балл ({s.score})"
    return s


_JUNK = re.compile(r"\b(ооо|оао|зао|одо|чуп|уп|ип|чтуп)\b|[^\w]+")


def fingerprint(vac: Vacancy) -> str:
    """Ключ для склейки одной и той же вакансии с разных сайтов."""
    t = _JUNK.sub(" ", norm(vac.title)).split()
    c = _JUNK.sub(" ", norm(vac.company)).split()
    return " ".join(t) + "|" + " ".join(c)
