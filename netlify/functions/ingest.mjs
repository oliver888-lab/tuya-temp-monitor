// POST /api/ingest
// 驗證方式：HMAC-SHA256 請求簽章 + ±5 分鐘時間戳防重放（傳輸過程不帶金鑰本體）
//   X-Ingest-Ts : 毫秒時間戳
//   X-Ingest-Sig: HMAC-SHA256(ingestKey, `${ts}.${rawBody}`) hex
// 其中 ingestKey = process.env.INGEST_KEY || HMAC-SHA256(ADMIN_KEY, "sgv-ingest-v1")（單向派生，無法反推 ADMIN_KEY）
import crypto from 'node:crypto';
import { getConfig, store, dayKey, readJson, toRow, finalize, evalAnomalyCode, applyLinePreset, isRecordTime, MINUTE, json } from '../lib/cloud.mjs';

export const config = { path: '/api/ingest' };

const REPLAY_WINDOW_MS = 15 * 60_000; // 容許工廠內網電腦系統時鐘 ±15 分鐘誤差

function deriveIngestKey(cfg) {
  const dedicated = (typeof Netlify !== 'undefined' ? Netlify.env.get('INGEST_KEY') : process.env.INGEST_KEY) || '';
  if (dedicated.trim()) return dedicated.trim();
  if (!cfg.adminKey) return '';
  return crypto.createHmac('sha256', cfg.adminKey).update('sgv-ingest-v1').digest('hex');
}

function safeEqualHex(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string' || a.length !== b.length || a.length === 0) return false;
  try {
    return crypto.timingSafeEqual(Buffer.from(a, 'hex'), Buffer.from(b, 'hex'));
  } catch (e) {
    return false;
  }
}

export default async (req) => {
  if (req.method !== 'POST') return json({ ok: false, error: 'Method Not Allowed' }, 405);

  const cfg = getConfig();
  const ingestKey = deriveIngestKey(cfg);
  if (!ingestKey) return json({ ok: false, error: '尚未於 Netlify 設定 ADMIN_KEY / INGEST_KEY' }, 403);

  const rawBody = await req.text();
  const tsHeader = (req.headers.get('x-ingest-ts') || '').trim();
  const sigHeader = (req.headers.get('x-ingest-sig') || '').trim().toLowerCase();

  const now = Date.now();
  const tsNum = Number(tsHeader);
  if (!Number.isFinite(tsNum) || Math.abs(now - tsNum) > REPLAY_WINDOW_MS) {
    return json({ ok: false, error: '請求時間戳無效或已過期' }, 403);
  }
  const expectedSig = crypto.createHmac('sha256', ingestKey).update(`${tsHeader}.${rawBody}`).digest('hex');
  if (!safeEqualHex(sigHeader, expectedSig)) {
    return json({ ok: false, error: 'HMAC 簽章驗證失敗' }, 403);
  }

  let body;
  try {
    body = JSON.parse(rawBody);
  } catch (err) {
    return json({ ok: false, error: 'JSON 格式錯誤' }, 400);
  }

  const s = store();
  const state = await readJson(s, 'state', {});
  state.sensors ||= {};

  const lines = cfg.lines.map((l) => applyLinePreset(l, state.linePresets));
  const sensorMap = new Map(lines.flatMap((l) => l.sensors).map((x) => [x.id, x]));

  const readings = Array.isArray(body.readings) ? body.readings : [];
  const bulkPoints = body.points && typeof body.points === 'object' ? body.points : {};

  // 嚴格 07:00~18:30 才記錄與寫入，非作業時段直接略過，零 Blob 寫入
  const hasBulkInWindow = Object.values(bulkPoints).some(
    (pts) => Array.isArray(pts) && pts.some((p) => Number.isFinite(Number(p?.[0])) && isRecordTime(Number(p[0])))
  );
  if (!isRecordTime(now) && !hasBulkInWindow) {
    return json({ ok: true, acceptedPoints: 0, updatedSensors: [], skipped: 'outside_record_window', serverTime: now });
  }

  // 收集需要更新的所有 UTC 日期鍵
  const dayKeys = new Set();
  for (const r of readings) {
    const ts = Number(r.t);
    if (Number.isFinite(ts) && isRecordTime(ts)) dayKeys.add(dayKey(ts));
  }
  for (const pts of Object.values(bulkPoints)) {
    if (!Array.isArray(pts)) continue;
    for (const p of pts) {
      const ts = Number(p?.[0]);
      if (Number.isFinite(ts) && isRecordTime(ts)) dayKeys.add(dayKey(ts));
    }
  }

  const keyList = [...dayKeys];
  const dayBlobs = {};
  if (keyList.length) {
    const loaded = await Promise.all(keyList.map((k) => readJson(s, k, {})));
    keyList.forEach((k, i) => { dayBlobs[k] = loaded[i] || {}; });
  }

  let acceptedPoints = 0;
  const updatedSensors = new Set();

  // 1) 合併批次補傳點位 (例如今日開機後的歷史點位)
  for (const [sid, pts] of Object.entries(bulkPoints)) {
    const sensor = sensorMap.get(sid);
    if (!sensor || !Array.isArray(pts) || !pts.length) continue;
    const byDay = new Map();
    for (const p of pts) {
      const ts = Math.floor(Number(p?.[0]) / MINUTE) * MINUTE;
      const v = Number(p?.[1]);
      if (!Number.isFinite(ts) || !Number.isFinite(v) || !isRecordTime(ts)) continue;
      const dk = dayKey(ts);
      if (!byDay.has(dk)) byDay.set(dk, []);
      const lo = Number.isFinite(Number(p?.[2])) ? Number(p[2]) : v;
      const hi = Number.isFinite(Number(p?.[3])) ? Number(p[3]) : v;
      const rawA = Number.isFinite(Number(p?.[4])) ? Number(p[4]) : 0;
      const code = evalAnomalyCode(ts, v, rawA, sensor);
      byDay.get(dk).push([ts, v, lo, hi, code, v]);
    }
    for (const [dk, incoming] of byDay.entries()) {
      const dayObj = (dayBlobs[dk] ||= {});
      const existing = dayObj[sid] || [];
      const merged = new Map(existing.map((row) => [row[0], row]));
      for (const row of incoming) {
        merged.set(row[0], row);
        acceptedPoints++;
      }
      dayObj[sid] = [...merged.values()].sort((a, b) => a[0] - b[0]);
    }
    updatedSensors.add(sid);
  }

  // 2) 寫入即時讀值（若發送端電腦時鐘偏慢/偏快，自動校正對齊 Netlify 伺服器標準時間）
  for (const r of readings) {
    const sid = String(r.sensorId || '');
    const sensor = sensorMap.get(sid);
    const v = Number(r.v);
    if (!sensor || !Number.isFinite(v)) continue;
    const rawAt = Number.isFinite(Number(r.at)) ? Number(r.at) : now;
    const at = Math.abs(now - rawAt) <= REPLAY_WINDOW_MS ? now : rawAt;
    const t = Math.floor(at / MINUTE) * MINUTE;
    const st = (state.sensors[sid] ||= {});

    if (isRecordTime(t)) {
      const dk = dayKey(t);
      const dayObj = (dayBlobs[dk] ||= {});
      if (!st.prev || st.prev.t !== t) st.base = st.prev || null;
      const p = finalize({ t, min: v, max: v, last: v, sum: v, n: 1 }, st.base, sensor.threshold);
      const code = evalAnomalyCode(t, p.v, p.anomaly, sensor);
      const rows = (dayObj[sid] ||= []);
      const idx = rows.findIndex((row) => row[0] === t);
      const row = toRow(p, code);
      if (idx >= 0) rows[idx] = row;
      else {
        rows.push(row);
        if (rows.length > 1 && rows[rows.length - 2][0] > t) rows.sort((a, b) => a[0] - b[0]);
      }
      st.prev = { t, v };
      acceptedPoints++;
    }

    st.latest = { t: at, v };
    st.lastOkAt = at;
    st.lastPushAt = now;
    st.lastError = null;
    updatedSensors.add(sid);
  }

  state.lastIngestAt = now;

  const saves = [s.setJSON('state', state)];
  for (const [dk, obj] of Object.entries(dayBlobs)) {
    saves.push(s.setJSON(dk, obj));
  }
  await Promise.all(saves);

  return json({
    ok: true,
    acceptedPoints,
    updatedSensors: [...updatedSensors],
    serverTime: now,
  });
};
