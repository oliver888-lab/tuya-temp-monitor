#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
成型產線溫度監控 — 本機獨立伺服器 (Python 3 零套件版，不需安裝 Node.js)
功能與 Netlify 版 / Node 版 100% 相同：
- 自動讀取 .env 與 devices.json
- 每 60 秒向塗鴉雲端取樣 (若塗鴉連不上或設 MOCK=1，自動提供完整示範曲線供本機測試)
- 儲存於 data/<sensorId>.jsonl 與 data/state.json (保留 90 天)
- 提供 http://localhost:3000 (以及廠內區網 http://10.35.39.51:3000) 完整網頁與 API
"""
import hashlib
import hmac
import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(ROOT, "public")
DATA_DIR = os.path.join(ROOT, "data")
os.makedirs(DATA_DIR, exist_ok=True)

MINUTE_MS = 60_000
DAY_MS = 86_400_000
GAP_MS = 5 * MINUTE_MS
TEMP_CODES = ["va_temperature", "temp_current", "temperature", "temp_value"]


def load_env(path):
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if k and k not in os.environ:
                os.environ[k] = v


load_env(os.path.join(ROOT, ".env"))


def env_num(key, default):
    val = os.environ.get(key, "")
    if val == "":
        return default
    try:
        return float(val) if "." in str(val) or isinstance(default, float) else int(val)
    except ValueError:
        return default


def get_config():
    with open(os.path.join(ROOT, "devices.json"), "r", encoding="utf-8") as f:
        raw = json.load(f)
    cfg = {
        "port": int(env_num("PORT", 3000)),
        "title": os.environ.get("SITE_TITLE") or "成型產線溫度監控",
        "pollSec": max(10, int(env_num("POLL_INTERVAL_SEC", 60))),
        "threshold": float(env_num("ANOMALY_THRESHOLD_C", 1.0)),
        "minTemp": float(env_num("TEMP_MIN_C", 45.0)),
        "maxTemp": float(env_num("TEMP_MAX_C", 55.0)),
        "alarmCooldownMin": int(env_num("ALARM_COOLDOWN_MIN", 30)),
        "tzOffsetMin": int(env_num("TZ_OFFSET_MIN", 420)),
        "retainDays": int(env_num("RETAIN_DAYS", 90)),
        "tempCode": os.environ.get("TEMP_CODE", ""),
        "divisor": float(env_num("TEMP_DIVISOR", 10.0)) or 10.0,
        "tuya": {
            "accessId": os.environ.get("TUYA_ACCESS_ID", "").strip(),
            "accessSecret": os.environ.get("TUYA_ACCESS_SECRET", "").strip(),
            "baseUrl": (os.environ.get("TUYA_BASE_URL") or "https://openapi-sg.iotbing.com").rstrip("/"),
        },
    }
    lines = []
    sensors = []
    for li, line in enumerate(raw.get("lines", [])):
        lid = str(line.get("id") or f"line{li + 1}")
        l_sensors = []
        for si, s in enumerate(line.get("sensors", [])):
            sid = str(s.get("id") or f"{lid}-s{si + 1}")
            sobj = {
                "id": sid,
                "name": s.get("name") or f"感測點 {si + 1}",
                "deviceId": (s.get("deviceId") or "").strip(),
                "tempCode": s.get("tempCode") or cfg["tempCode"],
                "divisor": float(s.get("divisor") or cfg["divisor"]),
                "threshold": float(s.get("threshold") if s.get("threshold") not in (None, "") else cfg["threshold"]),
                "minTemp": float(s.get("minTemp") if s.get("minTemp") not in (None, "") else cfg["minTemp"]),
                "maxTemp": float(s.get("maxTemp") if s.get("maxTemp") not in (None, "") else cfg["maxTemp"]),
                "index": len(sensors),
            }
            l_sensors.append(sobj)
            sensors.append(sobj)
        lines.append({"id": lid, "name": line.get("name") or f"產線 {li + 1}", "sensors": l_sensors})
    cfg["lines"] = lines
    cfg["sensors"] = sensors
    any_dev = any(s["deviceId"] for s in sensors)
    cfg["mock"] = os.environ.get("MOCK") == "1" or not (cfg["tuya"]["accessId"] and cfg["tuya"]["accessSecret"] and any_dev)
    return cfg


CFG = get_config()
TZ_MS = CFG["tzOffsetMin"] * 60_000
STATE_FILE = os.path.join(DATA_DIR, "state.json")
LOCK = threading.Lock()


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"sensors": {}, "linePresets": {}, "shoeCatalog": [], "days": {}}


STATE = load_state()
STATE.setdefault("sensors", {})
STATE.setdefault("linePresets", {})
STATE.setdefault("shoeCatalog", [])
STATE.setdefault("days", {})


def save_state():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(STATE, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def local_day_start(ts):
    return ((ts + TZ_MS) // DAY_MS) * DAY_MS - TZ_MS


def local_min_of_day(ts):
    return ((ts + TZ_MS) % DAY_MS) // MINUTE_MS


def is_record_time(ts):
    m = local_min_of_day(ts)
    return 420 <= m <= 1140


def is_alert_time(ts):
    m = local_min_of_day(ts)
    return (450 <= m <= 680) or (750 <= m <= 1110)


def eval_anomaly_code(t, v, raw_anomaly, sensor):
    if not is_alert_time(t):
        return 0
    if v < sensor["minTemp"]:
        return 3
    if v > sensor["maxTemp"]:
        return 4
    if raw_anomaly in ("drop", 1):
        return 1
    if raw_anomaly in ("spike", 2):
        return 2
    return 0


def mock_value(ts, i=0):
    minute = ts // 60_000
    sec = (ts // 1000) % 60
    base = 49 + (i % 3) * 1.5 + (i // 3) * 0.5
    v = base + 2.2 * math.sin(ts / ((18 + i) * 60_000) + i) + 0.1 * math.sin(ts / 7000 + i)
    if (minute + i * 7) % (47 + i * 5) == 0 and 20 <= sec < 40:
        v -= 5.5
    return round(v, 1)


def apply_line_preset(line):
    p = STATE.get("linePresets", {}).get(line["id"])
    if not p:
        return {**line, "shoeName": "", "cardUid": "", "minTemp": CFG["minTemp"], "maxTemp": CFG["maxTemp"]}
    min_t = float(p.get("minTemp") if p.get("minTemp") is not None else CFG["minTemp"])
    max_t = float(p.get("maxTemp") if p.get("maxTemp") is not None else CFG["maxTemp"])
    return {
        **line,
        "shoeName": p.get("shoeName", ""),
        "cardUid": p.get("cardUid", ""),
        "minTemp": min_t,
        "maxTemp": max_t,
        "sensors": [{**s, "minTemp": min_t, "maxTemp": max_t} for s in line["sensors"]],
    }


# ---- 塗鴉 OpenAPI (Python 標準庫實作) ----
EMPTY_HASH = hashlib.sha256(b"").hexdigest()
TUYA_TOKEN = {"token": None, "expiresAt": 0}


def tuya_request(path_with_query, token="", method="GET", body_obj=None):
    t = str(int(time.time() * 1000))
    nonce = str(uuid.uuid4())
    body_bytes = json.dumps(body_obj).encode("utf-8") if body_obj else b""
    body_hash = hashlib.sha256(body_bytes).hexdigest() if body_bytes else EMPTY_HASH
    string_to_sign = "\n".join([method, body_hash, "", path_with_query])
    payload = (CFG["tuya"]["accessId"] + token + t + nonce + string_to_sign).encode("utf-8")
    sign = hmac.new(CFG["tuya"]["accessSecret"].encode("utf-8"), payload, hashlib.sha256).hexdigest().upper()
    headers = {
        "client_id": CFG["tuya"]["accessId"],
        "sign": sign,
        "t": t,
        "nonce": nonce,
        "sign_method": "HMAC-SHA256",
    }
    if token:
        headers["access_token"] = token
    if body_bytes:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        CFG["tuya"]["baseUrl"] + path_with_query,
        data=body_bytes if body_bytes else None,
        headers=headers,
        method=method,
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("success"):
        raise RuntimeError(f"Tuya API {data.get('code')}: {data.get('msg')}")
    return data.get("result")


def tuya_authed(path_with_query, method="GET", body_obj=None):
    now_ms = int(time.time() * 1000)
    if not TUYA_TOKEN["token"] or now_ms >= TUYA_TOKEN["expiresAt"]:
        r = tuya_request("/v1.0/token?grant_type=1")
        TUYA_TOKEN["token"] = r["access_token"]
        TUYA_TOKEN["expiresAt"] = now_ms + (int(r.get("expire_time", 7200)) - 60) * 1000
    return tuya_request(path_with_query, TUYA_TOKEN["token"], method, body_obj)


def pick_temperature(status_list, code, divisor):
    items = status_list if isinstance(status_list, list) else []
    target = None
    if code:
        target = next((x for x in items if x.get("code") == code), None)
    else:
        for c in TEMP_CODES:
            target = next((x for x in items if x.get("code") == c), None)
            if target:
                break
    if not target or not isinstance(target.get("value"), (int, float)):
        raise RuntimeError("找不到溫度資料點")
    return round(float(target["value"]) / divisor, 2)


def poll_once():
    now = int(time.time() * 1000)
    t = (now // MINUTE_MS) * MINUTE_MS
    in_rec = is_record_time(t)
    day_key = datetime.fromtimestamp(t / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    lines = [apply_line_preset(l) for l in CFG["lines"]]
    active = [s for l in lines for s in l["sensors"] if s["deviceId"]]
    if not active or CFG["mock"]:
        return
    try:
        ids = ",".join(sorted({s["deviceId"] for s in active}))
        res = tuya_authed(f"/v1.0/devices/status?device_ids={ids}") or []
        status_map = {d["id"]: d.get("status", []) for d in res if "id" in d}
    except Exception as err:
        with LOCK:
            for s in active:
                st = STATE["sensors"].setdefault(s["id"], {})
                st["lastError"] = str(err)
        return

    with LOCK:
        day_obj = STATE["days"].setdefault(day_key, {})
        for s in active:
            st = STATE["sensors"].setdefault(s["id"], {})
            try:
                val = pick_temperature(status_map.get(s["deviceId"], []), s["tempCode"], s["divisor"])
                if in_rec:
                    prev = st.get("prev")
                    raw_anom = None
                    if prev and (t - prev["t"] <= GAP_MS):
                        if prev["v"] - val >= s["threshold"]:
                            raw_anom = "drop"
                        elif val - prev["v"] >= s["threshold"]:
                            raw_anom = "spike"
                    code = eval_anomaly_code(t, val, raw_anom, s)
                    rows = day_obj.setdefault(s["id"], [])
                    row = [t, val, val, val, code]
                    if rows and rows[-1][0] == t:
                        rows[-1] = row
                    else:
                        rows.append(row)
                    st["prev"] = {"t": t, "v": val}
                st["latest"] = {"t": now, "v": val}
                st["lastOkAt"] = now
                st["lastError"] = None
            except Exception as err:
                st["lastError"] = str(err)
        save_state()


def poll_loop():
    while True:
        try:
            poll_once()
        except Exception:
            pass
        time.sleep(CFG["pollSec"])


def resolve_window(query, now):
    date_str = (query.get("date", [""])[0] or "").strip()
    if len(date_str) == 10 and date_str[4] == "-" and date_str[7] == "-":
        y, m, d = map(int, date_str.split("-"))
        day0 = int(datetime(y, m, d, tzinfo=timezone.utc).timestamp() * 1000) - TZ_MS
        return "date", date_str, day0 + 7 * 3600_000, day0 + 19 * 3600_000, 12, 1
    rng = query.get("range", ["today"])[0] or "today"
    today0 = local_day_start(now)
    if rng == "today":
        return "today", "", today0 + 7 * 3600_000, today0 + 19 * 3600_000, 12, 1
    if rng == "yesterday":
        y0 = today0 - DAY_MS
        return "yesterday", "", y0 + 7 * 3600_000, y0 + 19 * 3600_000, 12, 1
    if rng == "week":
        dt = datetime.fromtimestamp((today0 + 12 * 3600_000) / 1000, tz=timezone.utc)
        dow = dt.weekday()
        mon0 = today0 - dow * DAY_MS
        return "week", "", mon0 + 7 * 3600_000, mon0 + 6 * DAY_MS + 19 * 3600_000, 168, 5
    return "today", "", today0 + 7 * 3600_000, today0 + 19 * 3600_000, 12, 1


def gen_mock_points(sensor, since, until, now):
    end = min(until, now)
    start = ((since - MINUTE_MS) // MINUTE_MS) * MINUTE_MS
    idx = sensor["index"]
    pts = []
    prev_v = None
    for ts in range(start, end + 1, MINUTE_MS):
        if not is_record_time(ts):
            continue
        v1 = mock_value(ts, idx)
        v2 = mock_value(ts + 30_000, idx)
        mn, mx = min(v1, v2), max(v1, v2)
        v = v2
        raw_anom = None
        if prev_v is not None:
            drop = prev_v - mn
            rise = mx - prev_v
            if drop >= sensor["threshold"] or rise >= sensor["threshold"]:
                if drop >= rise:
                    v, raw_anom = mn, "drop"
                else:
                    v, raw_anom = mx, "spike"
        prev_v = v2
        if ts >= since:
            code = eval_anomaly_code(ts, v, raw_anom, sensor)
            pts.append([ts, round(v, 1), round(mn, 1), round(mx, 1), code])
    return pts, {"t": now, "v": mock_value(now, idx)}


def build_readings(query):
    now = int(time.time() * 1000)
    rng, date_str, since, until, hours, step_min = resolve_window(query, now)
    line_filter = (query.get("line", [""])[0] or "").strip()
    with LOCK:
        lines = [apply_line_preset(l) for l in CFG["lines"] if not line_filter or l["id"] == line_filter]
        out_lines = []
        for line in lines:
            out_sensors = []
            for s in line["sensors"]:
                st = STATE["sensors"].get(s["id"], {})
                all_rows = []
                for day_rows in STATE["days"].values():
                    for r in day_rows.get(s["id"], []):
                        if since <= r[0] <= until and is_record_time(r[0]):
                            code = eval_anomaly_code(r[0], r[1], r[4], s)
                            all_rows.append([r[0], r[1], r[2], r[3], code])
                all_rows.sort(key=lambda x: x[0])
                # 若本機還沒有雲端抓到的歷史點 (或該感測器未設定)，自動提供完整示範曲線方便本機測試介面
                use_mock = CFG["mock"] or not all_rows
                if use_mock:
                    pts, mock_latest = gen_mock_points(s, since, until, now)
                    latest = st.get("latest") or mock_latest
                    stale = False
                else:
                    pts = all_rows
                    latest = st.get("latest")
                    stale = bool(s["deviceId"]) and (not st.get("lastOkAt") or now - st["lastOkAt"] > 180_000)
                if step_min > 1 and pts:
                    step_ms = step_min * MINUTE_MS
                    grouped = []
                    for p in pts:
                        gt = (p[0] // step_ms) * step_ms
                        if not grouped or grouped[-1][0] != gt:
                            grouped.append([gt, p[1], p[2], p[3], p[4]])
                        else:
                            g = grouped[-1]
                            g[2] = min(g[2], p[2])
                            g[3] = max(g[3], p[3])
                            if p[4] in (1, 3):
                                g[1], g[4] = min(g[1], p[1]), p[4]
                            elif p[4] in (2, 4) and g[4] not in (1, 3):
                                g[1], g[4] = max(g[1], p[1]), p[4]
                    pts = grouped
                out_sensors.append({
                    "id": s["id"],
                    "name": s["name"],
                    "threshold": s["threshold"],
                    "minTemp": s["minTemp"],
                    "maxTemp": s["maxTemp"],
                    "configured": bool(s["deviceId"]) or use_mock,
                    "stale": stale,
                    "latest": latest,
                    "lastAlarmAt": st.get("lastAlarmAt"),
                    "alarmCooldownMin": CFG["alarmCooldownMin"],
                    "points": pts,
                })
            out_lines.append({
                "id": line["id"],
                "name": line["name"],
                "shoeName": line.get("shoeName", ""),
                "cardUid": line.get("cardUid", ""),
                "minTemp": line.get("minTemp", CFG["minTemp"]),
                "maxTemp": line.get("maxTemp", CFG["maxTemp"]),
                "sensors": out_sensors,
            })
        return {
            "title": CFG["title"],
            "mock": CFG["mock"],
            "pollSec": CFG["pollSec"],
            "serverTime": now,
            "tzOffsetMin": CFG["tzOffsetMin"],
            "retainDays": CFG["retainDays"],
            "minTemp": CFG["minTemp"],
            "maxTemp": CFG["maxTemp"],
            "shoeCatalog": STATE.get("shoeCatalog", []),
            "lastRfid": STATE.get("lastRfid"),
            "range": rng,
            "date": date_str,
            "since": since,
            "until": until,
            "hours": hours,
            "stepMin": step_min,
            "lines": out_lines,
        }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_json(self, body, status=200):
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/readings":
            return self.send_json(build_readings(query))
        if parsed.path == "/api/health":
            return self.send_json({"ok": True, "localServer": True})
        if parsed.path == "/api/alarm":
            return self.send_json({"ok": True, "action": query.get("action", ["beep"])[0]})
        if parsed.path == "/api/preset":
            return self.handle_preset(query)

        rel = "index.html" if parsed.path in ("/", "") else parsed.path.lstrip("/")
        fpath = os.path.abspath(os.path.join(PUBLIC_DIR, rel))
        if not fpath.startswith(PUBLIC_DIR) or not os.path.isfile(fpath):
            return self.send_json({"error": "not found"}, 404)
        with open(fpath, "rb") as f:
            buf = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(buf)))
        self.end_headers()
        self.wfile.write(buf)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length", "0") or "0")
        body_raw = self.rfile.read(length).decode("utf-8", errors="ignore") if length > 0 else ""
        try:
            body_json = json.loads(body_raw) if body_raw else {}
            for k, v in body_json.items():
                query[k] = [str(v)]
        except Exception:
            for k, v in urllib.parse.parse_qs(body_raw).items():
                query[k] = v
        if parsed.path == "/api/preset":
            return self.handle_preset(query)
        return self.send_json({"ok": True})

    def handle_preset(self, query):
        act = (query.get("action", [""])[0] or "").strip()
        now = int(time.time() * 1000)
        with LOCK:
            if act == "setLine":
                lid = (query.get("line", ["line2"])[0] or "line2").strip()
                sname = (query.get("shoeName", [""])[0] or "").strip()
                min_t = float(query.get("minTemp", [CFG["minTemp"]])[0] or CFG["minTemp"])
                max_t = float(query.get("maxTemp", [CFG["maxTemp"]])[0] or CFG["maxTemp"])
                cuid = (query.get("cardUid", [""])[0] or "").strip().upper()
                STATE["linePresets"][lid] = {
                    "shoeName": sname,
                    "minTemp": min_t,
                    "maxTemp": max_t,
                    "cardUid": cuid,
                    "updatedAt": now,
                }
                if sname:
                    cat = STATE.setdefault("shoeCatalog", [])
                    idx = next((i for i, x in enumerate(cat) if x.get("name") == sname), -1)
                    item = {"id": f"shoe_{now}", "name": sname, "minTemp": min_t, "maxTemp": max_t, "cardUid": cuid}
                    if idx >= 0:
                        cat[idx] = item
                    else:
                        cat.append(item)
                save_state()
                return self.send_json({"ok": True, "preset": STATE["linePresets"][lid]})
        return self.send_json({"ok": True, "linePresets": STATE.get("linePresets", {})})


if __name__ == "__main__":
    t = threading.Thread(target=poll_loop, daemon=True)
    t.start()
    srv = ThreadingHTTPServer(("0.0.0.0", CFG["port"]), Handler)
    print(f"本機溫度監控已啟動：http://localhost:{CFG['port']}  (內網網址：http://10.35.39.51:{CFG['port']})", flush=True)
    srv.serve_forever()
