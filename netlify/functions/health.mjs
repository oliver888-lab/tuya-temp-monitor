// GET /api/health  → 各感測點最近一次取樣是否成功
import { getConfig, store, readJson, isSensorConfigured, json } from '../lib/cloud.mjs';

export const config = { path: '/api/health' };

export default async () => {
  const cfg = getConfig();
  const active = cfg.sensors.filter((s) => cfg.mock || isSensorConfigured(s));
  if (cfg.mock) return json({ ok: true, mock: true, sensors: cfg.sensors.length, active: active.length, failing: [] });
  const state = await readJson(store(), 'state', { sensors: {} });
  const now = Date.now();
  const failing = active
    .filter((s) => {
      const st = (state.sensors || {})[s.id] || {};
      const limit = s.source === 'tandd' ? 16 * 60_000 : 360_000;
      return st.lastError || !st.lastOkAt || now - st.lastOkAt > limit;
    })
    .map((s) => ({ id: s.id, error: ((state.sensors || {})[s.id] || {}).lastError || '尚無成功取樣' }));
  return json({ ok: !failing.length, mock: false, sensors: cfg.sensors.length, active: active.length, failing }, failing.length ? 503 : 200);
};
