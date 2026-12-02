#!/usr/bin/env python3
"""Мониторинг вакансий в Минске → Telegram.

Запуск:
    python monitor.py              обычная проверка (шлёт в Telegram)
    python monitor.py --dry-run    печатает в консоль, ничего не шлёт и не запоминает
    python monitor.py --chat-id    показать chat_id тех, кто написал боту
    python monitor.py --reset      забыть просмотренные вакансии (начать заново)

Переменные окружения: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from notifier import Telegram, esc, format_vacancy
from scoring import Scored, fingerprint, score
from sources import MINSK_TZ, fetch_all

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "data" / "state.json"
MAX_DETAILED = 15        # больше подробных карточек за одну проверку не шлём
KEEP_DAYS = 45           # сколько помнить просмотренные вакансии

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("monitor")


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True),
                          encoding="utf-8")


def prune(d: dict, now: datetime) -> dict:
    cutoff = (now - timedelta(days=KEEP_DAYS)).date().isoformat()
    return {k: v for k, v in d.items() if v >= cutoff}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--chat-id", action="store_true")
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    tg = Telegram(token, chat_id, dry_run=args.dry_run)

    if args.chat_id:
        if not token:
            print("Нет TELEGRAM_BOT_TOKEN")
            return 1
        ids = tg.find_chat_ids()
        if not ids:
            print("Никто ещё не писал боту. Открой бота в Telegram, нажми Start, "
                  "напиши любое сообщение и запусти снова.")
        for cid, name in ids:
            print(f"chat_id = {cid}   ({name})")
        return 0

    if not args.dry_run and (not token or not chat_id):
        log.error("Не заданы TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID — см. README.")
        return 1

    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    state = {} if args.reset else load_state()
    now = datetime.now(MINSK_TZ)
    today = now.date().isoformat()

    seen: dict = state.get("seen", {})
    seen_fp: dict = state.get("seen_fp", {})
    first_run = not state.get("initialized")

    vacancies, fetcher = fetch_all(cfg)
    log.info("Собрано объявлений: %d, ошибок источников: %s", len(vacancies), fetcher.errors)

    fresh: list[Scored] = []
    rejected_stats: dict[str, int] = {}
    batch_keys, batch_fp = set(), set()
    for v in vacancies:
        fp = fingerprint(v)
        if v.key in batch_keys or fp in batch_fp:
            continue
        batch_keys.add(v.key)
        batch_fp.add(fp)
        if v.key in seen or fp in seen_fp:
            continue
        sc = score(v, cfg)
        seen[v.key] = today
        seen_fp[fp] = today
        if sc.rejected:
            reason = sc.rejected.split(":")[0].split(" (")[0]
            rejected_stats[reason] = rejected_stats.get(reason, 0) + 1
            continue
        fresh.append(sc)

    fresh.sort(key=lambda s: s.score, reverse=True)
    log.info("Новых подходящих: %d; отсеяно: %s", len(fresh), rejected_stats)

    # ---- статистика дня
    day = state.get("day") or {}
    if day.get("date") != today:
        day = {"date": today, "found": 0, "sent": 0, "checks": 0, "errors": 0}
    day["checks"] += 1
    day["found"] += len(fresh)
    day["errors"] += sum(fetcher.errors.values())

    # ---- отправка
    to_send = fresh
    if first_run:
        top = int(cfg.get("first_run_top", 10))
        to_send = fresh[:top]
        tg.send("✅ <b>Мониторинг вакансий запущен!</b>\n\n"
                "Проверяю rabota.by, praca.by и belmeta.com каждые 30 минут "
                "(с 8:00 до 23:00) и присылаю только новые подходящие вакансии.\n\n"
                f"Сейчас на сайтах нашлось {len(fresh)} подходящих объявлений — "
                f"вот {len(to_send)} лучших 👇")

    for sc in to_send[:MAX_DETAILED]:
        if tg.send(format_vacancy(sc)):
            day["sent"] += 1
    rest = to_send[MAX_DETAILED:]
    if rest:
        lines = [f"…и ещё {len(rest)} вакансий:"]
        for sc in rest[:40]:
            lines.append(f'• <a href="{esc(sc.vac.url)}">{esc(sc.vac.title)}</a> — {sc.score}')
        tg.send("\n".join(lines))
        day["sent"] += len(rest)

    # ---- предупреждение, если все источники недоступны
    total_requests = sum(fetcher.requests.values())
    if total_requests and not vacancies and state.get("alert_date") != today:
        tg.send("⚠️ Ни один сайт сейчас не отвечает. Если это повторится, "
                "загляни во вкладку Actions на GitHub.")
        state["alert_date"] = today

    # ---- вечерняя сводка
    sh = cfg.get("daily_summary_hour")
    if sh is not None and now.hour >= int(sh) and state.get("summary_date") != today and not first_run:
        tg.send(f"🌙 <b>Итоги дня</b>\nПроверок: {day['checks']}\n"
                f"Новых подходящих вакансий: {day['found']}\n"
                + ("Ошибок сайтов было много — возможно, какой-то сайт сменил вёрстку."
                   if day["errors"] > day["checks"] * 3 else "Всё работает штатно ✅"))
        state["summary_date"] = today

    if args.dry_run:
        log.info("dry-run: состояние не сохраняется")
        return 0

    state.update({"seen": prune(seen, now), "seen_fp": prune(seen_fp, now),
                  "initialized": True, "day": day, "last_run": now.isoformat(timespec="seconds")})
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
