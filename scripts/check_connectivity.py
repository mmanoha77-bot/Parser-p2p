"""
Этап 0: проверяем, отвечают ли Binance, Bybit и OKX P2P с серверов GitHub Actions.

Скрипт ничего не ищет и ничего не отправляет. Он только делает по 2 запроса
к каждой бирже (покупка и продажа USDT за UAH) и печатает результат.
Если биржа отдаёт 403/451 или пустоту, значит с GitHub она недоступна.

ВАЖНО: все три адреса неофициальные (их использует сайт самой биржи),
поэтому формат запросов мог измениться. Этот тест как раз это и проверяет.
"""
import json
import os
import sys
import time

import requests

TIMEOUT = 20
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
}


# ---------- запросы к биржам ----------

def binance(trade_type):
    """trade_type: BUY = я покупаю USDT, SELL = я продаю USDT."""
    r = requests.post(
        "https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/adv/search",
        headers={**HEADERS, "Content-Type": "application/json"},
        json={
            "fiat": "UAH", "asset": "USDT", "tradeType": trade_type,
            "page": 1, "rows": 10, "payTypes": [], "countries": [],
            "publisherType": None, "proMerchantAds": False,
        },
        timeout=TIMEOUT,
    )
    prices = []
    if r.ok:
        data = r.json().get("data") or []
        prices = [a["adv"]["price"] for a in data if "adv" in a]
    return r, prices


def bybit(side):
    """side: '1' и '0' - две стороны стакана. Какая из них 'покупка' - выясним на Этапе 1."""
    r = requests.post(
        "https://api2.bybit.com/fiat/otc/item/online",
        headers={**HEADERS, "Content-Type": "application/json",
                 "Origin": "https://www.bybit.com", "Referer": "https://www.bybit.com/"},
        json={
            "userId": "", "tokenId": "USDT", "currencyId": "UAH",
            "payment": [], "side": side, "size": "10", "page": "1",
            "amount": "", "authMaker": False, "canTrade": False,
        },
        timeout=TIMEOUT,
    )
    prices = []
    if r.ok:
        items = (r.json().get("result") or {}).get("items") or []
        prices = [i.get("price") for i in items]
    return r, prices


def okx(side):
    """side: 'sell' и 'buy' - две стороны стакана (какая из них что - выясним на Этапе 1)."""
    r = requests.get(
        "https://www.okx.com/v3/c2c/tradingOrders/books",
        headers=HEADERS,
        params={
            "t": int(time.time() * 1000), "quoteCurrency": "UAH",
            "baseCurrency": "USDT", "side": side, "paymentMethod": "all",
            "userType": "all", "showTrade": "false", "receivingAds": "false",
            "showFollow": "false", "showAlreadyTraded": "false",
            "isAbleFilter": "false",
        },
        timeout=TIMEOUT,
    )
    prices = []
    if r.ok:
        data = r.json().get("data") or {}
        items = data.get(side) or []
        prices = [i.get("price") for i in items]
    return r, prices


CHECKS = [
    ("Binance", "tradeType=BUY", lambda: binance("BUY")),
    ("Binance", "tradeType=SELL", lambda: binance("SELL")),
    ("Bybit", "side=1", lambda: bybit("1")),
    ("Bybit", "side=0", lambda: bybit("0")),
    ("OKX", "side=sell", lambda: okx("sell")),
    ("OKX", "side=buy", lambda: okx("buy")),
]


def main():
    lines = []

    def out(text=""):
        print(text)
        lines.append(text)

    # Где вообще находится сервер GitHub (для диагностики блокировок)
    try:
        info = requests.get("https://ipinfo.io/json", timeout=10).json()
        out(f"Сервер GitHub: {info.get('ip')} / страна: {info.get('country')} / {info.get('org')}")
    except Exception as e:  # noqa: BLE001
        out(f"Не удалось определить IP сервера: {e}")
    out()

    results = {}
    for name, label, fn in CHECKS:
        try:
            r, prices = fn()
            ok = r.ok and len(prices) > 0
            if ok:
                out(f"✅ {name} [{label}]: HTTP {r.status_code}, объявлений: {len(prices)}, "
                    f"первые цены: {prices[:3]}")
            else:
                body = r.text[:200].replace("\n", " ")
                out(f"❌ {name} [{label}]: HTTP {r.status_code}, объявлений: {len(prices)}, "
                    f"ответ: {body}")
        except Exception as e:  # noqa: BLE001
            ok = False
            out(f"❌ {name} [{label}]: ошибка запроса: {type(e).__name__}: {e}")
        results.setdefault(name, []).append(ok)
        time.sleep(1)  # небольшая пауза, чтобы не долбить биржи

    out()
    out("ИТОГ:")
    all_ok = True
    for name, oks in results.items():
        good = all(oks)
        all_ok = all_ok and good
        out(f"  {'✅' if good else '❌'} {name}: {sum(oks)} из {len(oks)} запросов успешны")
    out()
    out("Все три биржи доступны, можно переходить к Этапу 1." if all_ok else
        "Есть проблемы, пришлите этот текст, решим, что делать.")

    # Красивая сводка на странице запуска в GitHub
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("```\n" + "\n".join(lines) + "\n```\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
