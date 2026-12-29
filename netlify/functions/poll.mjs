// 排程函式：嚴格僅於越南時間 07:00~18:30 每分鐘更新一次（UTC 00:00~11:59 喚醒，18:31 起立即結束；19:00~06:59 零喚醒）。
// 塗鴉感測點由廠內電腦每分鐘推送 /api/ingest（零塗鴉額度）；
// T&D TR-71nw 透過 T&D WebStorage Service Open API 每分鐘抓取即時溫度與自動補點。
// 警示時段內判斷上下限 (預設 45~55°C 或該線鞋型設定) 與驟變；自動警報預設停用。
import { getConfig, store, dayKey, readJson, toRow, finalize, evalAnomalyCode, applyLinePreset, isRecordTime, TuyaClient, TandDClient, extractLatestFromResponse, pickTemperature, pulseDeviceAlarm, MINUTE } from '../lib/cloud.mjs';

export const config = { schedule: '* 0-11 * * *' };

const DAY = 86_400_000;

export default async () => {
  const cfg = getConfig();
  if (cfg.mock) return; // 示範模式：資料由 readings 即時產生，不需取樣

  const now = Date.now();
  const t = Math.floor(now / MINUTE) * MINUTE;
  const inRecordWindow = isRecordTime(t);
  if (!inRecordWindow) return; // 嚴格僅 07:00~18:30 執行，其餘時間直接停止，零 API 呼叫、零寫入
  const cooldownMs = cfg.alarmCooldownMin * 60_000;

  const s = store();
  const state = await readJson(s, 'state', {});
  state.sensors ||= {};

  const lines = cfg.lines.map((l) => applyLinePreset(l, state.linePresets));
  const allSensors = lines.flatMap((l) => l.sensors);
  const tuyaActive = allSensors.filter((x) => x.deviceId);
  const tanddActive = allSensors.filter((x) => x.source === 'tandd' && x.serial);

  // 若廠內本地伺服器最近 4 分鐘內已透過 /api/ingest 推送該塗鴉感測點，直接略過塗鴉雲端呼叫（0 額度消耗）
  const PUSH_FRESH_MS = 240_000;
  const needTuya = (cfg.tuya.accessId && cfg.tuya.accessSecret)
    ? tuyaActive.filter((x) => {
        const st = state.sensors[x.id];
        return !(st && st.lastPushAt && now - st.lastPushAt < PUSH_FRESH_MS);
      })
    : [];

  const tandd = new TandDClient(cfg.tandd);
  const needTandD = tandd.isConfigured() ? tanddActive : [];

  if (!needTuya.length && !needTandD.length) return;

  const key = dayKey(t);
  const day = await readJson(s, key, {});
  const at = Date.now();
  const toAlarm = [];

  // ---- 1) 塗鴉雲端備援取樣 ----
  if (needTuya.length) {
    const tuya = new TuyaClient(cfg.tuya);
    tuya.token = state.token || null; // 沿用上次的 token，省下每分鐘一次的 token 呼叫
    tuya.tokenExpiresAt = state.tokenExpiresAt || 0;

    let statuses = null;
    let batchError = null;
    try {
      statuses = await tuya.getStatusMany([...new Set(needTuya.map((x) => x.deviceId))]);
    } catch (err) {
      batchError = err.message;
    }

    for (const sensor of needTuya) {
      const st = (state.sensors[sensor.id] ||= {});
      try {
        if (batchError) throw new Error(batchError);
        const status = statuses.get(sensor.deviceId);
        if (status instanceof Error) throw status;
        const value = pickTemperature(status, sensor.tempCode, sensor.divisor).value;
        // 同一分鐘被觸發兩次時，用這一分鐘之前的基準比較，並覆蓋同一點
        if (!st.prev || st.prev.t !== t) st.base = st.prev || null;
        const p = finalize({ t, min: value, max: value, last: value, sum: value, n: 1 }, st.base, sensor.threshold);
        const code = evalAnomalyCode(t, p.v, p.anomaly, sensor);
        const rows = (day[sensor.id] ||= []);
        if (rows.length && rows[rows.length - 1][0] === t) rows[rows.length - 1] = toRow(p, code);
        else rows.push(toRow(p, code));
        st.prev = { t, v: value };

        // 自動警報預設已停用 (cfg.alarmEnabled 需設為 ALARM_ENABLED=1 才會自動觸發)；
        // 且若該感測點已被手動靜音 (st.muted)，不再自動觸發警報。
        if (cfg.alarmEnabled && !st.muted && (code === 3 || code === 4)) {
          if (!st.lastAlarmAt || at - st.lastAlarmAt >= cooldownMs) {
            st.lastAlarmAt = at;
            st.lastAlarmCode = code;
            toAlarm.push({ sensor, value });
          }
        }
        st.latest = { t: at, v: value };
        st.lastOkAt = at;
        st.lastError = null;
      } catch (err) {
        if (st.lastError !== err.message) console.error(`${sensor.id} 取樣失敗：${err.message}`);
        st.lastError = err.message;
      }
    }

    // 對需要響鈴的感測器發送「響 3 聲 (3.5 秒) → 自動消音」指令
    if (toAlarm.length) {
      await Promise.allSettled(
        toAlarm.map(async ({ sensor, value }) => {
          const log = await pulseDeviceAlarm(tuya, sensor.deviceId, value, sensor.divisor, cfg.alarmPulseMs);
          state.sensors[sensor.id].lastAlarmLog = log;
        })
      );
    }

    state.token = tuya.token;
    state.tokenExpiresAt = tuya.tokenExpiresAt;
  }

  // ---- 2) T&D WebStorage Service (TR-71nw) 雲端取樣與補點 ----
  if (needTandD.length) {
    const serials = [...new Set(needTandD.map((x) => x.serial))];
    const curBySerial = new Map();
    const latestBySerial = new Map();
    let curErr = null;
    try {
      const devices = await tandd.getCurrent(serials);
      for (const d of devices) {
        if (d?.serial) curBySerial.set(String(d.serial), d);
      }
    } catch (err) {
      curErr = err.message;
    }

    await Promise.all(
      serials.map(async (serial) => {
        try {
          latestBySerial.set(serial, await tandd.getLatestData(serial));
        } catch (err) {
          latestBySerial.set(serial, new Error(err.message));
        }
      })
    );

    for (const sensor of needTandD) {
      const st = (state.sensors[sensor.id] ||= {});
      try {
        const curDev = curBySerial.get(sensor.serial) || null;
        const rawLatest = latestBySerial.get(sensor.serial);
        const latestResp = rawLatest instanceof Error ? null : rawLatest;
        if (!curDev && !latestResp) {
          throw new Error((rawLatest instanceof Error ? rawLatest.message : null) || curErr || 'T&D 查詢無回應');
        }
        const extracted = extractLatestFromResponse(latestResp, curDev, sensor.channel);
        if (!extracted.latest) {
          st.lastError = '尚無 T&D 上傳資料或探頭未接';
          continue;
        }

        // 合併今日記錄時段 (07:00~18:30) 的所有點位，並重算相鄰驟變與上下限異常碼
        const todayPts = extracted.points.filter((pt) => dayKey(pt.t) === key && isRecordTime(pt.t));
        if (todayPts.length) {
          const existing = day[sensor.id] || [];
          const byMin = new Map(existing.map((row) => [row[0], row]));
          for (const pt of todayPts) {
            byMin.set(pt.t, [pt.t, pt.v, pt.v, pt.v, 0, pt.v]);
          }
          const sorted = [...byMin.values()].sort((a, b) => a[0] - b[0]);
          const recomputed = [];
          let prev = null;
          for (const row of sorted) {
            const v = row[1];
            const p = finalize({ t: row[0], min: row[2], max: row[3], last: row[5] ?? v, sum: v, n: 1 }, prev, sensor.threshold);
            const code = evalAnomalyCode(row[0], p.v, p.anomaly, sensor);
            recomputed.push(toRow(p, code));
            prev = { t: row[0], v };
          }
          day[sensor.id] = recomputed;
          st.prev = prev;
        }

        st.latest = extracted.latest;
        st.lastOkAt = extracted.latest.t; // 以記錄器實際上傳時間判斷是否斷線，避免設備離線還誤顯正常
        st.lastFetchAt = at;
        if (extracted.battery !== null) st.battery = extracted.battery;
        st.lastError = null;
      } catch (err) {
        if (st.lastError !== err.message) console.error(`${sensor.id} T&D 取樣失敗：${err.message}`);
        st.lastError = err.message;
      }
    }
  }

  // 每天清一次超過保留天數的資料
  const today = key.slice(4);
  if (state.lastCleanupDay !== today) {
    const cutoff = 'day/' + new Date(now - cfg.retainDays * DAY).toISOString().slice(0, 10);
    const { blobs } = await s.list({ prefix: 'day/' });
    await Promise.all(blobs.filter((b) => b.key < cutoff).map((b) => s.delete(b.key)));
    state.lastCleanupDay = today;
  }

  const saves = [s.setJSON('state', state)];
  if (inRecordWindow) saves.push(s.setJSON(key, day));
  await Promise.all(saves);
};
