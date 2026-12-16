#!/usr/bin/env python3
"""Panic Watch — частый дешёвый опрос надёжности протоколов БР без модели.

Только стандартная библиотека Python. Один запуск = один круг проверок (~10 HTTP-запросов).
Запуск:  python3 -I panic_watch.py --config watch_config.json --state watch_state.json [--dry-run] [--report]
Код выхода: 0 норма, 1 предупреждение, 2 тревога.

Каналы (переменные окружения, все необязательные):
  ALERT_TO                                     — адрес для срочного письма; письмо шлёт ntfy.sh (тема = заголовок с сиренами)
  GMAIL_USER, GMAIL_APP_PASSWORD               — необязательно, только если нужно письмо именно с ящика Gmail
  NTFY_TOPIC                                   — push на телефон через ntfy.sh (бесплатно), кнопка «Принял»
  PUSHOVER_TOKEN, PUSHOVER_USER                — push Pushover; при тревоге emergency (звенит до подтверждения)
  CALLMEBOT_TG_USER                            — звонок в Telegram через CallMeBot (бесплатно) при эскалации
  X_BEARER_TOKEN                               — X API pay-per-use, счётчик постов (Counts: Recent)
  WATCH_CONFIG_JSON                            — конфиг целиком (для GitHub Secrets), вместо файла
"""
import argparse, datetime as dt, email.mime.text, json, os, smtplib, statistics, sys, time, urllib.parse, urllib.request
import urllib.error
import xml.etree.ElementTree as ET

UA = {"User-Agent": "panic-watch/1.0"}
NOW = dt.datetime.now(dt.timezone.utc)
SIREN = "🚨🚨🚨🚨🚨"


def get(url, headers=None, timeout=25):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def getj(url, headers=None):
    return json.loads(get(url, headers))


def fnum(x, k=2):
    return f"{x:,.{k}f}".replace(",", " ").replace(".", ",")


class Sig:
    def __init__(self, level, key, text, codes):
        self.level, self.key, self.text, self.codes = level, key, text, codes

    def __repr__(self):
        return f"[{self.level}] {self.text} ({', '.join(self.codes)})"


def due(state, name, minutes):
    last = state.get("lastRun", {}).get(name)
    if last and (NOW - dt.datetime.fromisoformat(last)).total_seconds() < minutes * 60 - 30:
        return False
    state.setdefault("lastRun", {})[name] = NOW.isoformat()
    return True


# ---------- проверки ----------

def check_tvl(cfg, state, out):
    c = cfg["tvl"]
    data = {p["slug"]: p for p in getj("https://api.llama.fi/protocols")}
    for name, slug in c["slugs"].items():
        p = data.get(slug)
        if not p:
            continue
        h, d = p.get("change_1h"), p.get("change_1d")
        tvl = p.get("tvl") or 0
        state.setdefault("tvl", {})[name] = {"tvl": tvl, "1h": h, "1d": d}
        if tvl < 1e6:
            continue
        if h is not None and h <= c["alarm1hPct"]:
            out.append(Sig("alarm", f"tvl1h:{name}", f"{name}: отток TVL {fnum(h,1)}% за час", ["G1", "G3", "J2"]))
        elif d is not None and d <= c["alarm1dPct"]:
            out.append(Sig("alarm", f"tvl1d:{name}", f"{name}: отток TVL {fnum(d,1)}% за сутки", ["G1", "G3", "J2"]))
        elif d is not None and d <= c["warn1dPct"]:
            out.append(Sig("warn", f"tvl1d:{name}", f"{name}: отток TVL {fnum(d,1)}% за сутки", ["G3"]))


def prices(ids):
    url = "https://coins.llama.fi/prices/current/" + ",".join(ids) + "?searchWidth=4h"
    return {k: v["price"] for k, v in getj(url)["coins"].items()}


def check_pegs(cfg, state, out, px):
    hist = state.setdefault("pegHist", {})
    for cid, c in cfg["pegs"].items():
        p = px.get(cid)
        if p is None:
            continue
        h = hist.setdefault(cid, [])
        h.append([NOW.isoformat(), p])
        h[:] = [x for x in h if (NOW - dt.datetime.fromisoformat(x[0])).total_seconds() < 26 * 3600]
        day_max = max(x[1] for x in h)
        drop = (p / day_max - 1) * 100
        if p < c["alarmBelow"] or ("dropAlarmPct" in c and drop <= -c["dropAlarmPct"]):
            out.append(Sig("alarm", f"peg:{c['name']}", f"{c['name']}: цена {fnum(p,4)}, за сутки {fnum(drop,1)}%", c["codes"]))
        elif p < c["warnBelow"]:
            out.append(Sig("warn", f"peg:{c['name']}", f"{c['name']}: цена {fnum(p,4)}", c["codes"]))


def check_loans(cfg, state, out, px):
    L = cfg["loans"]
    res = state.setdefault("buffers", {})
    for name, l in L.items():
        if not isinstance(l, dict):
            continue
        debt = l["debt"]
        if l.get("debtGrowthApyPct"):
            yrs = (NOW - dt.datetime.fromisoformat(l["debtAsOf"].replace("Z", "+00:00"))).total_seconds() / 31557600
            debt *= (1 + l["debtGrowthApyPct"] / 100) ** yrs
        lim = 0
        for cid, q, thr in l["collateral"]:
            if cid not in px:
                lim = None
                break
            lim += q * px[cid] * thr
        if not lim:
            continue
        buf = (1 - debt / lim) * 100
        res[name] = round(buf, 2)
        if buf < L["alarmBufferPct"]:
            out.append(Sig("alarm", f"buf:{name}", f"{name}: запас до ликвидации ≈{fnum(buf)}%", ["F1", "F2"]))
        elif buf < L["warnBufferPct"]:
            out.append(Sig("warn", f"buf:{name}", f"{name}: запас до ликвидации ≈{fnum(buf)}%", ["F1"]))


def check_price_shock(cfg, state, out, px):
    c = cfg["priceShock"]
    hist = state.setdefault("pxHist", {})
    for cid in c["coins"]:
        p = px.get(cid)
        if p is None:
            continue
        h = hist.setdefault(cid, [])
        h.append([NOW.isoformat(), p])
        h[:] = [x for x in h if (NOW - dt.datetime.fromisoformat(x[0])).total_seconds() < 3900]
        mx = max(x[1] for x in h)
        ch = (p / mx - 1) * 100
        nm = cid.split(":")[1]
        if ch <= c["alarm1hPct"]:
            out.append(Sig("alarm", f"shock:{nm}", f"{nm}: обвал {fnum(ch,1)}% за час", ["E1", "F1"]))
        elif ch <= c["warn1hPct"]:
            out.append(Sig("warn", f"shock:{nm}", f"{nm}: падение {fnum(ch,1)}% за час", ["E1"]))


def check_jupiter(cfg, state, out):
    c = cfg["jupiterVault"]
    d = getj("https://api.jup.ag/lend/v1/borrow/vaults")
    d = d if isinstance(d, list) else d.get("data", d)
    v = next(x for x in d if str(x.get("id")) == str(c["id"]))
    pair = f"{v['supplyToken']['symbol']}/{v['borrowToken']['symbol']}"
    if pair != "JLP/USDGO":
        out.append(Sig("alarm", "jup:pair", f"Jupiter Lend ваулт {c['id']}: пара сменилась на {pair}", ["C1"]))
        return
    for k, exp in c["expect"].items():
        if str(v.get(k)) != exp:
            out.append(Sig("alarm", f"jup:{k}", f"Jupiter Lend: параметр {k} изменён {exp}→{v.get(k)}", ["C1", "F5"]))
    bw = c.get("borrowWish")
    if bw:
        avail = int(v["borrowable"]) / 10 ** int(v["borrowToken"].get("decimals", 6))
        state["usdgoBorrowable"] = {"amount": round(avail, 2), "at": NOW.isoformat()}
        if avail >= bw["amount"] * bw["notifyAtPct"] / 100:
            out.append(Sig("info", "jup:borrowable", f"Jupiter Lend 106: доступно к займу {fnum(avail,0)} USDGO, это {fnum(avail*100/bw['amount'],0)}% желаемой суммы {fnum(bw['amount'],0)}", ["F5"]))
    br = int(v["borrowRate"])
    apy = 100 * ((1 + br / 10000 / 365) ** 365 - 1)
    state["usdgoApy"] = {"apy": round(apy, 2), "at": NOW.isoformat()}
    if br >= c["borrowRateAlarmBp"]:
        out.append(Sig("alarm", "jup:rate", f"USDGO: ставка займа ≈{fnum(apy)}%", ["F6"]))
    age = NOW.timestamp() - int(v["oracleTimestamp"]) / 1000
    if age > 3600:
        out.append(Sig("warn", "jup:oracle", f"Jupiter Lend: оракул JLP не обновлялся {int(age/60)} мин", ["D2"]))


def check_hacks(cfg, state, out):
    seen = set(state.get("hacksSeen", []))
    rows = getj("https://api.llama.fi/hacks")
    first = not seen
    for r in rows:
        key = f"{r.get('name')}|{r.get('date')}"
        if key in seen:
            continue
        seen.add(key)
        nm = (r.get("name") or "").lower()
        if not first and any(w in nm for w in cfg["hacks"]["names"]):
            out.append(Sig("alarm", f"hack:{key}", f"DefiLlama Hacks: новый инцидент «{r.get('name')}»", ["J2", "F3", "C7"]))
    state["hacksSeen"] = sorted(seen)[-3000:]


def check_pendle_apy(cfg, state, out):
    """Сигнал о выгодной продаже PT: implied APY ниже порога — обычное уведомление (не тревога)."""
    for m in cfg.get("pendleApy", []):
        d = getj(f"https://api-v2.pendle.finance/core/v2/{m['chainId']}/markets/{m['market']}/data")
        apy = float(d["impliedApy"]) * 100
        state.setdefault("pendleApy", {})[m["name"]] = {"apy": round(apy, 2), "at": d.get("timestamp")}
        if apy < m["notifyBelowPct"]:
            out.append(Sig("info", f"pendle:{m['market']}", f"{m['name']}: implied APY {fnum(apy)}% ниже {fnum(m['notifyBelowPct'],1)}% — можно рассмотреть продажу PT", ["I4"]))


def check_x(cfg, state, out):
    tok = os.environ.get("X_BEARER_TOKEN")
    c = cfg["x"]
    if not tok or not due(state, "x", c["minIntervalMin"]):
        return
    q = urllib.parse.urlencode({"query": c["query"], "granularity": "hour"})
    d = getj("https://api.x.com/2/tweets/counts/recent?" + q, {"Authorization": f"Bearer {tok}"})
    counts = [b["tweet_count"] for b in d.get("data", [])]
    if len(counts) < 6:
        return
    last, base = counts[-1], statistics.median(counts[-25:-1])
    state["xCounts"] = {"lastHour": last, "median24h": base, "at": NOW.isoformat()}
    if last >= c["minPostsPerHour"] and last >= c["spikeFactor"] * max(base, 1):
        sample = ""
        try:
            s = getj("https://api.x.com/2/tweets/search/recent?" + urllib.parse.urlencode({"query": c["query"], "max_results": 10, "sort_order": "relevancy"}),
                     {"Authorization": f"Bearer {tok}"})
            sample = " | ".join(t["text"].replace("\n", " ")[:120] for t in s.get("data", [])[:3])
        except Exception as e:  # noqa
            sample = f"(образцы не получены: {e})"
        out.append(Sig("alarm", "x:spike", f"X: всплеск тревожных постов {last}/час при медиане {base:g}. {sample}", ["J1", "J2"]))


def check_news(cfg, state, out):
    c = cfg["news"]
    if not due(state, "news", c["minIntervalMin"]):
        return
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": c["query"] + " when:1d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
    root = ET.fromstring(get(url))
    seen = set(state.get("newsSeen", []))
    first = not seen
    fresh = []
    for it in root.iter("item"):
        link = it.findtext("link") or ""
        if link in seen:
            continue
        seen.add(link)
        title = it.findtext("title") or ""
        if any(w in title.lower() for w in (c.get("names") or cfg.get("hacks", {}).get("names", []))):
            fresh.append(title)
    state["newsSeen"] = sorted(seen)[-2000:]
    if fresh and not first:
        out.append(Sig("warn", "news:" + fresh[0][:40], "Новости: " + " | ".join(fresh[:3]), ["J1"]))


# ---------- уведомления ----------

def send_mail(subject, body):
    u, pw, to = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD"), os.environ.get("ALERT_TO") or os.environ.get("GMAIL_USER")
    if not (u and pw):
        return False
    m = email.mime.text.MIMEText(body, "plain", "utf-8")
    m["Subject"], m["From"], m["To"] = subject, u, to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(u, pw)
        s.sendmail(u, [to], m.as_string())
    return True


def send_ntfy(title, body, urgent, alarm_id, email_to=None):
    """Push через ntfy.sh (JSON, UTF-8). email_to — ntfy пересылает то же уведомление письмом (без паролей Google)."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return False
    msg = {"topic": topic, "title": title, "message": body, "priority": 5 if urgent else 3,
           "tags": ["rotating_light"] if urgent else ["warning"]}
    if urgent:
        msg["actions"] = [{"action": "http", "label": "Принял", "url": f"https://ntfy.sh/{topic}-ack", "method": "POST", "body": f"ack {alarm_id}", "clear": True}]
    if email_to:
        msg["email"] = email_to
    hdr = {**UA, "Content-Type": "application/json"}
    if os.environ.get("NTFY_TOKEN"):  # с токеном аккаунта ntfy.sh пересылает и письмо
        hdr["Authorization"] = "Bearer " + os.environ["NTFY_TOKEN"]

    def post(m):
        urllib.request.urlopen(urllib.request.Request("https://ntfy.sh/", data=json.dumps(m, ensure_ascii=False).encode("utf-8"), headers=hdr, method="POST"), timeout=20).read()
    try:
        post(msg)
    except urllib.error.HTTPError as e:
        # ntfy.sh запрещает анонимную отправку писем (код 40053): отправить хотя бы push
        if "email" not in msg or e.code != 400:
            raise
        msg.pop("email")
        post(msg)
    return True


def send_pushover(title, body, urgent):
    t, u = os.environ.get("PUSHOVER_TOKEN"), os.environ.get("PUSHOVER_USER")
    if not (t and u):
        return None
    f = {"token": t, "user": u, "title": title, "message": body[:1000], "priority": 2 if urgent else 0}
    if urgent:
        f.update(retry=60, expire=3600)
    r = json.loads(urllib.request.urlopen(urllib.request.Request("https://api.pushover.net/1/messages.json", data=urllib.parse.urlencode(f).encode(), headers=UA), timeout=20).read())
    return r.get("receipt")


def acked(state):
    a = state.get("activeAlarm")
    if not a:
        return True
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        try:
            raw = get(f"https://ntfy.sh/{topic}-ack/json?poll=1&since={int(dt.datetime.fromisoformat(a['at']).timestamp())}").decode()
            if any(a["id"] in json.loads(l).get("message", "") for l in raw.splitlines() if l.strip()):
                return True
        except Exception:
            pass
    rc, t = a.get("pushoverReceipt"), os.environ.get("PUSHOVER_TOKEN")
    if rc and t:
        try:
            if getj(f"https://api.pushover.net/1/receipts/{rc}.json?token={t}").get("acknowledged") == 1:
                return True
        except Exception:
            pass
    return False


def call(text):
    u = os.environ.get("CALLMEBOT_TG_USER")
    if not u:
        return False
    q = urllib.parse.urlencode({"user": u, "text": text[:250], "lang": "ru-RU-Standard-A", "rpt": 2})
    get("https://api.callmebot.com/start.php?" + q, timeout=60)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(os.path.dirname(__file__), "watch_config.json"))
    ap.add_argument("--state", default=os.path.join(os.path.dirname(__file__), "watch_state.json"))
    ap.add_argument("--dry-run", action="store_true", help="не слать уведомления")
    ap.add_argument("--report", action="store_true", help="сводка для выпуска 01:00/13:00, без уведомлений")
    a = ap.parse_args()
    cfg = json.loads(os.environ["WATCH_CONFIG_JSON"]) if os.environ.get("WATCH_CONFIG_JSON") else json.load(open(a.config))
    try:
        state = json.load(open(a.state))
    except Exception:
        state = {}
    out, errors = [], []
    ids = set(cfg.get("pegs", {})) | set(cfg.get("priceShock", {}).get("coins", [])) | {c[0] for l in cfg.get("loans", {}).values() if isinstance(l, dict) for c in l["collateral"]}
    px = {}
    try:
        px = prices(sorted(ids))
    except Exception as e:
        errors.append(f"цены: {e}")
    steps = [("tvl", lambda: check_tvl(cfg, state, out)), ("pegs", lambda: check_pegs(cfg, state, out, px)),
             ("loans", lambda: check_loans(cfg, state, out, px)), ("shock", lambda: check_price_shock(cfg, state, out, px)),
             ("jupiter", lambda: check_jupiter(cfg, state, out)), ("hacks", lambda: check_hacks(cfg, state, out)),
             ("pendle", lambda: check_pendle_apy(cfg, state, out)), ("x", lambda: check_x(cfg, state, out)), ("news", lambda: check_news(cfg, state, out))]
    need = {"tvl": "tvl", "pegs": "pegs", "loans": "loans", "shock": "priceShock", "jupiter": "jupiterVault", "hacks": "hacks", "pendle": "pendleApy", "x": "x", "news": "news"}
    steps = [(nm, fn) for nm, fn in steps if need.get(nm, nm) in cfg]  # разделы конфига, которых нет, не проверяются
    for nm, fn in steps:
        try:
            fn()
        except Exception as e:
            errors.append(f"{nm}: {type(e).__name__} {e}"[:200])
    # сбой источника три круга подряд — предупреждение (G5/J3), иначе тихо
    fails = state.setdefault("failStreak", {})
    for nm, _ in steps:
        bad = any(x.startswith(nm + ":") for x in errors)
        fails[nm] = fails.get(nm, 0) + 1 if bad else 0
        if fails[nm] == 3:
            out.append(Sig("warn", f"src:{nm}", f"Источник «{nm}» не отвечает 3 круга подряд", ["—"]))

    alarms = [s for s in out if s.level == "alarm"]
    warns = [s for s in out if s.level == "warn"]
    state["last"] = {"at": NOW.isoformat(), "alarms": [repr(s) for s in alarms], "warns": [repr(s) for s in warns], "errors": errors, "usdgoBorrowable": state.get("usdgoBorrowable"), "pendleApy": state.get("pendleApy"), "infos": [repr(s) for s in out if s.level == "info"],
                     "buffers": state.get("buffers"), "usdgoApy": state.get("usdgoApy"), "xCounts": state.get("xCounts")}
    log = state.setdefault("log", [])

    if a.report:
        print(json.dumps(state["last"], ensure_ascii=False, indent=1))
    else:
        sent = state.setdefault("sent", {})
        new = [s for s in alarms if s.key not in sent or (NOW - dt.datetime.fromisoformat(sent[s.key])).total_seconds() > 6 * 3600]
        if new and not a.dry_run:
            action = new[0].text
            subj = f"{SIREN} Panic Watch · СРОЧНО: {action}"[:180]
            body = f"{SIREN} {action}\n" + "\n".join(f"• {s.text} · коды {', '.join(s.codes)}" for s in alarms) + \
                   f"\nЗамер {NOW:%d.%m %H:%M} UTC. Решение — в отчёте после проверки."
            aid = NOW.strftime("%Y%m%d%H%M")
            mailed = False
            try:
                mailed = send_mail(subj, body)
            except Exception as e:
                errors.append(f"mail: {e}")
            try:
                send_ntfy(subj, body, True, aid, None if mailed else os.environ.get("ALERT_TO"))
            except Exception as e:
                errors.append(f"ntfy: {e}")
            rc = None
            try:
                rc = send_pushover(f"СРОЧНО: {action}"[:240], body, True)
            except Exception as e:
                errors.append(f"pushover: {e}")
            state["activeAlarm"] = {"id": aid, "at": NOW.isoformat(), "text": action, "pushoverReceipt": rc, "calls": 0}
            for s in new:
                sent[s.key] = NOW.isoformat()
            log.append({"at": NOW.isoformat(), "alarm": [s.text for s in new]})
        infos = [s for s in out if s.level == "info"]
        reps = {f"pendle:{m['market']}": m.get("repeatHours", 12) for m in cfg.get("pendleApy", [])}
        reps["jup:borrowable"] = cfg.get("jupiterVault", {}).get("borrowWish", {}).get("repeatHours", 1)
        isent = state.setdefault("infoSent", {})
        new_i = [s for s in infos if s.key not in isent or (NOW - dt.datetime.fromisoformat(isent[s.key])).total_seconds() > reps.get(s.key, 12) * 3600]
        if new_i and not a.dry_run:
            try:
                send_ntfy("Panic Watch: сигнал",  "\n".join(s.text for s in new_i), False, "", os.environ.get("ALERT_TO"))
                for s in new_i:
                    isent[s.key] = NOW.isoformat()
                log.append({"at": NOW.isoformat(), "info": [s.text for s in new_i]})
            except Exception as e:
                errors.append(f"ntfy: {e}")
        new_w = [s for s in warns if s.key not in sent]
        if new_w and not a.dry_run:
            try:
                send_ntfy("Panic Watch: предупреждение", "\n".join(s.text for s in new_w), False, "")
            except Exception as e:
                errors.append(f"ntfy: {e}")
            for s in new_w:
                sent[s.key] = NOW.isoformat()
            log.append({"at": NOW.isoformat(), "warn": [s.text for s in new_w]})
        # эскалация звонком
        aa = state.get("activeAlarm")
        if aa and not a.dry_run:
            if acked(state):
                log.append({"at": NOW.isoformat(), "ack": aa["id"]})
                state["activeAlarm"] = None
            else:
                age = (NOW - dt.datetime.fromisoformat(aa["at"])).total_seconds() / 60
                esc = cfg.get("escalation", {"callAfterMin": 15, "repeatCallMin": 30})
                due_call = esc["callAfterMin"] + aa["calls"] * esc["repeatCallMin"]
                if age >= due_call and aa["calls"] < 4:
                    try:
                        if call(f"Срочно. Panic Watch. {aa['text']}. Проверьте почту."):
                            aa["calls"] += 1
                    except Exception as e:
                        errors.append(f"call: {e}")
        # снять тревогу, если сигналов больше нет 24 ч
        sent_clean = {k: v for k, v in sent.items() if (NOW - dt.datetime.fromisoformat(v)).total_seconds() < 86400}
        state["sent"] = sent_clean
        state["log"] = log[-500:]
        print(f"{NOW:%Y-%m-%d %H:%M} UTC · тревог {len(alarms)} · предупреждений {len(warns)} · ошибок {len(errors)}")
        for s in alarms + warns:
            print(" ", s)
        for e in errors:
            print("  ошибка", e)
    json.dump(state, open(a.state, "w"), ensure_ascii=False, indent=1)
    sys.exit(2 if alarms else 1 if warns else 0)


if __name__ == "__main__":
    main()
