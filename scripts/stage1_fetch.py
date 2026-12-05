"""
Этап 1: загружаем объявления с Binance, Bybit, OKX и приводим к единому формату.

Ничего не отправляет в Telegram и не ищет связки - только показывает в логе,
что удалось получить. Нужен, чтобы убедиться, что поля (цена, остаток, лимиты,
способы оплаты, статистика продавца) читаются правильно.

Сторона всегда указана с точки зрения ПОЛЬЗОВАТЕЛЯ:
  BUY  = я покупаю USDT за UAH (беру у продавцов, цена растёт вниз по списку)
  SELL = я продаю USDT за UAH  (отдаю покупателям, цена падает вниз по списку)
Соответствие сторон Bybit/OKX выведено из порядка цен (см. HANDOFF.md) и
дополнительно проверяется в конце скрипта.
"""
import os
import sys
import time

import requests

TIMEOUT = 20
PAGES = 3          # сколько страниц по 10 объявлений брать у Binance и Bybit
SHOW_TOP = 5       # сколько объявлений показывать в логе на каждую сторону
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
}


# ---------- вспомогательное ----------

def num(x):
    """Строку/число -> float, иначе None."""
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def first(d, *names):
    """Первое найденное непустое поле из списка возможных названий."""
    for n in names:
        if isinstance(d, dict) and d.get(n) not in (None, ""):
            return d[n]
    return None


def pct(x):
    """Доля выполненных сделок -> проценты (0..100). Если пришло 0..1, умножаем на 100."""
    v = num(x)
    if v is None:
        return None
    return round(v * 100, 1) if v <= 1 else round(v, 1)


def make_ad(exchange, side, price, avail, mn, mx, methods, nick, orders, rate, text=""):
    return {
        "exchange": exchange, "side": side, "price": num(price),
        "avail": num(avail), "min": num(mn), "max": num(mx),
        "methods": [str(m) for m in (methods or [])],
        "nick": nick, "orders": num(orders), "rate": pct(rate),
        "text": str(text or ""),
    }


# ---------- Binance ----------

def fetch_binance(side):
    ads, keys = [], None
    for page in range(1, PAGES + 1):
        r = requests.post(
            "https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/adv/search",
            headers={**HEADERS, "Content-Type": "application/json"},
            json={"fiat": "UAH", "asset": "USDT", "tradeType": side,
                  "page": page, "rows": 10, "payTypes": [], "countries": [],
                  "publisherType": None, "proMerchantAds": False},
            timeout=TIMEOUT)
        r.raise_for_status()
        for item in r.json().get("data") or []:
            adv, usr = item.get("adv") or {}, item.get("advertiser") or {}
            keys = keys or (sorted(adv), sorted(usr))
            methods = [first(m, "tradeMethodName", "identifier", "payType")
                       for m in adv.get("tradeMethods") or []]
            ads.append(make_ad(
                "Binance", side, adv.get("price"), adv.get("surplusAmount"),
                adv.get("minSingleTransAmount"),
                first(adv, "dynamicMaxSingleTransAmount", "maxSingleTransAmount"),
                methods, usr.get("nickName"), usr.get("monthOrderCount"),
                usr.get("monthFinishRate"),
                " ".join(x for x in (adv.get("remarks"), adv.get("autoReplyMsg")) if x)))
        time.sleep(0.5)
    return ads, keys


# ---------- Bybit ----------

def fetch_bybit(side):
    """side у Bybit: '1' = я покупаю, '0' = я продаю (выведено из порядка цен)."""
    ads, keys = [], None
    for page in range(1, PAGES + 1):
        r = requests.post(
            "https://api2.bybit.com/fiat/otc/item/online",
            headers={**HEADERS, "Content-Type": "application/json",
                     "Origin": "https://www.bybit.com",
                     "Referer": "https://www.bybit.com/"},
            json={"userId": "", "tokenId": "USDT", "currencyId": "UAH",
                  "payment": [], "side": side, "size": "10", "page": str(page),
                  "amount": "", "authMaker": False, "canTrade": False},
            timeout=TIMEOUT)
        r.raise_for_status()
        for it in (r.json().get("result") or {}).get("items") or []:
            keys = keys or sorted(it)
            ads.append(make_ad(
                "Bybit", "BUY" if side == "1" else "SELL", it.get("price"),
                first(it, "lastQuantity", "quantity"),
                first(it, "minAmount"), first(it, "maxAmount"),
                it.get("payments"),          # у Bybit тут номера способов оплаты
                first(it, "nickName"),
                first(it, "recentOrderNum", "orderNum"),
                first(it, "recentExecuteRate", "executeRate"),
                it.get("remark")))
        time.sleep(0.5)
    return ads, keys


# ---------- OKX ----------

def fetch_okx(side):
    """side у OKX: 'sell' = я покупаю, 'buy' = я продаю (выведено из порядка цен)."""
    r = requests.get(
        "https://www.okx.com/v3/c2c/tradingOrders/books", headers=HEADERS,
        params={"t": int(time.time() * 1000), "quoteCurrency": "UAH",
                "baseCurrency": "USDT", "side": side, "paymentMethod": "all",
                "userType": "all", "showTrade": "false", "receivingAds": "false",
                "showFollow": "false", "showAlreadyTraded": "false",
                "isAbleFilter": "false"},
        timeout=TIMEOUT)
    r.raise_for_status()
    ads, keys = [], None
    for it in (r.json().get("data") or {}).get(side) or []:
        keys = keys or sorted(it)
        ads.append(make_ad(
            "OKX", "BUY" if side == "sell" else "SELL", it.get("price"),
            first(it, "availableAmount", "availableAmountBase"),
            first(it, "quoteMinAmountPerOrder", "minAmount"),
            first(it, "quoteMaxAmountPerOrder", "maxAmount"),
            it.get("paymentMethods"), first(it, "nickName", "makerName"),
            first(it, "completedOrderQuantity", "tradeCount"),
            first(it, "completedRate", "finishRate")))
    return ads, keys


SOURCES = [
    ("Binance", "BUY", lambda: fetch_binance("BUY")),
    ("Binance", "SELL", lambda: fetch_binance("SELL")),
    ("Bybit", "BUY", lambda: fetch_bybit("1")),
    ("Bybit", "SELL", lambda: fetch_bybit("0")),
    ("OKX", "BUY", lambda: fetch_okx("sell")),
    ("OKX", "SELL", lambda: fetch_okx("buy")),
]


def fmt(v, nd=0):
    return "-" if v is None else f"{v:,.{nd}f}".replace(",", " ")


def main():
    lines = []

    def out(t=""):
        print(t)
        lines.append(t)

    book = {}   # (биржа, сторона) -> список объявлений
    for name, side, fn in SOURCES:
        try:
            ads, keys = fn()
        except Exception as e:  # noqa: BLE001
            out(f"❌ {name} {side}: {type(e).__name__}: {e}")
            continue
        ads = [a for a in ads if a["price"]]
        ads.sort(key=lambda a: a["price"], reverse=(side == "SELL"))
        book[(name, side)] = ads
        out(f"✅ {name} {side}: загружено {len(ads)} объявлений")
        out(f"   поля API: {keys}")
        for a in ads[:SHOW_TOP]:
            out(f"   {a['price']:.2f} грн | остаток {fmt(a['avail'])} USDT | "
                f"лимит {fmt(a['min'])}-{fmt(a['max'])} грн | сделок {fmt(a['orders'])} | "
                f"выполнено {fmt(a['rate'], 1)}% | {a['nick']} | {a['methods'][:3]}")
        out()

    out("ПРОВЕРКА СТОРОН (цена покупки должна быть НИЖЕ цены продажи на одной бирже):")
    for name in ("Binance", "Bybit", "OKX"):
        b, s = book.get((name, "BUY")), book.get((name, "SELL"))
        if b and s:
            bp, sp = b[0]["price"], s[0]["price"]
            mark = "✅" if bp < sp else "⚠️ ПОХОЖЕ, СТОРОНЫ ПЕРЕПУТАНЫ"
            out(f"  {mark} {name}: лучшая покупка {bp:.2f}, лучшая продажа {sp:.2f}, "
                f"сырой спред {sp - bp:.2f} грн")
        else:
            out(f"  ❌ {name}: нет данных по одной из сторон")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("```\n" + "\n".join(lines) + "\n```\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())