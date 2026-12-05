"""
Этапы 2-3: фильтр нерыночных объявлений + поиск связок со спредом от 0,90 грн.

Связка = купить USDT по цене A (сторона BUY) и продать по цене B (сторона SELL),
спред = B - A. Площадки могут быть любыми, в том числе одна и та же.

Объявление считается пригодным, если:
  1) цена не «слишком хороша для рынка» (выброс вроде покупки по 41.00 при рынке 46-47);
  2) процент выполненных сделок не слишком низкий;
  3) есть остаток, а лимиты дают сделку в диапазоне LIMIT_MIN_UAH ... LIMIT_MAX_UAH.
Связка пригодна, если у объявлений покупки и продажи ПЕРЕСЕКАЕТСЯ допустимый
объём (можно реально купить и тут же продать одну и ту же сумму USDT).
Банки НЕ учитываются (по вашему решению).
"""
import os
import statistics
import sys

import stage1_fetch as s1

# ---------- НАСТРОЙКИ (можно менять) ----------
MIN_SPREAD = 0.90            # минимальный спред, грн за 1 USDT
MAX_PRICE_DEVIATION = 0.05   # покупка дешевле / продажа дороже эталона больше чем на 5% = нерыночная
REF_TOP = 5                  # эталон цены = медиана лучших 5 цен каждой биржи
MIN_COMPLETION = 80.0        # минимум % выполненных сделок (если известен)
LIMIT_MIN_UAH = 400          # сделки только от этой суммы, грн
LIMIT_MAX_UAH = 50000        # ...и до этой суммы, грн (объявления вне диапазона не берём)
MIN_DEAL_UAH = LIMIT_MIN_UAH # минимальный объём сделки в грн, чтобы связка имела смысл
TOP_N = 5                    # сколько связок в топе
s1.PAGES = 5                 # страниц по 10 объявлений у Binance и Bybit
# -----------------------------------------------


def usable_range(a):
    """Допустимый объём сделки по объявлению в USDT: (мин, макс) или None.
    Учитываются лимиты объявления и диапазон LIMIT_MIN_UAH ... LIMIT_MAX_UAH."""
    p, avail = a["price"], a["avail"]
    if not avail or avail <= 0:
        return None
    lo_uah = max(a["min"] or 0, LIMIT_MIN_UAH)
    hi_uah = min(a["max"] or float("inf"), LIMIT_MAX_UAH)
    vmin = lo_uah / p
    vmax = min(hi_uah / p, avail)
    if vmax < vmin or vmax * p < MIN_DEAL_UAH:
        return None
    return vmin, vmax


def reference_price(ads, side):
    """Эталон цены стороны: медиана лучших REF_TOP цен каждой биржи.
    Не зависит от глубины стакана (в отличие от медианы всего списка)."""
    by_ex = {}
    for a in ads:
        by_ex.setdefault(a["exchange"], []).append(a["price"])
    top = []
    for prices in by_ex.values():
        prices.sort(reverse=(side == "SELL"))
        top.extend(prices[:REF_TOP])
    return statistics.median(top)


def clean(ads, log, side, label):
    """Фильтр нерыночных объявлений одной стороны (side = BUY или SELL).
    Отсеиваем только СЛИШКОМ ВЫГОДНЫЕ цены: покупка сильно дешевле эталона
    или продажа сильно дороже. Дальние (невыгодные) объявления не мешают."""
    if not ads:
        return []
    ref = reference_price(ads, side)
    drop = {"слишком выгодная цена (выброс)": 0, "низкий % выполненных": 0,
            "нет остатка / лимиты не подходят": 0}
    kept = []
    for a in ads:
        if side == "BUY":
            too_good = a["price"] < ref * (1 - MAX_PRICE_DEVIATION)
        else:
            too_good = a["price"] > ref * (1 + MAX_PRICE_DEVIATION)
        if too_good:
            drop["слишком выгодная цена (выброс)"] += 1
            continue
        if a["rate"] is not None and a["rate"] < MIN_COMPLETION:
            drop["низкий % выполненных"] += 1
            continue
        rng = usable_range(a)
        if rng is None:
            drop["нет остатка / лимиты не подходят"] += 1
            continue
        kept.append({**a, "vmin": rng[0], "vmax": rng[1]})
    log(f"  {label}: всего {len(ads)}, эталон цены {ref:.2f}, осталось {len(kept)}; "
        f"отсеяно: " + ", ".join(f"{k} - {v}" for k, v in drop.items()))
    return kept


def find_pairs(buys, sells):
    """Все связки со спредом >= MIN_SPREAD; лучшая по каждой паре бирж."""
    best, total = {}, 0
    for b in buys:
        for s in sells:
            spread = s["price"] - b["price"]
            if spread < MIN_SPREAD:
                continue
            lo, hi = max(b["vmin"], s["vmin"]), min(b["vmax"], s["vmax"])
            if hi < lo or hi * b["price"] < MIN_DEAL_UAH:
                continue
            total += 1
            key = (b["exchange"], s["exchange"])
            cand = {"buy": b, "sell": s, "spread": spread, "vmin": lo, "vmax": hi}
            cur = best.get(key)
            if cur is None or (spread, hi) > (cur["spread"], cur["vmax"]):
                best[key] = cand
    ranked = sorted(best.values(), key=lambda c: (c["spread"], c["vmax"]), reverse=True)
    return total, ranked


def main():
    lines = []

    def log(t=""):
        print(t)
        lines.append(t)

    raw = {"BUY": [], "SELL": []}
    for name, side, fn in s1.SOURCES:
        try:
            items, _ = fn()
        except Exception as e:  # noqa: BLE001
            log(f"❌ {name} {side}: {type(e).__name__}: {e}")
            continue
        raw[side].extend(a for a in items if a["price"])

    log("ФИЛЬТР НЕРЫНОЧНЫХ ОБЪЯВЛЕНИЙ:")
    buys = clean(raw["BUY"], log, "BUY", "BUY (я покупаю)")
    sells = clean(raw["SELL"], log, "SELL", "SELL (я продаю)")
    log()

    total, ranked = find_pairs(buys, sells)
    log(f"Найдено пригодных связок: {total}; комбинаций бирж: {len(ranked)}")
    log()
    if not ranked:
        log(f"Связок со спредом от {MIN_SPREAD:.2f} грн сейчас нет.")
    for i, c in enumerate(ranked[:TOP_N], 1):
        b, s = c["buy"], c["sell"]
        log(f"{i}. {b['exchange']} → {s['exchange']}: купить {b['price']:.2f}, "
            f"продать {s['price']:.2f}, спред {c['spread']:.2f} грн")
        log(f"   (для проверки) объём {c['vmin']:.0f}-{c['vmax']:.0f} USDT | "
            f"покупка: {b['nick']}, {s1.fmt(b['min'])}-{s1.fmt(b['max'])} грн | "
            f"продажа: {s['nick']}, {s1.fmt(s['min'])}-{s1.fmt(s['max'])} грн")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("```\n" + "\n".join(lines) + "\n```\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())