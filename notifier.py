"""Отправка сообщений в Telegram через Bot API."""
from __future__ import annotations

import html
import logging
import time

import requests

from scoring import Scored

log = logging.getLogger("telegram")

API = "https://api.telegram.org/bot{token}/{method}"
EMOJI = {"smm": "📱", "barista": "☕", "beauty_admin": "💅", "cosmetology": "✨",
         "secondary": "🔹"}


def esc(s: str) -> str:
    return html.escape(s or "", quote=False)


def format_vacancy(sc: Scored) -> str:
    v = sc.vac
    icon = EMOJI.get(sc.category, "🔹")
    fire = "🔥 " if sc.score >= 90 else ""
    lines = [f"{fire}{icon} <b>{esc(v.title)}</b>"]
    if v.company:
        lines.append(f"🏢 {esc(v.company)}")
    lines.append(f"💰 {esc(v.salary) if v.salary else 'з/п не указана'}")
    place = ", ".join(v.metro[:3])
    if place:
        lines.append(f"🚇 {esc(place)}")
    elif v.location and not v.remote:
        lines.append(f"📍 {esc(v.location[:80])}")
    emp = {"part": "частичная", "project": "проектная",
           "part_or_project": "частичная/проектная"}.get(v.employment)
    tags = [t for t in [emp, "удалёнка" if v.remote else None] if t]
    if tags:
        lines.append(f"⏰ {esc(' · '.join(tags))}")
    lines.append(f"⭐ {sc.score} — {esc(', '.join(sc.reasons))}")
    lines.append(f'🔗 <a href="{html.escape(v.url)}">Открыть на {esc(v.source)}</a>')
    return "\n".join(lines)


class Telegram:
    def __init__(self, token: str | None, chat_id: str | None, dry_run: bool = False):
        self.token, self.chat_id, self.dry_run = token, chat_id, dry_run
        self.sent = 0

    def call(self, method: str, **data):
        r = requests.post(API.format(token=self.token, method=method), data=data, timeout=20)
        return r.json()

    def send(self, text: str) -> bool:
        if self.dry_run or not self.token or not self.chat_id:
            print("\n" + "-" * 50 + "\n" + text)
            return True
        for _ in range(3):
            try:
                res = self.call("sendMessage", chat_id=self.chat_id, text=text[:4000],
                                parse_mode="HTML", disable_web_page_preview="true")
            except requests.RequestException as e:
                log.warning("Telegram: %s", e)
                time.sleep(3)
                continue
            if res.get("ok"):
                self.sent += 1
                time.sleep(1.1)   # лимит Telegram: ~1 сообщение/сек в один чат
                return True
            retry = (res.get("parameters") or {}).get("retry_after")
            if retry:
                time.sleep(int(retry) + 1)
                continue
            log.error("Telegram ответил ошибкой: %s", res.get("description"))
            return False
        return False

    def find_chat_ids(self) -> list[tuple[str, str]]:
        """Возвращает (chat_id, имя) всех, кто писал боту."""
        res = self.call("getUpdates")
        found = {}
        for u in res.get("result", []):
            msg = u.get("message") or u.get("my_chat_member") or {}
            chat = msg.get("chat") or {}
            if chat.get("id"):
                name = chat.get("username") or chat.get("first_name") or chat.get("title") or ""
                found[str(chat["id"])] = name
        return list(found.items())
