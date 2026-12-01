# -*- coding: utf-8 -*-
"""
東橫INN 24小時空房監察員
========================
每 interval_seconds 秒向東橫INN官網查詢指定酒店、指定每一晚嘅空房,
一旦偵測到有房(或有更多房),即刻經 Telegram 通知你。

用法:
    python toyoko_monitor.py            # 正常監察 (Ctrl+C 停止)
    python toyoko_monitor.py --test     # 只查一次,並將而家嘅空房狀態發去 Telegram
    python toyoko_monitor.py --once     # 只查一次,唔發Telegram(除咗有新變化)

只使用 Python 標準庫,毋須 pip install。
"""

import json
import os
import random
import re
import sys
import time
import logging
import urllib.parse
import urllib.request
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ---------------------------------------------------------------- 基本設定

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
LOG_PATH = BASE_DIR / "monitor.log"
LOCK_PATH = BASE_DIR / "monitor.lock"

# 用繁體中文版網頁(顯示中文酒店名/房名)
SITE_LOCALE = "china"
ROOM_PLAN_URL = "https://www.toyoko-inn.com/{locale}/search/result/room_plan/"

WEEKDAY = ["一", "二", "三", "四", "五", "六", "日"]

log = logging.getLogger("toyoko")

# ---------------------------------------------------------------- 工具函數

def setup_logging() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    log.setLevel(logging.INFO)
    fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            log.warning("state.json 讀取失敗,當作全新狀態")
    return {}


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_PATH)


def http_get(url: str, timeout: int = 25, retries: int = 3) -> str:
    """GET 一個網頁,失敗自動重試。"""
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
                "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as e:
            last_err = e
            if attempt < retries:
                wait = 5 * attempt
                log.warning("請求失敗(%s/3):%s — %s 秒後重試", attempt, e, wait)
                time.sleep(wait)
    raise ConnectionError(f"請求最終失敗: {last_err}")


def send_telegram(token: str, chat_id: str, text: str) -> bool:
    """經 Telegram Bot API 發送 HTML 訊息。冇設定 token 時(例如 App 雲端模式)直接跳過。"""
    if not token or not chat_id:
        return False
    api = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode("utf-8")
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(api, data=payload, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                if body.get("ok"):
                    return True
                log.warning("Telegram 回應錯誤: %s", body)
        except Exception as e:
            log.warning("Telegram 發送失敗(%s/3): %s", attempt, e)
            time.sleep(3 * attempt)
    log.error("Telegram 訊息最終發送失敗: %s", text[:120].replace("\n", " "))
    return False


def esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------------------------------------------------------- 防重複開啟

def _pid_alive(pid: int) -> bool:
    """檢查某 PID 嘅程序仲喺唔喺度(Windows / 其他平台都支援)。"""
    try:
        if os.name == "nt":
            import ctypes
            k = ctypes.windll.kernel32
            h = k.OpenProcess(0x100000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            k.CloseHandle(h)
            return True
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def acquire_lock() -> bool:
    """確保同一時間只有一個監察程序。回傳 False 表示已經有另一個喺度行。"""
    if LOCK_PATH.exists():
        try:
            old = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
            if old.get("pid") and _pid_alive(old["pid"]):
                return False
        except Exception:
            pass  # 鎖檔壞咗/過期,照開
    LOCK_PATH.write_text(
        json.dumps({"pid": os.getpid(), "started": datetime.now().isoformat()}, ensure_ascii=False),
        encoding="utf-8")
    return True


def release_lock() -> None:
    try:
        if LOCK_PATH.exists():
            LOCK_PATH.unlink()
    except Exception:
        pass


# ---------------------------------------------------------------- 東橫官網解析

def parse_checkin_dates(cfg: dict):
    """由 checkin_start / checkin_end 產生要監察嘅每一晚入住日。"""
    start = date.fromisoformat(cfg["checkin_start"])
    end = date.fromisoformat(cfg["checkin_end"])
    if end < start:
        raise ValueError("checkin_end 早過 checkin_start")
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def fetch_vacancy(cfg: dict, hotel_code: str, checkin: date, checkout: date) -> dict:
    """查詢某酒店某一晚嘅空房。回傳 {'title', 'entries': [...], 'can_reserve'}"""
    qs = urllib.parse.urlencode({
        "hotel": hotel_code,
        "start": checkin.isoformat(),
        "end": checkout.isoformat(),
        "people": cfg.get("people", 1),
        "room": cfg.get("rooms", 1),
        "smoking": cfg.get("smoking", "ALL"),
    })
    url = ROOM_PLAN_URL.format(locale=SITE_LOCALE) + "?" + qs
    html = http_get(url)
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">([\s\S]*?)</script>', html)
    if not m:
        raise ValueError("網頁結構改變了(搵唔到 __NEXT_DATA__)")

    plan = json.loads(m.group(1))["props"]["pageProps"].get("planResponse") or {}
    # 只監察禁煙房:specs.isSmoking=True 代表吸煙房(已用官網顯示實證),直接跳過
    only_non_smoking = (cfg.get("smoking", "noSmoking") == "noSmoking")
    entries = []
    for rt in plan.get("roomTypeList") or []:
        rt_name = (rt.get("roomTypeName") or "").strip()
        is_smoking_room = bool((rt.get("specs") or {}).get("isSmoking"))
        if only_non_smoking and is_smoking_room:
            continue
        smoking = "吸煙" if is_smoking_room else "禁煙"
        for p in rt.get("plans") or []:
            vacant = (p.get("vacant") or {})
            rooms = int(vacant.get("generalVacantRoom") or 0)   # 非會員可訂房數
            if rooms <= 0:
                continue
            price = ((p.get("price") or {}).get("generalPrice"))
            entries.append({
                "key": f"{rt_name}|{smoking}|{p.get('planCode')}",
                "room": rt_name,
                "smoking": smoking,
                "plan": (p.get("planName") or "").strip(),
                "rooms": rooms,
                "price": price,
            })
    return {
        "title": (plan.get("hotelTitle") or hotel_code).strip(),
        "entries": entries,
        "can_reserve": bool(plan.get("canReservation", True)),
        "url": url,
    }


def booking_link(cfg: dict, hotel_code: str, checkin: date, checkout: date) -> str:
    qs = urllib.parse.urlencode({
        "hotel": hotel_code,
        "start": checkin.isoformat(),
        "end": checkout.isoformat(),
        "people": cfg.get("people", 1),
        "room": cfg.get("rooms", 1),
        "smoking": cfg.get("smoking", "ALL"),
    })
    return "https://www.toyoko-inn.com/china/search/result/room_plan/?" + qs


# ---------------------------------------------------------------- 通知內容

def fmt_day(d: date) -> str:
    return f"{d.month}月{d.day}日({WEEKDAY[d.weekday()]})"


def write_results(cfg: dict, state: dict, path: Path) -> None:
    """將目前空房狀況寫入 results.json(畀 App 讀取)。"""
    nights = list(parse_checkin_dates(cfg))
    data = {
        # 用 UTC(+Z),App 會自動轉做用家手機嘅本地時間顯示
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "checkin_start": cfg["checkin_start"],
        "checkin_end": cfg["checkin_end"],
        "people": cfg.get("people", 1),
        "rooms": cfg.get("rooms", 1),
        "smoking": cfg.get("smoking", "noSmoking"),
        "hotels": [],
    }
    for hotel in cfg["hotels"]:
        entry = {"code": hotel["code"], "name": hotel["name"], "nights": []}
        for d in nights:
            key = f"{hotel['code']}|{d.isoformat()}"
            cur = state.get(key) or {}
            avail = [{"room": v["room"], "smoking": v["smoking"], "plan": v["plan"],
                      "rooms": v["rooms"], "price": v["price"]} for v in cur.values()]
            entry["nights"].append({
                "checkin": d.isoformat(),
                "checkout": (d + timedelta(days=1)).isoformat(),
                "available": avail,
                "url": booking_link(cfg, hotel["code"], d, d + timedelta(days=1)),
            })
        data["hotels"].append(entry)
    p = Path(path)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    log.info("結果已寫入 %s", p)


def notify_error_once(cfg: dict, state: dict, reason: str) -> None:
    """雲端模式:出錯時經 Telegram 通知(最多每2小時一次,避免轟炸)。"""
    token, chat = cfg.get("telegram_token"), cfg.get("chat_id")
    if not token or not chat:
        return
    last = state.get("_last_err_notify") or 0
    now = time.time()
    if now - last < 2 * 3600:
        return
    state["_last_err_notify"] = now
    save_state(state)
    send_telegram(token, chat, "⚠️ 東橫監察出錯\n" + reason)


def build_appear_message(hotel: dict, checkin: date, checkout: date, new_entries: list) -> str:
    lines = [f"🏨 <b>{esc(hotel['name'])}</b> 有房呀!🔔", ""]
    lines.append(f"📅 <b>{fmt_day(checkin)}</b> 入住 → {fmt_day(checkout)} 退房")
    for e in new_entries:
        price = f" ¥{e['price']:,}" if e["price"] else ""
        lines.append(f"• <b>{esc(e['room'])}</b>({e['smoking']})— {e['rooms']}間 —{price}")
        if e["plan"]:
            lines.append(f"   └ {esc(e['plan'])}")
    lines.append("")
    lines.append("🔗 <a href=\"" + hotel["_link"] + "\">即刻去預約</a>")
    lines.append(f"⏰ 偵測時間:{datetime.now().strftime('%H:%M:%S')}")
    return "\n".join(lines)


def build_disappear_message(hotel: dict, checkin: date, gone_entries: list) -> str:
    names = "、".join(f"{e['room']}({e['smoking']})" for e in gone_entries[:4])
    return (f"⚠️ <b>{esc(hotel['name'])}</b>\n"
            f"📅 {fmt_day(checkin)} 呢啲房啱啱俾人訂咗:{names}")


# ---------------------------------------------------------------- 主程式

def check_cycle(cfg: dict, state: dict, notify: bool) -> dict:
    """查一輪所有酒店×所有晚。回傳統計。"""
    today = date.today()
    nights = list(parse_checkin_dates(cfg))
    stats = {"checked": 0, "failed": 0, "notified": 0, "skipped_past": 0}

    for hotel in cfg["hotels"]:
        code, name = hotel["code"], hotel["name"]
        for checkin in nights:
            if checkin < today:
                stats["skipped_past"] += 1
                continue
            checkout = checkin + timedelta(days=1)
            key = f"{code}|{checkin.isoformat()}"
            try:
                result = fetch_vacancy(cfg, code, checkin, checkout)
                stats["checked"] += 1
            except Exception as e:
                stats["failed"] += 1
                log.error("查詢失敗 %s %s: %s", name, checkin, e)
                continue

            hotel["_link"] = booking_link(cfg, code, checkin, checkout)
            new_map = {e["key"]: e for e in result["entries"]}
            old_map = state.get(key) or {}

            appeared, more_rooms, gone = [], [], []
            for k, e in new_map.items():
                o = old_map.get(k)
                if o is None:
                    appeared.append(e)
                elif e["rooms"] > o["rooms"]:
                    more_rooms.append(e)
            if cfg.get("notify_disappear"):
                for k, o in old_map.items():
                    if k not in new_map:
                        gone.append(o)

            if appeared or more_rooms:
                msg = build_appear_message(hotel, checkin, checkout, appeared + more_rooms)
                if more_rooms and not appeared:
                    msg = msg.replace("有房呀!🔔", "多咗房!📈", 1)
                if notify and send_telegram(cfg["telegram_token"], cfg["chat_id"], msg):
                    stats["notified"] += 1
                log.info("通知: %s %s — %d 項新空房", name, checkin, len(appeared + more_rooms))
            for e in gone:
                if notify:
                    send_telegram(cfg["telegram_token"], cfg["chat_id"],
                                  build_disappear_message(hotel, checkin, [e]))
                    stats["notified"] += 1
                log.info("消失: %s %s — %s", name, checkin, e["room"])

            # 儲存最新狀態(只保留有房計劃)
            state[key] = {k: {"room": e["room"], "smoking": e["smoking"],
                              "plan": e["plan"], "rooms": e["rooms"],
                              "price": e["price"]} for k, e in new_map.items()}
    return stats


def startup_message(cfg: dict) -> str:
    nights = [d for d in parse_checkin_dates(cfg) if d >= date.today()]
    hotels = "、".join(f"{h['name']}({h['code']})" for h in cfg["hotels"])
    mins = cfg["interval_seconds"] / 60
    return (f"🟢 <b>東橫INN空房監察員開工!</b>\n\n"
            f"🏨 酒店:{esc(hotels)}\n"
            f"📅 監察入住日:{fmt_day(nights[0])} 至 {fmt_day(nights[-1])}(共{len(nights)}晚)\n"
            f"👤 {cfg.get('people', 1)}人 / {cfg.get('rooms', 1)}房\n"
            f"⏱ 每 {mins:g} 分鐘檢查一次\n\n"
            f"一旦偵測到空房,會即刻通知你。有嘢改設定可以編輯 config.json。")


def main() -> None:
    setup_logging()
    test_mode = "--test" in sys.argv
    once_mode = test_mode or "--once" in sys.argv

    # --results <路徑>:每次檢查後將空房狀況寫入該檔案(雲端 App 模式用)
    results_path = None
    for i, a in enumerate(sys.argv):
        if a == "--results" and i + 1 < len(sys.argv):
            results_path = Path(sys.argv[i + 1])

    cfg = load_config()
    state = load_state()

    # 支援環境變數(GitHub Actions 雲端運行用),優先過 config.json
    cfg["telegram_token"] = os.environ.get("TELEGRAM_TOKEN") or cfg.get("telegram_token")
    cfg["chat_id"] = os.environ.get("TELEGRAM_CHAT_ID") or cfg.get("chat_id")

    if test_mode:
        log.info("== 測試模式:查一次並發送完整報告 ==")
        stats = check_cycle(cfg, state, notify=True)
        save_state(state)
        # 測試模式:無論有冇變化都發一份現況
        report = ["📋 <b>監察現況報告(測試)</b>", ""]
        nights = [d for d in parse_checkin_dates(cfg) if d >= date.today()]
        for hotel in cfg["hotels"]:
            for d in nights:
                key = f"{hotel['code']}|{d.isoformat()}"
                cur = state.get(key) or {}
                if cur:
                    detail = "\n".join(f"  • {v['room']}({v['smoking']}) {v['rooms']}間 ¥{v['price']:,}"
                                       for v in cur.values())
                    report.append(f"✅ {fmt_day(d)}:\n{detail}")
                else:
                    report.append(f"❌ {fmt_day(d)}:滿房")
        send_telegram(cfg["telegram_token"], cfg["chat_id"], "\n".join(report))
        log.info("測試完成: 查詢 %s 次, 失敗 %s", stats["checked"], stats["failed"])
        return

    # 防止同時開兩個監察(會重複通知);--once / --test 模式唔需要鎖
    if not once_mode and not acquire_lock():
        msg = "⛔ 已經有另一個監察程式喺度運行緊,唔使開兩個!請用返原本嗰個視窗。"
        log.error(msg)
        send_telegram(cfg["telegram_token"], cfg["chat_id"], msg)
        time.sleep(3)
        return

    send_telegram(cfg["telegram_token"], cfg["chat_id"], startup_message(cfg))
    log.info("監察開始: %s 晚 x %s 間酒店, 每 %s 秒一次",
             len(list(parse_checkin_dates(cfg))), len(cfg["hotels"]), cfg["interval_seconds"])

    interval = max(20, int(cfg.get("interval_seconds", 300)))
    last_heartbeat = time.time()
    consecutive_all_fail = 0
    last_fail_notify = 0.0

    try:
        while True:
            started = time.time()
            err = None
            try:
                stats = check_cycle(cfg, state, notify=True)
                save_state(state)
                if results_path:
                    write_results(cfg, state, results_path)
                if stats["failed"] == 0:
                    consecutive_all_fail = 0
                elif stats["checked"] == 0 and stats["skipped_past"] == 0:
                    consecutive_all_fail += 1
                log.info("一輪完成: 查詢 %s, 失敗 %s, 通知 %s (需時 %.1fs)",
                         stats["checked"], stats["failed"], stats["notified"], time.time() - started)

                # 全部查詢連續失敗時提醒(最多每2小時提一次)
                if consecutive_all_fail >= 10 and time.time() - last_fail_notify > 7200:
                    send_telegram(cfg["telegram_token"], cfg["chat_id"],
                                  "⚠️ 東橫官網連續多輪查詢失敗,可能網站改版或網絡中斷,請檢查監察程式。")
                    last_fail_notify = time.time()

                # 所有晚數都過咗 → 完成收工
                nights = [d for d in parse_checkin_dates(cfg) if d >= date.today()]
                if not nights:
                    send_telegram(cfg["telegram_token"], cfg["chat_id"],
                                  "🏁 所有監察日期已過,監察員收工。多謝使用!")
                    log.info("所有日期已過,程式結束")
                    return

                # 心跳報告
                hb_hours = float(cfg.get("heartbeat_hours", 12))
                if hb_hours > 0 and time.time() - last_heartbeat >= hb_hours * 3600:
                    avail = sum(1 for k, v in state.items() if v)
                    send_telegram(cfg["telegram_token"], cfg["chat_id"],
                                  f"💓 監察員運作正常。目前 {avail} 晚有房資料。")
                    last_heartbeat = time.time()
            except KeyboardInterrupt:
                raise
            except Exception as e:
                err = e
                log.error("一輪出錯(繼續運行): %s", e)

            if once_mode:
                log.info("--once 模式,執行一次後結束")
                # 雲端模式錯誤通知:全部查詢失敗 / 程式出錯 → Telegram 提醒(最多每2小時一次)
                if (stats["checked"] == 0 and stats["failed"] > 0) or err is not None:
                    reason = ("所有空房查詢都失敗 — 可能官網封鎖/改版或網絡中斷。"
                              if err is None else f"程式錯誤:{err}")
                    notify_error_once(cfg, state, reason)
                    sys.exit(1)
                return

            sleep_s = interval * (1 + random.uniform(0, 0.15))   # 少少隨機,避免太規律
            time.sleep(sleep_s)
    except KeyboardInterrupt:
        send_telegram(cfg["telegram_token"], cfg["chat_id"], "🛑 監察員已手動停止。")
        log.info("使用者停止程式")
    finally:
        if not once_mode:
            release_lock()


if __name__ == "__main__":
    main()
