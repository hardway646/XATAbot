"""
Разовая проверка Kufar — версия для GitHub Actions.

Запускается по расписанию, находит новые объявления об аренде квартир
в Новополоцке дешевле лимита, шлёт их в Telegram и завершается.
Список уже показанных объявлений хранится в state.json рядом со скриптом
(workflow коммитит его обратно в репозиторий).

Переменные окружения:
  BOT_TOKEN  — токен от @BotFather        (обязательно)
  CHAT_ID    — куда слать уведомления     (обязательно)
  MAX_PRICE  — максимальная цена, р./мес. (по умолчанию 600)
"""

import json
import os
import sys
import time
from pathlib import Path

import requests

from bot import fetch_ads, format_ad, parse  # общая логика с основным ботом

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
MAX_PRICE = float(os.environ.get("MAX_PRICE", "600"))

STATE_FILE = Path(__file__).with_name("state.json")
KEEP_SEEN = 3000


def load_seen():
    if not STATE_FILE.exists():
        return set(), False
    try:
        data = json.loads(STATE_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return set(), False
    return set(data.get("seen", [])), bool(data.get("primed"))


def save_seen(seen):
    STATE_FILE.write_text(
        json.dumps({"seen": sorted(seen)[-KEEP_SEEN:], "primed": True},
                   ensure_ascii=False, indent=1),
        "utf-8",
    )


def send(text, photo=None):
    base = f"https://api.telegram.org/bot{BOT_TOKEN}/"
    if photo:
        r = requests.post(base + "sendPhoto", timeout=30, json={
            "chat_id": CHAT_ID, "photo": photo,
            "caption": text, "parse_mode": "HTML",
        })
        if r.ok and r.json().get("ok"):
            return True
    r = requests.post(base + "sendMessage", timeout=30, json={
        "chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
    })
    if not (r.ok and r.json().get("ok")):
        print("Telegram отклонил сообщение:", r.text, file=sys.stderr)
        return False
    return True


def main():
    if not BOT_TOKEN or not CHAT_ID:
        sys.exit("Не заданы BOT_TOKEN и/или CHAT_ID (см. Settings → Secrets).")

    seen, primed = load_seen()
    ads = [parse(a) for a in fetch_ads()]
    print(f"получено объявлений: {len(ads)}, известно раньше: {len(seen)}")

    fresh = [a for a in ads if a["id"] not in seen]
    for a in ads:
        seen.add(a["id"])

    if not primed:
        save_seen(seen)
        print(f"первый запуск: запомнил {len(fresh)} объявлений, рассылать не буду")
        return

    sent = 0
    for a in reversed(fresh):          # самые старые из новых — первыми
        if a["price"] is None or a["price"] > MAX_PRICE:
            continue
        if send(format_ad(a), photo=a["photo"]):
            sent += 1
        time.sleep(0.5)

    save_seen(seen)
    print(f"новых: {len(fresh)}, отправлено (до {MAX_PRICE:.0f} р.): {sent}")


if __name__ == "__main__":
    main()
