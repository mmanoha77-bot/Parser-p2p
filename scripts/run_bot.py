"""
Этапы 4-5: рабочий бот. Ищет связки (как stage3_spreads.py) и отправляет топ-5 в Telegram.

Правила отправки:
  * НОВАЯ связка (пара бирж «покупка -> продажа») отправляется сразу, при ближайшей проверке;
  * связки, которые уже отправлялись и всё ещё есть, повторяются не чаще раза в 2 часа;
  * новой считается и связка, которая пропадала дольше 30 минут, а затем вернулась,
    и связка, спред которой вырос на 0,30 грн и больше относительно последней отправки;
  * если связок нет - ничего не отправляем.
Состояние (что уже отправлено) хранится в state.json, который GitHub Actions
сохраняет между запусками (кэш).

КАЛЬКУЛЯТОР: напишите боту сумму в гривнах (например 15000, 15 000 или 15к, можно и
«/calc 15000»). При ближайшей проверке бот ответит, сколько можно заработать на этой сумме
по лучшим связкам (с учётом лимитов объявлений). Отвечает только на сообщения из вашего чата.

Токен и chat ID берутся из переменных TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID
(в GitHub - из Secrets). Если их нет, бот работает «вхолостую»: печатает сообщение в лог.
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests

import stage1_fetch as s1
import stage3_spreads as s3

# ---------- НАСТРОЙКИ ----------
STATE_FILE = "state.json"
RESEND_SECONDS = 2 * 3600     # как часто повторять старые связки
NEW_AFTER_GAP = 30 * 60       # связка, не виденная дольше 30 минут, снова считается новой
SPREAD_JUMP = 0.30            # рост спреда на 0,30 грн = новый сигнал
KEEP_SECONDS = 24 * 3600      # сколько хранить память о связке
CALC_MAX_AGE = 3600           # запросы калькулятора старше часа игнорируем
CALC_TOP = 5                  # сколько связок показывать в ответе калькулятора
CALC_MAX_REPLIES = 5          # не больше столько ответов за один запуск
# -------------------------------


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
            return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


def key_of(c):
    return f"{c['buy']['exchange']}>{c['sell']['exchange']}"


def decide(ranked, state, now):
    """Возвращает (список ключей новых связок, нужно ли отправлять)."""
    seen, sent = state.get("seen", {}), state.get("sent", {})
    new = []
    for c in ranked:
        k = key_of(c)
        if (k not in sent
                or now - seen.get(k, 0) > NEW_AFTER_GAP
                or c["spread"] - sent[k] >= SPREAD_JUMP):
            new.append(k)
    due = bool(ranked) and now - state.get("last_sent", 0) >= RESEND_SECONDS
    return new, bool(new) or due


def update_state(state, ranked, now, sent_now):
    seen, sent = state.setdefault("seen", {}), state.setdefault("sent", {})
    for c in ranked:
        seen[key_of(c)] = now
    if sent_now:
        state["last_sent"] = now
        for c in ranked:
            sent[key_of(c)] = c["spread"]
    for k in [k for k, t in seen.items() if now - t > KEEP_SECONDS]:
        seen.pop(k, None)
        sent.pop(k, None)


def local_time():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%H:%M"), "Киев"
    except Exception:  # noqa: BLE001
        return datetime.now(timezone.utc).strftime("%H:%M"), "UTC"


def build_message(ranked, new_keys):
    t, tz = local_time()
    lines = [f"📊 P2P USDT/UAH · {t} ({tz})", ""]
    for i, c in enumerate(ranked, 1):
        mark = " 🆕" if key_of(c) in new_keys else ""
        lines.append(f"{i}. {c['buy']['exchange']} → {c['sell']['exchange']}{mark}")
        lines.append(f"Покупка {c['buy']['price']:.2f} · Продажа {c['sell']['price']:.2f} · "
                     f"Спред {c['spread']:.2f} грн")
        lines.append("")
    if new_keys:
        lines.append("🆕 - новая связка")
    return "\n".join(lines).strip()


def send_telegram(token, chat_id, text):
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat_id, "text": text,
                                "disable_web_page_preview": True}, timeout=20)
    except Exception as e:  # noqa: BLE001  (без текста ошибки: в нём может быть токен)
        raise RuntimeError(f"Telegram: сбой соединения ({type(e).__name__})") from None
    if not r.ok:
        raise RuntimeError(f"Telegram: HTTP {r.status_code} {r.text[:200]}")


# ---------- КАЛЬКУЛЯТОР ----------

HELP_TEXT = ("🧮 Калькулятор профита\n"
             "Отправьте сумму в гривнах, например: 15000, 15 000 или 15к.\n"
             "Я посчитаю профит по лучшим связкам для этой суммы (без комиссий).\n"
             "Ответ приходит при ближайшей проверке (до 10-15 минут).")


def parse_amount(text):
    """'15000', '15 000', '15к', '/calc 15000' -> 15000.0; иначе None."""
    t = (text or "").strip().lower()
    if t.startswith("/"):
        parts = t.split(None, 1)
        t = parts[1] if len(parts) > 1 else ""
    t = re.sub(r"(?<=\d)[\s\u00a0](?=\d)", "", t)
    t = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", t).replace(",", ".")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(к|k|тыс\.?|тис\.?)?\s*(грн|uah|₴)?", t)
    if not m:
        return None
    v = float(m.group(1)) * (1000 if m.group(2) else 1)
    return v if v > 0 else None


def calc_for_amount(buys, sells, amount):
    """Лучшие связки (по одной на пару бирж) для суммы amount грн.
    Связка подходит, если сумма не меньше минимума обоих объявлений.
    Если сумма больше максимума, считаем на максимум (partial)."""
    best = {}
    for b in buys:
        for s in sells:
            spread = s["price"] - b["price"]
            if spread < s3.MIN_SPREAD:
                continue
            lo, hi = max(b["vmin"], s["vmin"]), min(b["vmax"], s["vmax"])
            if hi < lo:
                continue
            lo_uah, hi_uah = lo * b["price"], hi * b["price"]
            if amount < lo_uah:
                continue
            trade = min(amount, hi_uah)
            profit = trade / b["price"] * spread
            cand = {"buy": b, "sell": s, "spread": spread, "trade": trade,
                    "profit": profit, "partial": trade < amount - 0.5}
            key = (b["exchange"], s["exchange"])
            if key not in best or profit > best[key]["profit"]:
                best[key] = cand
    return sorted(best.values(), key=lambda c: c["profit"], reverse=True)


def build_calc_message(amount, results):
    lines = [f"🧮 Сумма: {s1.fmt(amount)} грн", ""]
    if not results:
        lines.append("Для этой суммы подходящих связок нет: лимиты или остаток "
                     "объявлений не позволяют. Попробуйте другую сумму.")
        return "\n".join(lines)
    for i, r in enumerate(results[:CALC_TOP], 1):
        b, s = r["buy"], r["sell"]
        lines.append(f"{i}. {b['exchange']} → {s['exchange']}")
        lines.append(f"Покупка {b['price']:.2f} · Продажа {s['price']:.2f} · "
                     f"Спред {r['spread']:.2f} грн")
        line = f"Профит ≈ {r['profit']:.0f} грн ({r['profit'] / r['trade'] * 100:.1f}%)"
        if r["partial"]:
            line += f" - по одному объявлению можно только {s1.fmt(r['trade'])} грн"
        lines.append(line)
        lines.append("")
    lines.append("Цены на момент проверки, без комиссий и переводов между биржами.")
    return "\n".join(lines)


def get_updates(token, offset):
    try:
        r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates",
                         params={"offset": offset, "timeout": 0,
                                 "allowed_updates": json.dumps(["message"])},
                         timeout=20)
    except Exception as e:  # noqa: BLE001  (без текста ошибки: в нём может быть токен)
        raise RuntimeError(f"Telegram getUpdates: сбой соединения ({type(e).__name__})") from None
    if not r.ok:
        raise RuntimeError(f"Telegram getUpdates: HTTP {r.status_code}")
    return r.json().get("result") or []


def handle_requests(token, chat, state, buys, sells, log, now):
    """Читает сообщения владельца и отвечает калькулятором."""
    updates = get_updates(token, state.get("update_offset", 0))
    if not updates:
        return
    replies = []
    for u in updates:
        msg = u.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != str(chat):
            continue
        if now - msg.get("date", 0) > CALC_MAX_AGE:
            continue
        text = msg.get("text") or ""
        amount = parse_amount(text)
        if amount is None:
            replies.append(HELP_TEXT)
        else:
            replies.append(build_calc_message(amount, calc_for_amount(buys, sells, amount)))
    for text in replies[-CALC_MAX_REPLIES:]:
        send_telegram(token, chat, text)
    log(f"Калькулятор: обработано сообщений {len(replies)}")
    state["update_offset"] = max(u.get("update_id", 0) for u in updates) + 1


def collect(log):
    raw, errors = {"BUY": [], "SELL": []}, []
    for name, side, fn in s1.SOURCES:
        try:
            items, _ = fn()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name} {side}: {type(e).__name__}")
            continue
        raw[side].extend(a for a in items if a["price"])
    buys = s3.clean(raw["BUY"], log, "BUY", "BUY (я покупаю)")
    sells = s3.clean(raw["SELL"], log, "SELL", "SELL (я продаю)")
    total, ranked = s3.find_pairs(buys, sells)
    return ranked[:s3.TOP_N], buys, sells, total, errors


def main():
    lines = []

    def log(t=""):
        print(t)
        lines.append(t)

    now = time.time()
    state = load_state()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    ranked, buys, sells, total, errors = collect(log)
    for e in errors:
        log(f"⚠️ не удалось загрузить: {e}")
    log(f"Пригодных связок: {total}; в топе: {len(ranked)}")

    new_keys, should_send = decide(ranked, state, now)
    sent_now = False
    if should_send:
        text = build_message(ranked, new_keys)
        if token and chat:
            send_telegram(token, chat, text)
            sent_now = True
            log("✅ Сообщение отправлено в Telegram:")
        else:
            log("⚠️ Токен или chat ID не заданы - сообщение НЕ отправлено (холостой режим):")
        log(text)
    else:
        log("Отправлять нечего: новых связок нет, повтор старых ещё рано.")

    update_state(state, ranked, now, sent_now)
    save_state(state)   # сохраняем сразу: что отправлено, то не повторится

    if token and chat:
        try:
            handle_requests(token, chat, state, buys, sells, log, now)
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ Калькулятор: {e if isinstance(e, RuntimeError) else type(e).__name__}")
        save_state(state)

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("```\n" + "\n".join(lines) + "\n```\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())