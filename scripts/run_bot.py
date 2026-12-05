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

ФИЛЬТР ОПИСАНИЙ: из расчёта убираются объявления, где в описании (Binance, Bybit) или в названии
способа оплаты есть требование QR-кода, оплаты на «банку» (монобанку), на компанию / ФОП / КВЕД, «конверт».
У OKX текста описания в данных нет, поэтому там этот фильтр не работает.
Слова можно менять в BAD_PATTERNS. В логе видно, что именно было убрано.

КАЛЬКУЛЯТОР (личные сообщения боту, ответ при ближайшей проверке). Величины: зазор (спред),
бюджет, круги (сколько раз повторить цикл покупка-продажа), профит. Любые три из них -> четвёртая:
  «1.5 15000 3»                 - зазор 1,5, бюджет 15 000, 3 круга -> профит
  «1.5 15000 3 500»             - порядок: зазор, бюджет, круги, профит (недостающее считается)
  «зазор 1.5 бюджет 15к круги 3» - то же словами
  «15000 1.5»                   - один круг
  «15000»                       - лучшие связки на рынке для этой суммы
Кнопка «🧮 Калькулятор» под полем ввода показывает подсказку. Отвечает всем, кто написал боту
(CALC_FOR_EVERYONE). Сигналы со связками получает только владелец.

Токен и chat ID берутся из переменных TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID
(в GitHub - из Secrets). Если их нет, бот работает «вхолостую»: печатает сообщение в лог.
"""
import json
import math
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
CALC_TOP = 5                  # сколько связок показывать в ответе «по сумме»
CALC_MAX_REPLIES = 10         # не больше столько ответов за один запуск
CALC_MAX_PER_CHAT = 3         # не больше столько ответов одному человеку за запуск
CALC_FOR_EVERYONE = True      # True: калькулятор отвечает всем; False: только владельцу
FILTER_TEXT = True            # убирать объявления по описанию (см. BAD_PATTERNS)
SHOW_REMOVED_SAMPLES = 8      # сколько примеров убранных объявлений печатать в лог

# Что считать «плохим» объявлением. Текст приводится к нижнему регистру.
BAD_PATTERNS = [
    ("QR-код", r"\bqr\b|qr[\s-]?код|кюар|кьюар|кью[\s-]?ар|куар"),
    ("компания / ФОП / КВЕД", r"\bкв[еэ]д|\bkved|\bфоп\b|\bтов\b|юр\.?\s?лиц|юрлиц|юридич|компани|\bооо\b"),
    ("банка (монобанка)", r"(?:на|через)\s+(?:моно\s*)?банк[ауой]\b|моно\s*банк[ауой]\b|\bjar\b|баночк"),
    ("конверт", r"\bконверт(?:[ауыиеой]|ом|ах|ами|ов)?\b"),
]
# Если перед словом стоит отрицание («без QR», «не ФОП»), объявление не убираем.
NEGATION = re.compile(r"\b(?:не|нет|без|no|not|ні|немає)\b")
# -------------------------------

REPLY_KB = {"keyboard": [[{"text": "🧮 Калькулятор"}]],
            "resize_keyboard": True, "is_persistent": True}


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
    lines.append("🧮 Посчитать профит: кнопка «Калькулятор» или напишите боту, "
                 "например: 1.5 15000 3 (зазор, бюджет, круги)")
    return "\n".join(lines).strip()


def send_telegram(token, chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json=payload, timeout=20)
    except Exception as e:  # noqa: BLE001  (без текста ошибки: в нём может быть токен)
        raise RuntimeError(f"Telegram: сбой соединения ({type(e).__name__})") from None
    if not r.ok:
        raise RuntimeError(f"Telegram: HTTP {r.status_code} {r.text[:200]}")


def send_signal(token, chat_id, text):
    """Сообщение со связками + кнопка «Калькулятор». Если Telegram отклонил кнопку - без неё."""
    try:
        send_telegram(token, chat_id, text, REPLY_KB)
    except RuntimeError:
        send_telegram(token, chat_id, text)


# ---------- ФИЛЬТР ОПИСАНИЙ ----------

def bad_reason(ad):
    """(причина, фрагмент текста) если объявление нужно убрать, иначе None."""
    text = ((ad.get("text") or "") + " " + " ".join(ad.get("methods") or [])).lower()
    for label, pat in BAD_PATTERNS:
        for m in re.finditer(pat, text):
            if NEGATION.search(text[max(0, m.start() - 25):m.start()]):
                continue
            snippet = text[max(0, m.start() - 20):m.end() + 20].replace("\n", " ")
            return label, snippet
    return None


def drop_bad(ads, log):
    if not FILTER_TEXT:
        return ads
    kept, removed, per_ex = [], [], {}
    for a in ads:
        r = bad_reason(a)
        if r:
            removed.append((a, r))
            per_ex[a["exchange"]] = per_ex.get(a["exchange"], 0) + 1
        else:
            kept.append(a)
    if removed:
        log(f"Фильтр описаний: убрано {len(removed)} из {len(ads)} (" +
            ", ".join(f"{k}: {v}" for k, v in sorted(per_ex.items())) + ")")
        for a, (label, snippet) in removed[:SHOW_REMOVED_SAMPLES]:
            log(f"   - {a['exchange']} {a['price']:.2f}: {label}: «{snippet.strip()}»")
    return kept


# ---------- КАЛЬКУЛЯТОР ----------

HELP_TEXT = ("🧮 Калькулятор профита\n"
             "Напишите: зазор, бюджет, круги (сколько раз повторить цикл), профит. "
             "Любые три значения, четвёртое я посчитаю.\n\n"
             "Примеры:\n"
             "1.5 15000 3 - зазор 1,5 грн, бюджет 15 000, 3 круга -> профит\n"
             "1.5 15000 - один круг\n"
             "1.5 - 15000 - 3 - 500 - по порядку: зазор, бюджет, круги, профит\n"
             "зазор 1.5 круги 4 профит 2000 - посчитаю нужный бюджет\n"
             "бюджет 20к круги 3 профит 1500 - посчитаю нужный зазор\n"
             "зазор 1.5 бюджет 15к профит 3000 - сколько нужно кругов\n"
             "15000 - покажу лучшие связки на рынке для этой суммы\n\n"
             "Расчёт без комиссий. Ответ приходит при ближайшей проверке (до 10-15 минут).")

KEYWORDS = {
    "budget": ("бюджет", "budget", "сумма", "сума"),
    "spread": ("зазор", "спред", "разниц", "різниц", "spread", "gap"),
    "profit": ("профит", "профіт", "прибыль", "прибут", "profit"),
    "rounds": ("круг", "раунд", "цикл", "оборот", "round"),
    "price": ("цена", "ціна", "курс", "price"),
}


def _field_of(word):
    for field, keys in KEYWORDS.items():
        if any(word.startswith(k) for k in keys):
            return field
    return None


def parse_request(text):
    """Разбирает сообщение: словарь из ключей spread / budget / rounds / profit / price или None.
    Числа можно подписывать словами («зазор 1.5», «круги 3», «3 круга») или писать по порядку:
    зазор, бюджет, круги, профит (удобно через дефис: 1.5 - 15000 - 3 - 500)."""
    t = (text or "").strip().lower()
    if t.startswith("/"):
        parts = t.split(None, 1)
        t = parts[1] if len(parts) > 1 else ""

    def join_thousands(m):                 # «15 000» -> «15000»; «3 500» после других чисел не склеиваем
        if len(m.group(1)) == 1 and re.search(r"\d", t[:m.start()]):
            return m.group(0)
        return re.sub(r"\s", "", m.group(0))

    t = re.sub(r"\b(\d{1,3})(?:\s\d{3})+(?!\d)", join_thousands, t)
    t = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", t).replace(",", ".")
    tokens = re.findall(r"[a-zа-яёіїє]+|\d+(?:\.\d+)?", t)
    vals, free, label, i = {}, [], None, 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok[0].isdigit():
            label = _field_of(tok) or label
            i += 1
            continue
        v, j = float(tok), i + 1
        mult = j < len(tokens) and tokens[j] in ("к", "k", "тыс", "тис")
        if mult:
            j += 1
        field, label = label, None
        if field in ("spread", "price", "rounds"):
            mult = False
        if mult:
            v *= 1000
        if field:
            vals.setdefault(field, v)
        elif (j < len(tokens) and _field_of(tokens[j]) == "rounds"
              and v == int(v) and v < 100):          # «3 круга»
            vals.setdefault("rounds", v)
            j += 1
        else:
            free.append(v)
        i = j
    small_int = []
    for v in free:                                   # числа без подписи
        if v >= 100:
            if "budget" not in vals:
                vals["budget"] = v
            elif "profit" not in vals:
                vals["profit"] = v
        elif v != int(v):
            vals.setdefault("spread", v)             # дробное небольшое = зазор
        else:
            small_int.append(v)
    for v in small_int:                              # целые небольшие: зазор, затем круги
        if "spread" not in vals:
            vals["spread"] = v
        elif "rounds" not in vals:
            vals["rounds"] = v
    vals = {k: v for k, v in vals.items() if v > 0}
    return vals or None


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


def build_solve_message(req, buys, sells):
    """Из любых трёх величин (зазор, бюджет, круги, профит) считает четвёртую."""
    own_price = req.get("price")
    p = own_price or (s3.reference_price(buys, "BUY") if buys else None)
    if not p:
        return "Не удалось получить цены рынка. Попробуйте позже."
    s, B, N, P = (req.get(k) for k in ("spread", "budget", "rounds", "profit"))
    if s and B:
        per = B * s / p
        if N:
            P, what = per * N, "profit"
        elif P:
            N, what = P / per, "rounds"
        else:
            N, P, what = 1.0, per, "profit"
    elif P and s:
        N = N or 1.0
        B, what = P * p / (s * N), "budget"
    elif B and P:
        N = N or 1.0
        s, what = P * p / (B * N), "spread"
    else:
        return HELP_TEXT
    per_round = B * s / p
    n_text = f"{N:g}" if float(N).is_integer() else f"{N:.1f} (нужно {math.ceil(N)} полных)"
    rows = [("spread", f"Зазор: {s:.2f} грн за 1 USDT"),
            ("budget", f"Бюджет: {s1.fmt(B)} грн"),
            ("rounds", f"Круги: {n_text}"),
            ("profit", f"Профит: {s1.fmt(P)} грн ({P / B * 100:.1f}% от бюджета)")]
    lines = ["🧮 Расчёт", ""]
    for key, text in rows:
        lines.append(("➜ " if key == what else "") + text)
    if float(N) != 1.0:
        lines.append(f"Профит за один круг: {s1.fmt(per_round)} грн")
    if float(N).is_integer() and 1 < N <= 365:
        reinvest = B * ((1 + s / p) ** N - 1)
        lines.append(f"С реинвестом (прибыль идёт в оборот): ≈ {s1.fmt(reinvest)} грн")
    lines.append(f"Цена покупки: {p:.2f} ({'ваша' if own_price else 'рынок сейчас'}), "
                 f"продажа ≈ {p + s:.2f}")
    lines.append("")
    ok = [r for r in calc_for_amount(buys, sells, B) if r["spread"] >= s]
    if ok:
        r = ok[0]
        note = f" (по лимиту объявления до {s1.fmt(r['trade'])} грн)" if r["partial"] else ""
        lines.append(f"✅ Сейчас такой зазор есть: {r['buy']['exchange']} → "
                     f"{r['sell']['exchange']}, спред {r['spread']:.2f}{note}")
    else:
        lines.append("❌ Для этой суммы связки с таким зазором сейчас нет.")
    lines.append("Без комиссий и переводов между биржами."
                 + (" Повторные круги предполагают тот же зазор, на рынке он меняется."
                    if float(N) != 1.0 else ""))
    return "\n".join(lines)


def reply_for(text, buys, sells):
    req = parse_request(text)
    if not req:
        return HELP_TEXT
    if set(req) == {"budget"}:
        return build_calc_message(req["budget"], calc_for_amount(buys, sells, req["budget"]))
    return build_solve_message(req, buys, sells)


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


def handle_requests(token, owner_chat, state, buys, sells, log, now):
    """Читает личные сообщения боту и отвечает калькулятором."""
    updates = get_updates(token, state.get("update_offset", 0))
    if not updates:
        return
    jobs = []
    for u in updates:
        msg = u.get("message") or {}
        chat = msg.get("chat") or {}
        if chat.get("type") != "private" or (msg.get("from") or {}).get("is_bot"):
            continue
        if not CALC_FOR_EVERYONE and str(chat.get("id")) != str(owner_chat):
            continue
        if now - msg.get("date", 0) > CALC_MAX_AGE:
            continue
        jobs.append((chat["id"], reply_for(msg.get("text") or "", buys, sells)))
    per_chat, limited = {}, []
    for chat_id, text in reversed(jobs):              # оставляем самые свежие
        if per_chat.get(chat_id, 0) < CALC_MAX_PER_CHAT:
            per_chat[chat_id] = per_chat.get(chat_id, 0) + 1
            limited.append((chat_id, text))
    limited = list(reversed(limited))[-CALC_MAX_REPLIES:]
    sent = 0
    for chat_id, text in limited:
        try:
            send_telegram(token, chat_id, text, REPLY_KB if text == HELP_TEXT else None)
            sent += 1
        except RuntimeError as e:
            if "HTTP 4" in str(e):                    # человек заблокировал бота и т.п. - пропускаем
                log(f"⚠️ Калькулятор: не удалось ответить в чат ({e})")
                continue
            raise
    log(f"Калькулятор: сообщений {len(jobs)}, отправлено ответов {sent}")
    state["update_offset"] = max(u.get("update_id", 0) for u in updates) + 1


# ---------- СБОР ДАННЫХ И ЗАПУСК ----------

def collect(log):
    raw, errors = {"BUY": [], "SELL": []}, []
    for name, side, fn in s1.SOURCES:
        try:
            items, _ = fn()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name} {side}: {type(e).__name__}")
            continue
        raw[side].extend(a for a in items if a["price"])
    for side in raw:
        raw[side] = drop_bad(raw[side], log)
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
            send_signal(token, chat, text)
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