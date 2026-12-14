#!/usr/bin/env python3
"""Проверка доступного займа в ваулте Jupiter Lend №106 (JLP/USDGO).
Без личных данных: тема ntfy и адрес почты — только в секретах GitHub (NTFY_TOPIC, ALERT_TO).
Уведомление (без сирен), когда доступно к займу >= MIN_BORROWABLE; повтор не чаще раза в REPEAT_MIN минут."""
import datetime as dt, json, os, urllib.request

MIN = float(os.environ.get("MIN_BORROWABLE") or 2165)
REPEAT = int(os.environ.get("REPEAT_MIN") or 60)
STATE = "state.json"
now = dt.datetime.now(dt.timezone.utc)

d = json.loads(urllib.request.urlopen(urllib.request.Request("https://api.jup.ag/lend/v1/borrow/vaults", headers={"User-Agent": "vault-watch/1.0"}), timeout=25).read())
d = d if isinstance(d, list) else d.get("data", d)
v = next(x for x in d if str(x.get("id")) == "106")
pair = f"{v['supplyToken']['symbol']}/{v['borrowToken']['symbol']}"
avail = int(v["borrowable"]) / 10 ** int(v["borrowToken"].get("decimals", 6))
print(f"{now:%Y-%m-%d %H:%M} UTC · {pair} · доступно {avail:,.0f}")
try:
    st = json.load(open(STATE))
except Exception:
    st = {}
last = st.get("lastSent")
due = not last or (now - dt.datetime.fromisoformat(last)).total_seconds() >= REPEAT * 60 - 30
topic = os.environ.get("NTFY_TOPIC")
if pair == "JLP/USDGO" and avail >= MIN and due and topic:
    msg = {"topic": topic, "title": "Jupiter Lend 106: займ USDGO доступен",
           "message": f"Доступно к займу {avail:,.0f} USDGO (порог {MIN:,.0f}). Замер {now:%d.%m %H:%M} UTC.".replace(",", " "),
           "priority": 4, "tags": ["moneybag"]}
    if os.environ.get("ALERT_TO"):
        msg["email"] = os.environ["ALERT_TO"]
    urllib.request.urlopen(urllib.request.Request("https://ntfy.sh/", data=json.dumps(msg, ensure_ascii=False).encode(), headers={"Content-Type": "application/json"}), timeout=20).read()
    st["lastSent"] = now.isoformat()
    print("уведомление отправлено")
json.dump(st, open(STATE, "w"))
