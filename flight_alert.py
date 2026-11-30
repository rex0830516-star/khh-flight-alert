#!/usr/bin/env python3
"""
直航來回機票監控
- 出發機場、目的地機場、去程星期幾、回程星期幾、價格門檻、監控截止日
  全部由 config.json 設定（可在 GitHub Pages 網頁的「設定」分頁修改）
- 直航（去回皆 0 轉機），來回總價 < 門檻 → Telegram 通知

兩種資料來源（可分開排程）：
  python flight_alert.py              → Travelpayouts（Aviasales 快取，快、免費）
  python flight_alert.py --google     → Google Flights 主動查詢（即時，需 pip install fast-flights）
兩者共用 sent.json（通知紀錄）與 docs/results.json（網頁資料），結果會合併。
"""
import datetime as dt
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request

# ---------- 設定：config.json 優先，其次環境變數，最後預設值 ----------
TP_TOKEN = os.environ.get("TP_TOKEN", "")
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")

CONFIG_FILE = os.environ.get("CONFIG_FILE", "config.json")


def _load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


CFG = _load_config()


def cfg(key, env, default):
    v = CFG.get(key)
    if v not in (None, "", []):
        return v
    return os.environ.get(env, default)


DEFAULT_DESTS = "NRT,HND,KIX,FUK,OKA,NGO,KMJ,CTS,ICN,PUS,TAE,PVG,XMN,SZX,CAN,HGH,NKG"
ORIGIN = str(cfg("origin", "ORIGIN", "KHH")).upper()
PRICE_LIMIT = int(cfg("price_limit", "PRICE_LIMIT", "7500"))
END_DATE = dt.date.fromisoformat(str(cfg("end_date", "END_DATE", "2027-12-31")))
DEP_WD = int(cfg("depart_weekday", "DEPART_WEEKDAY", "4"))   # 0=週一 … 4=週五 … 6=週日
RET_WD = int(cfg("return_weekday", "RETURN_WEEKDAY", "6"))
_dests = cfg("destinations", "GF_DESTINATIONS", DEFAULT_DESTS)
SELECTED = [x.strip().upper() for x in (_dests if isinstance(_dests, list) else str(_dests).split(","))
            if x.strip()]
SELECTED_SET = set(SELECTED)
DESTINATIONS = SELECTED      # Travelpayouts：逐一查詢這些目的地（另加一次不指定目的地的全面查詢）
GF_DESTINATIONS = SELECTED   # Google Flights：每個目的地 × 每趟日期 = 1 次查詢

CURRENCY = "twd"
DRY_RUN = os.environ.get("DRY_RUN") == "1"
STATE_FILE = os.environ.get("STATE_FILE", "sent.json")
RESULTS_FILE = os.environ.get("RESULTS_FILE", "docs/results.json")
WD_NAMES = "一二三四五六日"

GF_TIME_BUDGET_MIN = int(os.environ.get("GF_TIME_BUDGET_MIN", "150"))

API = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
AIRPORTS_URL = "https://api.travelpayouts.com/data/en/airports.json"
CITIES_URL = "https://api.travelpayouts.com/data/en/cities.json"
FX_URL = "https://open.er-api.com/v6/latest/TWD"

FALLBACK_COUNTRY = {
    **{c: "JP" for c in "TYO NRT HND OSA KIX ITM UKB FUK OKA NGO SPK CTS KMJ KOJ SDJ HIJ TAK OKJ KMQ FSZ IBR".split()},
    **{c: "KR" for c in "SEL ICN GMP PUS TAE CJU".split()},
    **{c: "CN" for c in ("SHA PVG XMN CAN SZX HGH NKG FOC CTU TFU CKG PEK PKX BJS TSN WUH CSX KMG "
                         "XIY TAO NGB WNZ CGO HFE SYX HAK").split()},
    **{c: "TH" for c in "BKK DMK CNX HKT USM KBV UTP CEI".split()},
}

TW = dt.timezone(dt.timedelta(hours=8))


# ---------- 共用工具 ----------
def http_get_json(url, params=None, headers=None, retries=3):
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
    last = None
    for i in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise last


def load_country_map():
    m = dict(FALLBACK_COUNTRY)
    for url in (CITIES_URL, AIRPORTS_URL):
        try:
            for row in http_get_json(url):
                if row.get("code") and row.get("country_code"):
                    m[row["code"]] = row["country_code"]
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 無法下載 {url}: {e}", file=sys.stderr)
    return m


def weekends(start, end):
    """回傳 [(去程日, 回程日)]：去程是設定的星期幾、回程是之後第一個設定的星期幾（同一天則隔週）。"""
    gap = (RET_WD - DEP_WD) % 7 or 7
    d = start + dt.timedelta(days=(DEP_WD - start.weekday()) % 7)
    out = []
    while d <= end:
        out.append((d, d + dt.timedelta(days=gap)))
        d += dt.timedelta(days=7)
    return out


def month_pairs(wkends):
    return sorted({(f.strftime("%Y-%m"), s.strftime("%Y-%m")) for f, s in wkends})


def dest_of(t):
    return t.get("destination_airport") or t["destination"]


def matches(t, weekend_set, country_map):
    try:
        dep = dt.date.fromisoformat(t["departure_at"][:10])
        ret = dt.date.fromisoformat(t["return_at"][:10])
    except (KeyError, TypeError, ValueError):
        return False
    if (dep, ret) not in weekend_set:
        return False
    if t.get("transfers", 0) != 0 or t.get("return_transfers", 0) != 0:
        return False
    if float(t.get("price", 1e12)) >= PRICE_LIMIT:
        return False
    if t.get("origin_airport") and t["origin_airport"] != ORIGIN:
        return False
    return dest_of(t) in SELECTED_SET


def key_of(t):
    # 同一目的地＋同一週末只保留最便宜的一筆（不論哪個來源、哪家航空）
    return f'{ORIGIN}>{dest_of(t)}|{t["departure_at"][:10]}|{t["return_at"][:10]}'


def link_of(t):
    if t.get("url"):
        return t["url"]
    if t.get("link"):
        return "https://www.aviasales.com" + t["link"]
    return "https://www.aviasales.com"


def fmt(t):
    dep, ret = t["departure_at"], t["return_at"]
    src = "Google Flights" if t.get("source") == "google" else "Aviasales"
    dw = WD_NAMES[dt.date.fromisoformat(dep[:10]).weekday()]
    rw = WD_NAMES[dt.date.fromisoformat(ret[:10]).weekday()]
    return (
        f"✈️ {ORIGIN} ⇄ {dest_of(t)}  <b>{int(float(t['price'])):,} TWD</b>\n"
        f"去 {dep[:10]}({dw}) {dep[11:16]}  {t.get('airline','')}{t.get('flight_number','')}\n"
        f"回 {ret[:10]}({rw}) {ret[11:16]}\n"
        f"來源：{src}\n"
        f'<a href="{link_of(t)}">查看 / 訂票</a>'
    )


def send_telegram(text):
    if DRY_RUN or not TG_BOT_TOKEN:
        print("---- [通知預覽] ----\n" + text)
        return
    data = urllib.parse.urlencode({
        "chat_id": TG_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30).read()


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state, today):
    state = {k: v for k, v in state.items() if k.split("|")[1] >= today.isoformat()}
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)


def write_results(best, country_map, weekend_count, source, today):
    """更新網頁資料：只替換本來源的結果，保留另一個來源的結果。"""
    try:
        with open(RESULTS_FILE, encoding="utf-8") as f:
            old = json.load(f).get("results", [])
    except (FileNotFoundError, json.JSONDecodeError):
        old = []
    keep = [r for r in old
            if r.get("source", "aviasales") != source
            and r.get("origin", "KHH") == ORIGIN
            and r["dest"] in SELECTED_SET
            and r["dep"][:10] >= today.isoformat()
            and dt.date.fromisoformat(r["dep"][:10]).weekday() == DEP_WD
            and r["price"] < PRICE_LIMIT]

    rows = []
    for t in best.values():
        d = dest_of(t)
        rows.append({
            "origin": ORIGIN,
            "dest": d,
            "country": country_map.get(d) or country_map.get(t.get("destination"), ""),
            "price": int(float(t["price"])),
            "dep": t["departure_at"][:16].replace("T", " "),
            "ret": t["return_at"][:16].replace("T", " "),
            "airline": t.get("airline", ""),
            "flight": f'{t.get("airline","")}{t.get("flight_number","")}',
            "link": link_of(t),
            "source": source,
        })

    # 合併：同目的地同週末只留最便宜
    merged = {}
    for r in keep + rows:
        k = f'{r.get("origin", ORIGIN)}>{r["dest"]}|{r["dep"][:10]}'
        if k not in merged or r["price"] < merged[k]["price"]:
            merged[k] = r
    out = {
        "updated": dt.datetime.now(TW).strftime("%Y-%m-%d %H:%M"),
        "limit": PRICE_LIMIT,
        "currency": "TWD",
        "weekends": weekend_count,
        "config": {
            "origin": ORIGIN, "destinations": SELECTED, "depart_weekday": DEP_WD,
            "return_weekday": RET_WD, "price_limit": PRICE_LIMIT, "end_date": END_DATE.isoformat(),
        },
        "results": sorted(merged.values(), key=lambda r: r["price"]),
    }
    os.makedirs(os.path.dirname(RESULTS_FILE) or ".", exist_ok=True)
    with open(RESULTS_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)


# ---------- 來源 1：Travelpayouts（Aviasales 快取） ----------
def tp_fetch(dep_month, ret_month, destination=None):
    params = {
        "origin": ORIGIN, "departure_at": dep_month, "return_at": ret_month,
        "one_way": "false", "direct": "true", "currency": CURRENCY,
        "sorting": "price", "limit": 1000, "page": 1, "token": TP_TOKEN,
    }
    if destination:
        params["destination"] = destination
    res = http_get_json(API, params, headers={"Accept-Encoding": "identity"})
    if not res.get("success", True):
        raise RuntimeError(res.get("error"))
    tickets = res.get("data", [])
    for t in tickets:
        t["source"] = "aviasales"
    return tickets


def scan_travelpayouts(wk, fetch_fn=tp_fetch):
    calls = 0
    for dep_m, ret_m in month_pairs(wk):
        for dest in [None] + DESTINATIONS:
            try:
                yield from fetch_fn(dep_m, ret_m, dest)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] {dep_m}/{ret_m} {dest or '*'}: {e}", file=sys.stderr)
            calls += 1
            if fetch_fn is tp_fetch:
                time.sleep(0.4)
    print(f"Travelpayouts 查詢 {calls} 次")


# ---------- 來源 2：Google Flights 主動查詢（fast-flights） ----------
CUR_SYMBOLS = [("NT$", "TWD"), ("US$", "USD"), ("HK$", "HKD"), ("CA$", "CAD"), ("A$", "AUD"),
               ("€", "EUR"), ("£", "GBP"), ("¥", "JPY"), ("₩", "KRW"), ("$", "USD")]


def load_fx():
    """回傳 {幣別: 1 TWD 可換多少該幣別}。"""
    try:
        rates = http_get_json(FX_URL)["rates"]
        if rates.get("USD"):
            return rates
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 匯率下載失敗，使用預設值: {e}", file=sys.stderr)
    return {"TWD": 1, "USD": 1 / 32.0, "JPY": 4.7, "KRW": 43.0, "EUR": 1 / 35.0}


def price_to_twd(text, fx):
    if not text:
        return None
    text = str(text).strip()
    cur = "USD"
    for sym, code in CUR_SYMBOLS:
        if text.startswith(sym) or sym in text:
            cur = code
            break
    m = re.search(r"[\d][\d,\.]*", text)
    if not m:
        return None
    amount = float(m.group(0).replace(",", ""))
    rate = fx.get(cur)
    if not rate:
        return None
    return amount / rate


def parse_clock(s):
    m = re.search(r"(\d{1,2}):(\d{2})\s*([AP]M)?", s or "")
    if not m:
        return ""
    h, mi, ap = int(m.group(1)), m.group(2), m.group(3)
    if ap == "PM" and h != 12:
        h += 12
    if ap == "AM" and h == 12:
        h = 0
    return f"{h:02d}:{mi}"


def gf_query(dep, ret, dest):
    """回傳 fast-flights 的 flights 列表（round-trip、去回都限直航）。"""
    from fast_flights import FlightData, Passengers, get_flights  # noqa: WPS433
    result = get_flights(
        flight_data=[
            FlightData(date=dep.isoformat(), from_airport=ORIGIN, to_airport=dest, max_stops=0),
            FlightData(date=ret.isoformat(), from_airport=dest, to_airport=ORIGIN, max_stops=0),
        ],
        trip="round-trip",
        seat="economy",
        passengers=Passengers(adults=1),
        fetch_mode="common",   # 直接查 Google；不走需要 token 的備援伺服器
    )
    return list(getattr(result, "flights", []) or [])


NO_RESULT_HINTS = ("no flights", "no result", "not found", "list index out of range", "nonetype")


def is_no_result(err):
    s = str(err).lower()
    return any(h in s for h in NO_RESULT_HINTS)


def scan_google(wk, query_fn=gf_query, fx=None):
    fx = fx or load_fx()
    calls = errors = streak = 0
    deadline = time.time() + GF_TIME_BUDGET_MIN * 60
    for dep, ret in wk:
        for dest in GF_DESTINATIONS:
            if time.time() > deadline:
                print(f"[info] 已達時間上限 {GF_TIME_BUDGET_MIN} 分鐘，先存檔結束（查到 {dep}）", file=sys.stderr)
                print(f"Google Flights 查詢 {calls} 次，失敗 {errors} 次")
                return
            calls += 1
            flights = []
            for attempt in range(2):          # 失敗會休息後重試一次
                try:
                    flights = query_fn(dep, ret, dest)
                    streak = 0
                    break
                except Exception as e:  # noqa: BLE001
                    if is_no_result(e):        # 該航線當天沒有直飛 → 不算失敗
                        streak = 0
                        break
                    msg = str(e).splitlines()[0][:120] if str(e) else type(e).__name__
                    if attempt == 0:
                        if query_fn is gf_query:
                            time.sleep(random.uniform(10, 20))
                        continue
                    errors += 1
                    streak += 1
                    print(f"[warn] Google {dep} {dest}: {msg}", file=sys.stderr)
            if streak in (10, 20):              # 連續失敗 → 長休息讓 Google 解除限速
                print(f"[info] 連續 {streak} 次失敗，休息 5 分鐘", file=sys.stderr)
                if query_fn is gf_query:
                    time.sleep(300)
            if streak >= 30:
                print("[error] 連續 30 次失敗（被 Google 擋下），提前結束本次 Google 掃描", file=sys.stderr)
                print(f"Google Flights 查詢 {calls} 次，失敗 {errors} 次")
                return
            for f in flights:
                stops = getattr(f, "stops", None)
                if stops not in (0, "0", None):
                    continue
                twd = price_to_twd(getattr(f, "price", ""), fx)
                if twd is None:
                    continue
                q = urllib.parse.quote(f"Flights to {dest} from {ORIGIN} on {dep} through {ret} nonstop")
                yield {
                    "source": "google",
                    "origin": ORIGIN,
                    "destination": dest,
                    "destination_airport": dest,
                    "price": round(twd),
                    "airline": getattr(f, "name", "") or "",
                    "flight_number": "",
                    "departure_at": f"{dep.isoformat()}T{parse_clock(getattr(f, 'departure', ''))}",
                    "return_at": f"{ret.isoformat()}T",
                    "transfers": 0,
                    "return_transfers": 0,
                    "url": f"https://www.google.com/travel/flights?q={q}&curr=TWD&hl=zh-TW",
                }
            if query_fn is gf_query:
                time.sleep(random.uniform(3.0, 6.0))
    print(f"Google Flights 查詢 {calls} 次，失敗 {errors} 次")


# ---------- 主流程 ----------
def run(source="aviasales", tickets_fn=None, today=None, country_map=None):
    today = today or dt.datetime.now(TW).date()
    wk = weekends(today, END_DATE)
    if not wk:
        print("監控區間已結束或設定無效。")
        return []
    weekend_set = set(wk)
    country_map = country_map if country_map is not None else load_country_map()

    if tickets_fn is None:
        tickets_fn = scan_google if source == "google" else scan_travelpayouts

    best = {}
    for t in tickets_fn(wk):
        if matches(t, weekend_set, country_map):
            k = key_of(t)
            if k not in best or float(t["price"]) < float(best[k]["price"]):
                best[k] = t

    state = load_state()
    alerts = []
    for k, t in sorted(best.items(), key=lambda kv: float(kv[1]["price"])):
        price = float(t["price"])
        prev = state.get(k)
        # 舊版紀錄的 key 多了航空公司欄位，順便相容
        if prev is None:
            legacy = k.split(">", 1)[1]
            prev = state.get(legacy) if ORIGIN == "KHH" else None
        if prev is None and ORIGIN == "KHH":
            prev = min((v for kk, v in state.items() if kk.startswith(legacy + "|")), default=None)
        if prev is None or price < prev:
            alerts.append(t)
            state[k] = price

    for t in alerts:
        send_telegram(fmt(t))
    save_state(state, today)
    write_results(best, country_map, len(wk), source, today)
    print(f"[{source}] {ORIGIN}⇄{len(SELECTED)}個機場，週{WD_NAMES[DEP_WD]}去週{WD_NAMES[RET_WD]}回，< {PRICE_LIMIT}；掃描 {len(wk)} 趟日期；符合 {len(best)} 筆，新通知 {len(alerts)} 筆。")
    return alerts


if __name__ == "__main__":
    if "--test-telegram" in sys.argv:
        send_telegram("✅ KHH 機票監控：Telegram 通知測試成功")
        sys.exit(0)
    if "--google" in sys.argv:
        run("google")
    else:
        if not TP_TOKEN and not DRY_RUN:
            sys.exit("請設定 TP_TOKEN（Travelpayouts API token）")
        run("aviasales")
