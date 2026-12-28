// GET /api/probe?key=<ADMIN_KEY>[&source=tandd]  → 直接在瀏覽器檢查塗鴉或 T&D WebStorage 連線。
// 列出每台裝置回傳的所有資料點與換算後的溫度。需在 Netlify 設定 ADMIN_KEY 才能使用。
import { getConfig, TuyaClient, TandDClient, extractLatestFromResponse, pickTemperature, json } from '../lib/cloud.mjs';

export const config = { path: '/api/probe' };

export default async (req) => {
  const cfg = getConfig();
  if (!cfg.adminKey) return json({ error: '請先在 Netlify 環境變數設定 ADMIN_KEY' }, 403);
  const url = new URL(req.url);
  if (url.searchParams.get('key') !== cfg.adminKey) return json({ error: 'key 錯誤' }, 403);

  const source = (url.searchParams.get('source') || '').trim().toLowerCase();
  if (source === 'tandd') {
    const tandd = new TandDClient(cfg.tandd);
    const sensors = cfg.sensors.filter((x) => x.source === 'tandd' && x.serial);
    const out = {
      source: 'tandd',
      baseUrl: cfg.tandd.baseUrl,
      hasApiKey: !!cfg.tandd.apiKey,
      loginId: cfg.tandd.loginId || '',
      hasLoginPass: !!cfg.tandd.loginPass,
      configuredSensors: sensors.map((s) => ({ id: s.id, name: s.name, serial: s.serial, channel: s.channel })),
    };
    if (!tandd.isConfigured()) {
      return json({ ...out, error: '尚未在 Netlify 設定 TANDD_API_KEY / TANDD_LOGIN_ID / TANDD_LOGIN_PASS' }, 400);
    }
    const serials = [...new Set(sensors.map((s) => s.serial))];
    try {
      const devices = await tandd.getCurrent(serials);
      out.currentDevices = devices;
      out.latestBySerial = {};
      for (const ser of serials) {
        try {
          const ld = await tandd.getLatestData(ser);
          out.latestBySerial[ser] = {
            model: ld?.model,
            name: ld?.name,
            channel: ld?.channel,
            pointCount: Array.isArray(ld?.data) ? ld.data.length : 0,
            lastRow: Array.isArray(ld?.data) && ld.data.length ? ld.data[ld.data.length - 1] : null,
          };
        } catch (err) {
          out.latestBySerial[ser] = { error: err.message };
        }
      }
      const curMap = new Map(devices.map((d) => [String(d.serial), d]));
      out.parsedSensors = sensors.map((s) => {
        const cur = curMap.get(s.serial) || null;
        const ex = extractLatestFromResponse(null, cur, s.channel);
        return { id: s.id, name: s.name, serial: s.serial, channel: s.channel, latest: ex.latest, battery: ex.battery };
      });
      return json({ ok: true, ...out });
    } catch (err) {
      return json({ ok: false, ...out, error: err.message }, 502);
    }
  }

  const out = { baseUrl: cfg.tuya.baseUrl, hasAccessId: !!cfg.tuya.accessId, hasSecret: !!cfg.tuya.accessSecret, mock: cfg.mock };
  if (!cfg.tuya.accessId || !cfg.tuya.accessSecret) return json({ ...out, error: '未設定 TUYA_ACCESS_ID / TUYA_ACCESS_SECRET' }, 400);

  const tuya = new TuyaClient(cfg.tuya);
  try {
    await tuya.getToken();
    out.token = 'OK';
  } catch (err) {
    return json({ ...out, token: '失敗', error: err.message }, 502);
  }

  out.sensors = [];
  for (const s of cfg.sensors.filter((x) => x.deviceId)) {
    const row = { id: s.id, name: s.name, deviceId: s.deviceId };
    try {
      row.status = await tuya.getStatus(s.deviceId);
      row.temperature = pickTemperature(row.status, s.tempCode, s.divisor);
    } catch (err) {
      row.error = err.message;
    }
    try {
      const info = await tuya.authed(`/v1.0/devices/${encodeURIComponent(s.deviceId)}`);
      row.online = info.online;
      row.product = info.product_name;
      row.localKey = info.local_key || '';
      row.wanIp = info.ip || '';
    } catch (err) {
      row.infoError = err.message;
    }
    try {
      row.specifications = await tuya.getSpecifications(s.deviceId);
    } catch (err) {
      row.specError = err.message;
    }
    out.sensors.push(row);
  }
  try {
    const ids = out.sensors.map((x) => x.deviceId);
    if (ids.length) {
      await tuya.authed(`/v1.0/devices/status?device_ids=${ids.join(',')}`);
      out.batchEndpoint = '可用';
    }
  } catch (err) {
    out.batchEndpoint = `不可用（${err.message}），排程會自動逐台查詢`;
  }
  return json(out);
};
