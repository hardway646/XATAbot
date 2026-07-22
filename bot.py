"""
Telegram-бот: следит за новыми объявлениями об аренде квартир в Новополоцке
на Kufar и присылает уведомление, когда появляется новое дешевле лимита.

Источник: https://re.kufar.by/l/novopolock/snyat/kvartiru?cur=BYR
Запуск:   python bot.py
"""

import html
import json
import logging
import os
import threading
import time
from pathlib import Path

import requests

# ---------------------------------------------------------------- конфигурация

# ВНИМАНИЕ: если код уходит в публичный репозиторий — оставьте здесь пустую
# строку и передавайте токен через переменную окружения / GitHub Secrets.
TOKEN = ""

BOT_TOKEN = (os.getenv("BOT_TOKEN") or TOKEN).strip()
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "60"))       # секунд между проверками
DEFAULT_MAX_PRICE = int(os.getenv("MAX_PRICE", "600"))        # BYN в месяц

API_URL = "https://api.kufar.by/search-api/v2/search/rendered-paginated"
API_PARAMS = {
    "cat": "1010",                                            # квартиры
    "typ": "let",                                             # аренда (а не продажа)
    "cur": "BYR",
    "gtsy": "country-belarus~province-vitebskaja_oblast~locality-novopolock",
    "lang": "ru",
    "sort": "lst.d",                                          # сначала новые
    "size": "42",
}
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

STATE_FILE = Path(__file__).with_name("state.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("xatabot")


# ---------------------------------------------------------------------- состояние

class State:
    """Подписчики, уже показанные объявления и offset для getUpdates."""

    def __init__(self):
        self.lock = threading.Lock()
        data = {}
        if STATE_FILE.exists():
            try:
                data = json.loads(STATE_FILE.read_text("utf-8"))
            except (OSError, ValueError):
                log.warning("не удалось прочитать %s, начинаю с нуля", STATE_FILE.name)
        self.chats = {int(k): v for k, v in data.get("chats", {}).items()}
        self.seen = set(data.get("seen", []))
        self.offset = data.get("offset", 0)
        self.primed = data.get("primed", False)

    def save(self):
        payload = {
            "chats": self.chats,
            # держим список ограниченным, чтобы файл не рос бесконечно
            "seen": sorted(self.seen)[-3000:],
            "offset": self.offset,
            "primed": self.primed,
        }
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), "utf-8")
        tmp.replace(STATE_FILE)


state = State()


# ------------------------------------------------------------------- telegram api

def tg(method, **params):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    try:
        r = requests.post(url, json=params, timeout=params.get("timeout", 20) + 15)
        body = r.json()
    except (requests.RequestException, ValueError) as e:
        log.warning("telegram %s: %s", method, e)
        return None
    if not body.get("ok"):
        log.warning("telegram %s: %s", method, body.get("description"))
        return None
    return body["result"]


def send(chat_id, text, photo=None):
    if photo:
        if tg("sendPhoto", chat_id=chat_id, photo=photo, caption=text, parse_mode="HTML"):
            return
        # фото могло не подгрузиться — шлём хотя бы текст
    tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
       disable_web_page_preview=False)


# ----------------------------------------------------------------------- kufar

def fetch_ads(attempts=3):
    """Список объявлений с Kufar. Разовые сетевые сбои переживаем молча."""
    for attempt in range(1, attempts + 1):
        try:
            r = requests.get(API_URL, params=API_PARAMS, headers=HEADERS, timeout=30)
            r.raise_for_status()
            return r.json().get("ads", [])
        except (requests.RequestException, ValueError):
            if attempt == attempts:
                raise
            log.warning("kufar не ответил (попытка %d из %d), повторяю", attempt, attempts)
            time.sleep(5 * attempt)


def param(ad, name):
    """Значение параметра объявления. Kufar иногда отдаёт его списком."""
    for p in ad.get("ad_parameters") or []:
        if p.get("p") == name:
            value = p.get("vl")
            if isinstance(value, list):
                value = ", ".join(str(v) for v in value if v not in ("", None))
            return value or None
    return None


def image_url(ad):
    images = ad.get("images") or []
    if not images:
        return None
    img = images[0]
    path = img.get("path")
    if not path:
        return None
    if img.get("yams_storage"):
        return f"https://yams.kufar.by/api/v1/kufar-ads/images/{path}?rule=gallery"
    return f"https://rms.kufar.by/v1/gallery/{path}"


def parse(ad):
    """Достаём из объявления только то, что нужно для сообщения."""
    price = ad.get("price_byn")
    return {
        "id": str(ad.get("ad_id") or ad.get("list_id")),
        "title": ad.get("subject") or "Квартира",
        "price": int(price) / 100 if price is not None else None,   # копейки → рубли
        "rooms": param(ad, "rooms"),
        "size": param(ad, "size"),
        "floor": param(ad, "floor"),
        "floors": param(ad, "re_number_floors"),
        "address": ad.get("body_short") or "",
        "link": ad.get("ad_link") or f"https://re.kufar.by/vi/{ad.get('ad_id')}",
        "photo": image_url(ad),
        "time": ad.get("list_time", ""),
    }


def format_ad(a):
    bits = []
    if a["rooms"]:
        bits.append(f"{a['rooms']} комн.")
    if a["size"]:
        bits.append(f"{a['size']} м²")
    if a["floor"]:
        bits.append(f"этаж {a['floor']}"
                    + (f" из {a['floors']}" if a["floors"] else ""))

    price = f"{a['price']:.0f} р./мес." if a["price"] is not None else "цена не указана"
    lines = [
        f"🏠 <b>{html.escape(a['title'])}</b>",
        f"💰 <b>{price}</b>",
    ]
    if bits:
        lines.append("📐 " + " · ".join(html.escape(str(b)) for b in bits))
    if a["address"]:
        lines.append("📍 " + html.escape(a["address"][:200]))
    lines.append(f'\n<a href="{a["link"]}">Открыть на Kufar</a>')
    return "\n".join(lines)


# -------------------------------------------------------------------- проверка

def check_once():
    try:
        ads = fetch_ads()
    except requests.RequestException as e:
        log.warning("kufar недоступен: %s", e)
        return

    fresh = []
    with state.lock:
        for ad in ads:
            a = parse(ad)
            if a["id"] in state.seen:
                continue
            state.seen.add(a["id"])
            fresh.append(a)

        first_run = not state.primed
        state.primed = True
        chats = dict(state.chats)
        state.save()

    if first_run:
        log.info("первый запуск: запомнил %d объявлений, рассылать не буду", len(fresh))
        return

    if fresh:
        log.info("новых объявлений: %d", len(fresh))

    # самые старые из новых — первыми
    for a in reversed(fresh):
        if a["price"] is None:
            continue
        text = format_ad(a)
        for chat_id, cfg in chats.items():
            if not cfg.get("active", True):
                continue
            if a["price"] <= cfg.get("max_price", DEFAULT_MAX_PRICE):
                send(chat_id, text, photo=a["photo"])
                time.sleep(0.4)   # не упираемся в лимиты Telegram


def watcher():
    while True:
        try:
            check_once()
        except Exception:
            log.exception("ошибка в цикле проверки")
        time.sleep(CHECK_INTERVAL)


# -------------------------------------------------------------------- команды

HELP = (
    "Слежу за новыми объявлениями об аренде квартир в Новополоцке на Kufar.\n\n"
    "/start — включить уведомления\n"
    "/stop — выключить\n"
    "/price 600 — установить максимальную цену, р./мес.\n"
    "/last — показать свежие подходящие объявления\n"
    "/status — текущие настройки"
)


def cmd_last(chat_id, max_price):
    try:
        ads = [parse(a) for a in fetch_ads()]
    except requests.RequestException as e:
        send(chat_id, f"Kufar не отвечает: {html.escape(str(e))}")
        return
    hits = [a for a in ads if a["price"] is not None and a["price"] <= max_price][:5]
    if not hits:
        send(chat_id, f"Сейчас нет объявлений дешевле {max_price} р./мес.")
        return
    for a in hits:
        send(chat_id, format_ad(a), photo=a["photo"])
        time.sleep(0.4)


def handle(message):
    chat_id = message["chat"]["id"]
    text = (message.get("text") or "").strip()
    cmd, _, arg = text.partition(" ")
    cmd = cmd.split("@")[0].lower()

    with state.lock:
        cfg = state.chats.setdefault(
            chat_id, {"active": True, "max_price": DEFAULT_MAX_PRICE}
        )

        if cmd == "/start":
            cfg["active"] = True
            reply = (f"Готово. Пришлю сообщение, как только появится новая квартира "
                     f"дешевле {cfg['max_price']} р./мес.\n\n{HELP}")
        elif cmd == "/stop":
            cfg["active"] = False
            reply = "Уведомления выключены. /start — включить обратно."
        elif cmd == "/price":
            try:
                value = int(float(arg.replace(",", ".")))
                if not 1 <= value <= 100000:
                    raise ValueError
            except ValueError:
                reply = "Нужно число, например: /price 600"
            else:
                cfg["max_price"] = value
                reply = f"Максимальная цена: {value} р./мес."
        elif cmd == "/status":
            reply = (f"Уведомления: {'включены' if cfg['active'] else 'выключены'}\n"
                     f"Максимальная цена: {cfg['max_price']} р./мес.\n"
                     f"Проверяю каждые {CHECK_INTERVAL} сек.")
        elif cmd == "/last":
            reply = None
        else:
            reply = HELP

        max_price = cfg["max_price"]
        state.save()

    if cmd == "/last":
        cmd_last(chat_id, max_price)
    else:
        send(chat_id, reply)


def poll_updates():
    tg("setMyCommands", commands=[
        {"command": "start", "description": "включить уведомления"},
        {"command": "stop", "description": "выключить уведомления"},
        {"command": "price", "description": "максимальная цена, р./мес."},
        {"command": "last", "description": "свежие подходящие объявления"},
        {"command": "status", "description": "текущие настройки"},
    ])
    while True:
        updates = tg("getUpdates", offset=state.offset + 1, timeout=30)
        if updates is None:
            time.sleep(5)
            continue
        for u in updates:
            state.offset = max(state.offset, u["update_id"])
            message = u.get("message") or u.get("edited_message")
            if message and message.get("text"):
                try:
                    handle(message)
                except Exception:
                    log.exception("ошибка обработки команды")
        if updates:
            with state.lock:
                state.save()


def main():
    if not BOT_TOKEN:
        raise SystemExit(
            "Не задан токен.\n"
            "Получите его у @BotFather и впишите в bot.py в строку:\n"
            '  TOKEN = "123456:ABC..."'
        )
    me = tg("getMe")
    if not me:
        raise SystemExit("Токен не подошёл — Telegram не отвечает на getMe.")
    log.info("бот @%s запущен, проверка каждые %d сек.", me["username"], CHECK_INTERVAL)

    threading.Thread(target=watcher, daemon=True).start()
    poll_updates()


if __name__ == "__main__":
    main()
