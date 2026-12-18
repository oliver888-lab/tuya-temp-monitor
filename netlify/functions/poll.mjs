// 排程函式：每分鐘檢查一次（嚴格僅在 07:00 ~ 19:00 執行，非作業時段零呼叫；
// 且只要廠內本地伺服器有透過 /api/ingest 推送每分鐘數據，直接略過塗鴉雲端查詢，0 額度消耗）。
// 警示時段內判斷上下限 (預設 45~55°C 或該線鞋型設定) 與驟變；自動警報預設停用。
import { getConfig, store, dayKey, readJson, toRow, finalize, evalAnomalyCode, applyLinePreset, isRecordTime, TuyaClient, pickTemperature, pulseDeviceAlarm, MINUTE } from '../lib/cloud.mjs';

export const config = { schedule: '* * * * *' };

const DAY = 86_400_000;

export default async () => {
  const cfg = getConfig();
  if (cfg.mock) return; // 示範模式：資料由 readings 即時產生，不需取樣

  const now = Date.now();
  const t = Math.floor(now / MINUTE) * MINUTE;
  const inRecordWindow = isRecordTime(t);
  if (!inRecordWindow) return; // 19:00~07:00 非作業時段直接結束，絕不呼叫塗鴉 API
  const cooldownMs = cfg.alarmCooldownMin * 60_000;

  const s = store();
  const state = await readJson(s, 'state', {});
  state.sensors ||= {};

  const lines = cfg.lines.map((l) => applyLinePreset(l, state.linePresets));
  const active = lines.flatMap((l) => l.sensors).filter((x) => x.deviceId);

  // 若廠內本地伺服器 (local_server.py) 最近 4 分鐘內已透過 /api/ingest 推送該感測點，直接略過塗鴉雲端呼叫（0 額度消耗）
  const PUSH_FRESH_MS = 240_000;
  const needCloud = active.filter((x) => {
    const st = state.sensors[x.id];
    return !(st && st.lastPushAt && now - st.lastPushAt < PUSH_FRESH_MS);
  });
  if (!needCloud.length) return;

  const tuya = new TuyaClient(cfg.tuya);
  tuya.token = state.token || null; // 沿用上次的 token，省下每分鐘一次的 token 呼叫
  tuya.tokenExpiresAt = state.tokenExpiresAt || 0;

  let statuses = null;
  let batchError = null;
  try {
    statuses = await tuya.getStatusMany([...new Set(needCloud.map((x) => x.deviceId))]);
  } catch (err) {
    batchError = err.message;
  }

  const key = dayKey(t);
  const day = inRecordWindow ? await readJson(s, key, {}) : null;
  const at = Date.now();
  const toAlarm = [];
  for (const sensor of needCloud) {
    const st = (state.sensors[sensor.id] ||= {});
    try {
      if (batchError) throw new Error(batchError);
      const status = statuses.get(sensor.deviceId);
      if (status instanceof Error) throw status;
      const value = pickTemperature(status, sensor.tempCode, sensor.divisor).value;
      if (inRecordWindow) {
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
