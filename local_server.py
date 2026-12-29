#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
成型產線溫度監控 — 雙軌自動備援伺服器 (Python 3 零外部套件版)
==========================================================================
【雙軌模式 (Dual-Track Failover)】
  - 第一軌 (主線)：塗鴉雲端 OpenAPI (任何廠區、有外網即可連線)
  - 第二軌 (備援)：廠內 Wi-Fi 局域網直連 (UDP 6666/6667/7000 掃描 + TCP 6668 協定 3.3/3.4/3.5)
  - 自動備份本地密鑰：塗鴉雲端正常時，自動抓取並保存每顆溫度計的 16 碼 localKey 到 data/state.json，
    日後就算塗鴉開發者平台試用期到期或外網斷線，也能無縫自動切換至廠內 Wi-Fi 直連！
  - 網頁上內建「模擬塗鴉失效 (強制廠內 Wi-Fi)」一鍵切換按鈕，方便隨時測試備援。
"""
import hashlib
import hmac
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import tuya_lan  # noqa: E402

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
        "dualMode": (os.environ.get("DUAL_MODE") or "auto").strip().lower(),
        "cloudSyncUrl": (os.environ.get("CLOUD_SYNC_URL") or "https://sgv-temp-morniter.netlify.app").rstrip("/"),
        "cloudPushKey": (os.environ.get("CLOUD_PUSH_KEY") or os.environ.get("ADMIN_KEY") or "").strip(),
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
                "localKey": (s.get("localKey") or "").strip(),
                "lanIp": (s.get("lanIp") or "").strip(),
                "lanVersion": str(s.get("lanVersion") or "auto").strip(),
                "dpId": str(s.get("dpId") or "").strip(),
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
    has_cloud = bool(cfg["tuya"]["accessId"] and cfg["tuya"]["accessSecret"])
    has_lan = any(s["localKey"] for s in sensors)
    cfg["mock"] = os.environ.get("MOCK") == "1" or not (any_dev and (has_cloud or has_lan))
    return cfg


CFG = get_config()
TZ_MS = CFG["tzOffsetMin"] * 60_000
STATE_FILE = os.path.join(DATA_DIR, "state.json")
VAULT_FILE = os.path.join(DATA_DIR, "vault.enc")
_VAULT_MAGIC = b"SGVV1"
_VAULT_PEPPER = b"SGV-Temp-Vault-AES128GCM-2026::v1"
LOCK = threading.Lock()


def _vault_kdf(salt: bytes) -> bytes:
    secret = (os.environ.get("VAULT_PASS") or "").encode("utf-8") + _VAULT_PEPPER
    return hashlib.pbkdf2_hmac("sha256", secret, salt, 100_000, dklen=16)


def encrypt_vault_bytes(obj: dict) -> bytes:
    """以 PBKDF2-HMAC-SHA256 + AES-128-GCM 加密敏感金鑰（隨機 salt + 隨機 IV + GCM 完整性驗證碼）。"""
    salt = os.urandom(16)
    iv = os.urandom(12)
    key = _vault_kdf(salt)
    pt = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ct, tag = tuya_lan.aes_gcm_encrypt(key, iv, pt, aad=_VAULT_MAGIC + salt)
    return _VAULT_MAGIC + salt + iv + tag + ct


def decrypt_vault_bytes(blob: bytes) -> dict:
    if len(blob) < 5 + 16 + 12 + 16 or not blob.startswith(_VAULT_MAGIC):
        raise ValueError("無效的加密保險箱格式")
    salt = blob[5:21]
    iv = blob[21:33]
    tag = blob[33:49]
    ct = blob[49:]
    key = _vault_kdf(salt)
    pt = tuya_lan.aes_gcm_decrypt(key, iv, ct, tag, aad=_VAULT_MAGIC + salt)
    return json.loads(pt.decode("utf-8"))


def load_vault() -> dict:
    if os.path.exists(VAULT_FILE):
        try:
            with open(VAULT_FILE, "rb") as f:
                return decrypt_vault_bytes(f.read())
        except Exception:
            pass
    return {}


VAULT = load_vault()


def derive_ingest_key(admin_key: str) -> str:
    """從 ADMIN_KEY 單向派生唯寫推送金鑰（HMAC-SHA256），即使外洩也無法反推 ADMIN_KEY。"""
    if not admin_key:
        return ""
    return hmac.new(admin_key.encode("utf-8"), b"sgv-ingest-v1", hashlib.sha256).hexdigest()


def get_ingest_key() -> str:
    if VAULT.get("ingestKey"):
        return str(VAULT["ingestKey"]).strip()
    dedicated = (os.environ.get("INGEST_KEY") or os.environ.get("CLOUD_INGEST_KEY") or "").strip()
    if dedicated:
        return dedicated
    return derive_ingest_key(CFG.get("cloudPushKey") or "")


def sign_ingest_request(ingest_key: str, ts_str: str, raw_body: str) -> str:
    return hmac.new(ingest_key.encode("utf-8"), f"{ts_str}.{raw_body}".encode("utf-8"), hashlib.sha256).hexdigest()


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


STATE = load_state()
STATE.setdefault("sensors", {})
STATE.setdefault("linePresets", {})
STATE.setdefault("shoeCatalog", [])
STATE.setdefault("days", {})
STATE.setdefault("lanMeta", {})         # deviceId -> { localKey, lanIp, lanVersion, dpId, product }
STATE.setdefault("lanDiscovered", {})   # gwId -> { gwId, ip, version, productKey, seenAt }
STATE.setdefault("dualMode", CFG["dualMode"] if CFG["dualMode"] in ("auto", "cloud", "lan") else "auto")
STATE.setdefault("lastCloudOkAt", None)
STATE.setdefault("lastCloudError", None)
STATE.setdefault("lastLanOkAt", None)
STATE.setdefault("lastLanError", None)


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
    return 420 <= m <= 1110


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
    default_min = line["sensors"][0]["minTemp"] if line.get("sensors") else CFG["minTemp"]
    default_max = line["sensors"][0]["maxTemp"] if line.get("sensors") else CFG["maxTemp"]
    if not p:
        return {**line, "shoeName": "", "voiceName": "", "cardUid": "", "minTemp": default_min, "maxTemp": default_max, "soleMinTemp": None, "soleMaxTemp": None}
    min_t = float(p.get("minTemp") if p.get("minTemp") is not None else default_min)
    max_t = float(p.get("maxTemp") if p.get("maxTemp") is not None else default_max)
    return {
        **line,
        "shoeName": p.get("shoeName", ""),
        "voiceName": p.get("voiceName", ""),
        "cardUid": p.get("cardUid", ""),
        "minTemp": min_t,
        "maxTemp": max_t,
        "soleMinTemp": p.get("soleMinTemp"),
        "soleMaxTemp": p.get("soleMaxTemp"),
        "sensors": [{**s, "minTemp": min_t, "maxTemp": max_t} for s in line["sensors"]],
    }


def get_lan_info(sensor):
    """合併加密保險箱 (vault.enc)、devices.json、快取 lanMeta 與 UDP 自動掃描結果。"""
    dev_id = sensor["deviceId"]
    meta = STATE.get("lanMeta", {}).get(dev_id, {})
    disc = STATE.get("lanDiscovered", {}).get(dev_id, {})
    vault_keys = VAULT.get("lanKeys") or {}
    return {
        "localKey": vault_keys.get(dev_id) or sensor.get("localKey") or meta.get("localKey") or "",
        "lanIp": sensor.get("lanIp") or meta.get("lanIp") or disc.get("ip") or "",
        "lanVersion": (
            sensor.get("lanVersion")
            if sensor.get("lanVersion") and sensor.get("lanVersion") != "auto"
            else (meta.get("lanVersion") or disc.get("version") or "auto")
        ),
        "dpId": sensor.get("dpId") or meta.get("dpId") or "",
        "product": meta.get("product") or "",
        "discoveredIp": disc.get("ip") or "",
        "discoveredAt": disc.get("seenAt"),
    }


def mask_key(k: str) -> str:
    if not k:
        return ""
    if len(k) <= 6:
        return "***"
    return k[:3] + "********" + k[-3:]


# ============================================================================
# 第一軌：塗鴉雲端 OpenAPI (Python 標準庫實作)
# ============================================================================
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
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("success"):
        err = RuntimeError(f"Tuya API {data.get('code')}: {data.get('msg')}")
        err.code = data.get("code")
        raise err
    return data.get("result")


def tuya_authed(path_with_query, method="GET", body_obj=None):
    now_ms = int(time.time() * 1000)
    if not TUYA_TOKEN["token"] or now_ms >= TUYA_TOKEN["expiresAt"]:
        r = tuya_request("/v1.0/token?grant_type=1")
        TUYA_TOKEN["token"] = r["access_token"]
        TUYA_TOKEN["expiresAt"] = now_ms + (int(r.get("expire_time", 7200)) - 60) * 1000
    try:
        return tuya_request(path_with_query, TUYA_TOKEN["token"], method, body_obj)
    except RuntimeError as err:
        if getattr(err, "code", None) in (1010, 1011):
            TUYA_TOKEN["token"] = None
            r = tuya_request("/v1.0/token?grant_type=1")
            TUYA_TOKEN["token"] = r["access_token"]
            TUYA_TOKEN["expiresAt"] = now_ms + (int(r.get("expire_time", 7200)) - 60) * 1000
            return tuya_request(path_with_query, TUYA_TOKEN["token"], method, body_obj)
        raise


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


def sync_local_keys_from_cloud(force=False):
    """趁塗鴉雲端還活著時，自動拉取每台裝置的 16 碼 local_key 並備份到 data/state.json。"""
    if not (CFG["tuya"]["accessId"] and CFG["tuya"]["accessSecret"]):
        return {"ok": False, "error": "未設定塗鴉雲端金鑰 (.env)"}
    active = [s for s in CFG["sensors"] if s["deviceId"]]
    synced = []
    errors = []
    for s in active:
        dev_id = s["deviceId"]
        with LOCK:
            existing = get_lan_info(s)
        if existing["localKey"] and not force:
            synced.append({"id": s["id"], "deviceId": dev_id, "cached": True, "localKeyMasked": mask_key(existing["localKey"])})
            continue
        try:
            info = tuya_authed(f"/v1.0/devices/{urllib.parse.quote(dev_id)}") or {}
            lkey = (info.get("local_key") or "").strip()
            with LOCK:
                meta = STATE["lanMeta"].setdefault(dev_id, {})
                if lkey:
                    meta["localKey"] = lkey
                if info.get("product_name"):
                    meta["product"] = info["product_name"]
                meta["syncedAt"] = int(time.time() * 1000)
                save_state()
            synced.append({"id": s["id"], "deviceId": dev_id, "cached": False, "localKeyMasked": mask_key(lkey), "online": info.get("online")})
        except Exception as err:
            errors.append({"id": s["id"], "deviceId": dev_id, "error": str(err)})
    return {"ok": len(errors) == 0, "synced": synced, "errors": errors}


# ============================================================================
# 第二軌：廠內 Wi-Fi 自動掃描與直連 (UDP 6666/6667/7000 + TCP 6668)
# ============================================================================
def run_lan_scan(timeout_sec=3.5):
    found = tuya_lan.discover_devices(timeout_sec=timeout_sec)
    if found:
        with LOCK:
            for gid, info in found.items():
                STATE["lanDiscovered"][gid] = info
                meta = STATE["lanMeta"].setdefault(gid, {})
                if not meta.get("lanIp"):
                    meta["lanIp"] = info["ip"]
                if not meta.get("lanVersion") or meta.get("lanVersion") == "auto":
                    meta["lanVersion"] = info["version"]
            save_state()
    with LOCK:
        return dict(STATE["lanDiscovered"])


def lan_discovery_loop():
    """背景持續被動監聽廠內 Wi-Fi 的塗鴉廣播封包，自動更新每顆溫度計的內網 IP。"""
    while True:
        try:
            run_lan_scan(timeout_sec=4.0)
        except Exception:
            pass
        time.sleep(25)


def _record_point(sensor, st, day_obj, now, t, in_rec, val, source):
    if in_rec:
        prev = st.get("prev")
        raw_anom = None
        if prev and (t - prev["t"] <= GAP_MS):
            if prev["v"] - val >= sensor["threshold"]:
                raw_anom = "drop"
            elif val - prev["v"] >= sensor["threshold"]:
                raw_anom = "spike"
        code = eval_anomaly_code(t, val, raw_anom, sensor)
        rows = day_obj.setdefault(sensor["id"], [])
        row = [t, val, val, val, code]
        if rows and rows[-1][0] == t:
            rows[-1] = row
        else:
            rows.append(row)
        st["prev"] = {"t": t, "v": val}
    st["latest"] = {"t": now, "v": val}
    st["lastOkAt"] = now
    st["lastError"] = None
    st["source"] = source


def poll_once():
    now = int(time.time() * 1000)
    t = (now // MINUTE_MS) * MINUTE_MS
    in_rec = is_record_time(t)
    day_key = datetime.fromtimestamp(t / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

    with LOCK:
        mode = STATE.get("dualMode", "auto")
        lines = [apply_line_preset(l) for l in CFG["lines"]]
    active = [s for l in lines for s in l["sensors"] if s["deviceId"]]
    if not active or CFG["mock"]:
        return

    # 1) 廠內 Wi-Fi 直連優先 (auto / lan)：完全免費、零塗鴉雲端額度消耗，不再跟 Netlify 搶額度
    lan_results = {}
    cloud_needed = []
    if mode in ("auto", "lan"):
        for s in active:
            with LOCK:
                info = get_lan_info(s)
            if not info["lanIp"] or not info["localKey"]:
                miss = []
                if not info["localKey"]:
                    miss.append("尚未備份 localKey")
                if not info["lanIp"]:
                    miss.append("尚未掃描到廠內 IP (請確認電腦與溫度計在同一 Wi-Fi)")
                lan_results[s["id"]] = (None, " / ".join(miss), None)
                if mode == "auto":
                    cloud_needed.append(s)
                continue
            try:
                dps, used_ver = tuya_lan.query_device_dps(
                    info["lanIp"], s["deviceId"], info["localKey"], version=info["lanVersion"], timeout=4.0
                )
                dp_id, _, val = tuya_lan.pick_lan_temperature(dps, dp_id=info["dpId"], divisor=s["divisor"])
                lan_results[s["id"]] = (val, None, {"version": used_ver, "dpId": dp_id, "dps": dps})
            except Exception as err:
                lan_results[s["id"]] = (None, str(err), None)
                if mode == "auto":
                    cloud_needed.append(s)
    else:
        cloud_needed = list(active)

    # 2) 寫入廠內 Wi-Fi 成功項目，並背景推送給 Netlify 公開網頁（讓外網/手機也能看且零塗鴉額度）
    at_lan = int(time.time() * 1000)
    pushed_readings = []
    with LOCK:
        day_obj = STATE["days"].setdefault(day_key, {})
        any_lan_ok = False
        last_lan_err = None
        for s in active:
            if s["id"] not in lan_results:
                continue
            val, lerr, extra = lan_results[s["id"]]
            st = STATE["sensors"].setdefault(s["id"], {})
            if val is not None:
                any_lan_ok = True
                _record_point(s, st, day_obj, at_lan, t, in_rec, val, "lan")
                pushed_readings.append({"sensorId": s["id"], "t": t, "v": val, "at": at_lan})
                st["lanError"] = None
                st["cloudError"] = None
                if extra:
                    meta = STATE["lanMeta"].setdefault(s["deviceId"], {})
                    meta["lanVersion"] = extra["version"]
                    if not meta.get("dpId"):
                        meta["dpId"] = extra["dpId"]
            else:
                last_lan_err = lerr
                st["lanError"] = lerr
                if mode == "lan":
                    st["lastError"] = f"廠內：{lerr}"
                    st["source"] = "error"
        if any_lan_ok:
            STATE["lastLanOkAt"] = at_lan
            STATE["lastLanError"] = None
        elif last_lan_err:
            STATE["lastLanError"] = last_lan_err
        save_state()

    if pushed_readings and CFG.get("cloudSyncUrl") and get_ingest_key():
        threading.Thread(target=push_readings_to_cloud, args=(pushed_readings,), daemon=True).start()

    # 3) 塗鴉雲端備援：僅在「廠內直連失敗 (或強制 cloud)」且「07:00~19:00 作業時段內」才呼叫塗鴉 API
    if not cloud_needed or not in_rec:
        return
    if not (CFG["tuya"]["accessId"] and CFG["tuya"]["accessSecret"]):
        return

    cloud_map = {}
    cloud_err = None
    unique_ids = sorted({s["deviceId"] for s in cloud_needed})
    try:
        res = tuya_authed(f"/v1.0/devices/status?device_ids={','.join(unique_ids)}") or []
        if isinstance(res, list):
            for d in res:
                if isinstance(d, dict) and d.get("id"):
                    cloud_map[d["id"]] = d.get("status", [])
        for did in unique_ids:
            if did not in cloud_map:
                st_list = tuya_authed(f"/v1.0/devices/{urllib.parse.quote(did)}/status")
                if isinstance(st_list, list):
                    cloud_map[did] = st_list
        with LOCK:
            STATE["lastCloudOkAt"] = int(time.time() * 1000)
            STATE["lastCloudError"] = None
        need_keys = any(not get_lan_info(s)["localKey"] for s in cloud_needed)
        if need_keys:
            threading.Thread(target=sync_local_keys_from_cloud, args=(False,), daemon=True).start()
    except Exception as err:
        cloud_err = str(err)
        with LOCK:
            STATE["lastCloudError"] = cloud_err

    at_cloud = int(time.time() * 1000)
    with LOCK:
        day_obj = STATE["days"].setdefault(day_key, {})
        for s in cloud_needed:
            st = STATE["sensors"].setdefault(s["id"], {})
            if not cloud_err and s["deviceId"] in cloud_map:
                try:
                    val = pick_temperature(cloud_map[s["deviceId"]], s["tempCode"], s["divisor"])
                    _record_point(s, st, day_obj, at_cloud, t, in_rec, val, "cloud")
                    st["cloudError"] = None
                    continue
                except Exception as err:
                    st["cloudError"] = str(err)
            else:
                st["cloudError"] = cloud_err or "塗鴉未回傳此裝置"
            st["lastError"] = f"廠內：{st.get('lanError') or '未啟用'} ｜ 雲端：{st['cloudError']}"
            st["source"] = "error"
        save_state()


def has_today_gaps():
    """檢查今天 07:00~目前之間，已設定的感測點是否出現超過 1 分鐘的缺口。"""
    now = int(time.time() * 1000)
    today0 = local_day_start(now)
    start_ts = today0 + 7 * 3600_000
    end_ts = min(today0 + int(18.5 * 3600_000), ((now // MINUTE_MS) - 1) * MINUTE_MS)
    if end_ts <= start_ts:
        return False
    expected_mins = int((end_ts - start_ts) // MINUTE_MS)
    active = [s for s in CFG["sensors"] if s["deviceId"]]
    with LOCK:
        for s in active:
            seen = set()
            for day_rows in STATE.get("days", {}).values():
                for r in day_rows.get(s["id"], []):
                    if start_ts <= r[0] <= end_ts:
                        seen.add(r[0])
            if len(seen) < expected_mins - 1:
                return True
    return False


_SYNC_LOCK = threading.Lock()
_PUSH_LOCK = threading.Lock()
_LAST_BULK_PUSH_AT = 0.0


def push_readings_to_cloud(readings, force_backfill=False):
    """將廠內 Wi-Fi 讀取到的溫度以 HMAC-SHA256 簽章推送給 Netlify /api/ingest（傳輸不帶明文金鑰）。"""
    global _LAST_BULK_PUSH_AT
    base = CFG.get("cloudSyncUrl") or ""
    key = get_ingest_key()
    if not base or base == "0" or not key or CFG["mock"]:
        return False
    if not _PUSH_LOCK.acquire(blocking=False):
        return False
    try:
        now_s = time.time()
        now_ms = int(now_s * 1000)
        payload = {"readings": readings}
        # 啟動第一次推送或每隔 20 分鐘，順便把今日完整點位一起補推給 Netlify，確保曲線零缺口
        if force_backfill or (now_s - _LAST_BULK_PUSH_AT >= 1200.0):
            today0 = local_day_start(now_ms)
            since = today0 + 7 * 3600_000
            until = today0 + int(18.5 * 3600_000)
            pts_by_sensor = {}
            with LOCK:
                for s in CFG["sensors"]:
                    if not s["deviceId"]:
                        continue
                    sid = s["id"]
                    rows = []
                    for day_rows in STATE.get("days", {}).values():
                        for r in day_rows.get(sid, []):
                            if since <= r[0] <= until:
                                rows.append(r[:5])
                    if rows:
                        rows.sort(key=lambda x: x[0])
                        pts_by_sensor[sid] = rows
            if pts_by_sensor:
                payload["points"] = pts_by_sensor
        raw_body = json.dumps(payload, separators=(",", ":"))
        ts_str = str(int(time.time() * 1000))
        sig = sign_ingest_request(key, ts_str, raw_body)
        req = urllib.request.Request(
            f"{base}/api/ingest",
            data=raw_body.encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Ingest-Ts": ts_str,
                "X-Ingest-Sig": sig,
                "User-Agent": "SGV-Local-Bridge/2.0",
            },
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        if res.get("ok"):
            if "points" in payload:
                _LAST_BULK_PUSH_AT = now_s
            with LOCK:
                STATE["lastCloudPushAt"] = int(time.time() * 1000)
                STATE["lastCloudPushError"] = None
                save_state()
            return True
        err_msg = res.get("error") or "未知錯誤"
        with LOCK:
            STATE["lastCloudPushError"] = err_msg
            save_state()
        return False
    except Exception as err:
        with LOCK:
            STATE["lastCloudPushError"] = str(err)
            save_state()
        return False
    finally:
        _PUSH_LOCK.release()


def sync_gaps_from_cloud(days_back=2):
    """自動向 Netlify 雲端拉取缺失的分鐘點位並無縫補進 data/state.json (不覆蓋既有本機點位)。"""
    base = CFG.get("cloudSyncUrl") or ""
    if not base or base == "0" or CFG["mock"]:
        return 0
    if not _SYNC_LOCK.acquire(blocking=False):
        return 0
    added = 0
    try:
        tz_offset = datetime.fromtimestamp(time.time() + TZ_MS / 1000, tz=timezone.utc).date()
        for offset in range(days_back):
            ds = datetime.fromtimestamp(
                (datetime(tz_offset.year, tz_offset.month, tz_offset.day, tzinfo=timezone.utc).timestamp()) - offset * 86400,
                tz=timezone.utc,
            ).strftime("%Y-%m-%d")
            try:
                req = urllib.request.Request(f"{base}/api/readings?date={ds}", headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=12) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except Exception:
                continue
            with LOCK:
                for line in data.get("lines", []):
                    for s in line.get("sensors", []):
                        sid = s["id"]
                        pts = s.get("points") or []
                        if not pts:
                            continue
                        for p in pts:
                            utc_day = datetime.fromtimestamp(p[0] / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
                            bucket = STATE["days"].setdefault(utc_day, {})
                            rows = bucket.setdefault(sid, [])
                            by_t = {r[0]: r for r in rows}
                            if p[0] not in by_t:
                                by_t[p[0]] = [p[0], p[1], p[2], p[3], p[4]]
                                added += 1
                            bucket[sid] = sorted(by_t.values(), key=lambda x: x[0])
                if added:
                    STATE["lastBackfillAt"] = int(time.time() * 1000)
                    STATE["lastBackfillAdded"] = added
                    save_state()
    finally:
        _SYNC_LOCK.release()
    return added


def poll_loop():
    last_tick = time.time()
    last_sweep = 0.0
    while True:
        now_s = time.time()
        # 偵測電腦休眠剛喚醒 (距離上次取樣超過 110 秒) → 立即背景自動補洞！
        if now_s - last_tick > 110.0:
            threading.Thread(target=sync_gaps_from_cloud, args=(2,), daemon=True).start()
            last_sweep = now_s
        elif now_s - last_sweep >= 600.0 and has_today_gaps():
            # 每 10 分鐘自動巡檢一次：只要今日有任何缺點，自動從雲端補齊
            threading.Thread(target=sync_gaps_from_cloud, args=(1,), daemon=True).start()
            last_sweep = now_s
        last_tick = now_s

        try:
            poll_once()
        except Exception:
            pass
        # 對齊每分鐘整點後第 5 秒取樣，避免 sleep(60) 加上連線耗時累積飄移導致偶爾漏掉一整分鐘
        if CFG["pollSec"] == 60:
            now_s = time.time()
            wait = 60.0 - ((now_s - 5.0) % 60.0)
            if wait < 5.0:
                wait += 60.0
            time.sleep(wait)
        else:
            time.sleep(CFG["pollSec"])


def resolve_window(query, now):
    date_str = (query.get("date", [""])[0] or "").strip()
    if len(date_str) == 10 and date_str[4] == "-" and date_str[7] == "-":
        y, m, d = map(int, date_str.split("-"))
        day0 = int(datetime(y, m, d, tzinfo=timezone.utc).timestamp() * 1000) - TZ_MS
        return "date", date_str, day0 + 7 * 3600_000, day0 + int(18.5 * 3600_000), 11.5, 1
    rng = query.get("range", ["today"])[0] or "today"
    today0 = local_day_start(now)
    if rng == "today":
        return "today", "", today0 + 7 * 3600_000, today0 + int(18.5 * 3600_000), 11.5, 1
    if rng == "yesterday":
        y0 = today0 - DAY_MS
        return "yesterday", "", y0 + 7 * 3600_000, y0 + int(18.5 * 3600_000), 11.5, 1
    if rng == "week":
        dt = datetime.fromtimestamp((today0 + 12 * 3600_000) / 1000, tz=timezone.utc)
        dow = dt.weekday()
        mon0 = today0 - dow * DAY_MS
        return "week", "", mon0 + 7 * 3600_000, mon0 + 6 * DAY_MS + int(18.5 * 3600_000), 168, 5
    return "today", "", today0 + 7 * 3600_000, today0 + int(18.5 * 3600_000), 11.5, 1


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


def build_dual_summary():
    """組裝雙軌連線狀態摘要 (供 /api/dual 與 /api/readings 網頁顯示)。"""
    with LOCK:
        mode = STATE.get("dualMode", "auto")
        sensors_info = []
        active_sources = set()
        for line in CFG["lines"]:
            for s in line["sensors"]:
                if not s["deviceId"]:
                    continue
                st = STATE["sensors"].get(s["id"], {})
                info = get_lan_info(s)
                src = st.get("source") or ("mock" if CFG["mock"] else "init")
                active_sources.add(src)
                sensors_info.append({
                    "id": s["id"],
                    "lineName": line["name"],
                    "name": s["name"],
                    "deviceId": s["deviceId"],
                    "source": src,
                    "hasLocalKey": bool(info["localKey"]),
                    "localKeyMasked": mask_key(info["localKey"]),
                    "lanIp": info["lanIp"],
                    "lanVersion": info["lanVersion"],
                    "dpId": info["dpId"],
                    "cloudError": st.get("cloudError"),
                    "lanError": st.get("lanError"),
                    "lastOkAt": st.get("lastOkAt"),
                })
        if "lan" in active_sources and "cloud" in active_sources:
            active_track = "hybrid"
        elif "lan" in active_sources:
            active_track = "lan"
        elif "cloud" in active_sources:
            active_track = "cloud"
        elif mode == "lan":
            active_track = "lan_wait"
        else:
            active_track = "fallback"
        return {
            "enabled": True,
            "mode": mode,
            "activeTrack": active_track,
            "lastCloudOkAt": STATE.get("lastCloudOkAt"),
            "lastCloudError": STATE.get("lastCloudError"),
            "lastLanOkAt": STATE.get("lastLanOkAt"),
            "lastLanError": STATE.get("lastLanError"),
            "lastCloudPushAt": STATE.get("lastCloudPushAt"),
            "lastCloudPushError": STATE.get("lastCloudPushError"),
            "sensors": sensors_info,
            "discovered": list(STATE.get("lanDiscovered", {}).values()),
        }


def build_readings(query):
    now = int(time.time() * 1000)
    rng, date_str, since, until, hours, step_min = resolve_window(query, now)
    line_filter = (query.get("line", [""])[0] or "").strip()
    dual_summary = build_dual_summary()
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
                # 僅在全域示範模式 (MOCK=1 或完全沒設定任何裝置) 時才產生假資料；
                # 正式模式下，尚未填 Device ID 的 8 個感測點保持空值顯示「尚未設定裝置」。
                use_mock = CFG["mock"]
                if use_mock:
                    pts, mock_latest = gen_mock_points(s, since, until, now)
                    latest = st.get("latest") or mock_latest
                    stale = False
                else:
                    pts = all_rows
                    latest = st.get("latest") if s["deviceId"] else None
                    stale = bool(s["deviceId"]) and is_record_time(now) and (not st.get("lastOkAt") or now - st["lastOkAt"] > 360_000)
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
                    "source": st.get("source") or ("mock" if use_mock else "init"),
                    "latest": latest,
                    "lastAlarmAt": st.get("lastAlarmAt"),
                    "alarmCooldownMin": CFG["alarmCooldownMin"],
                    "points": pts,
                })
            out_lines.append({
                "id": line["id"],
                "name": line["name"],
                "shoeName": line.get("shoeName", ""),
                "voiceName": line.get("voiceName", ""),
                "cardUid": line.get("cardUid", ""),
                "minTemp": line.get("minTemp", CFG["minTemp"]),
                "maxTemp": line.get("maxTemp", CFG["maxTemp"]),
                "soleMinTemp": line.get("soleMinTemp"),
                "soleMaxTemp": line.get("soleMaxTemp"),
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
            "dualTrack": dual_summary,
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
            return self.send_json({"ok": True, "localServer": True, "dualTrack": build_dual_summary()})
        if parsed.path == "/api/dual":
            return self.handle_dual(query)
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
        if parsed.path == "/api/dual":
            return self.handle_dual(query)
        return self.send_json({"ok": True})

    def handle_dual(self, query):
        act = (query.get("action", [""])[0] or "").strip()
        if act == "setMode":
            mode = (query.get("mode", ["auto"])[0] or "auto").strip().lower()
            if mode not in ("auto", "cloud", "lan"):
                return self.send_json({"ok": False, "error": "mode 須為 auto / cloud / lan"}, 400)
            with LOCK:
                STATE["dualMode"] = mode
                save_state()
            poll_once()
            return self.send_json({"ok": True, "dualTrack": build_dual_summary()})

        if act == "scanLan":
            discovered = run_lan_scan(timeout_sec=3.5)
            poll_once()
            return self.send_json({"ok": True, "discovered": list(discovered.values()), "dualTrack": build_dual_summary()})

        if act == "syncKeys":
            res = sync_local_keys_from_cloud(force=True)
            return self.send_json({**res, "dualTrack": build_dual_summary()})

        if act == "setSensorLan":
            sid = (query.get("sensor", [""])[0] or "").strip()
            sensor = next((x for x in CFG["sensors"] if x["id"] == sid), None)
            if not sensor or not sensor["deviceId"]:
                return self.send_json({"ok": False, "error": "找不到指定感測點或尚未設定 Device ID"}, 400)
            dev_id = sensor["deviceId"]
            lan_ip = (query.get("lanIp", [""])[0] or "").strip()
            local_key = (query.get("localKey", [""])[0] or "").strip()
            lan_ver = (query.get("lanVersion", ["auto"])[0] or "auto").strip()
            dp_id = (query.get("dpId", [""])[0] or "").strip()
            with LOCK:
                meta = STATE["lanMeta"].setdefault(dev_id, {})
                if lan_ip:
                    meta["lanIp"] = lan_ip
                if local_key:
                    meta["localKey"] = local_key
                meta["lanVersion"] = lan_ver
                meta["dpId"] = dp_id
                save_state()
            poll_once()
            return self.send_json({"ok": True, "dualTrack": build_dual_summary()})

        return self.send_json({"ok": True, "dualTrack": build_dual_summary()})

    def handle_preset(self, query):
        act = (query.get("action", [""])[0] or "").strip()
        now = int(time.time() * 1000)
        with LOCK:
            if act == "saveShoe":
                sid = (query.get("id", [""])[0] or "").strip() or f"shoe_{now}"
                sname = (query.get("name", [""])[0] or "").strip()
                if not sname:
                    return self.send_json({"ok": False, "error": "請輸入鞋型名稱"}, 400)
                vname = (query.get("voiceName", [""])[0] or "").strip()
                min_t = float(query.get("minTemp", [CFG["minTemp"]])[0] or CFG["minTemp"])
                max_t = float(query.get("maxTemp", [CFG["maxTemp"]])[0] or CFG["maxTemp"])
                raw_smin = (query.get("soleMinTemp", [""])[0] or "").strip()
                raw_smax = (query.get("soleMaxTemp", [""])[0] or "").strip()
                smin_t = float(raw_smin) if raw_smin not in ("", "None", "null") else None
                smax_t = float(raw_smax) if raw_smax not in ("", "None", "null") else None
                cuid = (query.get("cardUid", [""])[0] or "").strip().upper()
                cat = STATE.setdefault("shoeCatalog", [])
                idx = next((i for i, x in enumerate(cat) if x.get("id") == sid or (cuid and x.get("cardUid") == cuid)), -1)
                item = {"id": cat[idx]["id"] if idx >= 0 else sid, "name": sname, "voiceName": vname, "minTemp": min_t, "maxTemp": max_t, "soleMinTemp": smin_t, "soleMaxTemp": smax_t, "cardUid": cuid}
                if idx >= 0:
                    cat[idx] = item
                else:
                    cat.append(item)
                save_state()
                return self.send_json({"ok": True, "shoeCatalog": cat, "linePresets": STATE.get("linePresets", {})})
            if act == "deleteShoe":
                sid = (query.get("id", [""])[0] or "").strip()
                STATE["shoeCatalog"] = [x for x in STATE.get("shoeCatalog", []) if x.get("id") != sid]
                save_state()
                return self.send_json({"ok": True, "shoeCatalog": STATE["shoeCatalog"], "linePresets": STATE.get("linePresets", {})})
            if act == "setLine":
                lid = (query.get("line", ["line2"])[0] or "line2").strip()
                sname = (query.get("shoeName", [""])[0] or "").strip()
                vname = (query.get("voiceName", [""])[0] or "").strip()
                min_t = float(query.get("minTemp", [CFG["minTemp"]])[0] or CFG["minTemp"])
                max_t = float(query.get("maxTemp", [CFG["maxTemp"]])[0] or CFG["maxTemp"])
                raw_smin = (query.get("soleMinTemp", [""])[0] or "").strip()
                raw_smax = (query.get("soleMaxTemp", [""])[0] or "").strip()
                smin_t = float(raw_smin) if raw_smin not in ("", "None", "null") else None
                smax_t = float(raw_smax) if raw_smax not in ("", "None", "null") else None
                cuid = (query.get("cardUid", [""])[0] or "").strip().upper()
                STATE["linePresets"][lid] = {
                    "shoeName": sname,
                    "voiceName": vname,
                    "minTemp": min_t,
                    "maxTemp": max_t,
                    "soleMinTemp": smin_t,
                    "soleMaxTemp": smax_t,
                    "cardUid": cuid,
                    "updatedAt": now,
                }
                if sname:
                    cat = STATE.setdefault("shoeCatalog", [])
                    idx = next((i for i, x in enumerate(cat) if x.get("name") == sname), -1)
                    item = {"id": f"shoe_{now}", "name": sname, "voiceName": vname, "minTemp": min_t, "maxTemp": max_t, "soleMinTemp": smin_t, "soleMaxTemp": smax_t, "cardUid": cuid}
                    if idx >= 0:
                        cat[idx] = item
                    else:
                        cat.append(item)
                save_state()
                return self.send_json({"ok": True, "preset": STATE["linePresets"][lid]})
        return self.send_json({"ok": True, "linePresets": STATE.get("linePresets", {})})


if __name__ == "__main__":
    threading.Thread(target=sync_gaps_from_cloud, args=(2,), daemon=True).start()
    threading.Thread(target=lan_discovery_loop, daemon=True).start()
    threading.Thread(target=poll_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", CFG["port"]), Handler)
    print(f"雙軌溫度監控已啟動：http://localhost:{CFG['port']}  (模式：{STATE['dualMode']}，廠內 Wi-Fi 每分鐘直連優先 → 自動同步公開網頁，零塗鴉額度)", flush=True)
    srv.serve_forever()
