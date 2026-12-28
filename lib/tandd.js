// T&D WebStorage Service Open API 客戶端（支援 TR-71nw / TR-7nw 等記錄器）
// API 文件：https://www.webstorage-service.com/docs/api/
// 所有請求採 POST + X-HTTP-Method-Override: GET + JSON Body（絕不於錯誤訊息中洩漏金鑰或密碼）
'use strict';

const MINUTE = 60_000;

function parseTandDValue(raw, unit) {
  if (raw === null || raw === undefined) return null;
  const s = String(raw).trim();
  if (!s || /^[A-Za-z]/.test(s)) return null; // 例如 E1 / E2 表示探頭未接或超量程
  const n = Number(s);
  if (!Number.isFinite(n)) return null;
  const u = String(unit || '').trim().toUpperCase();
  const c = u === 'F' ? ((n - 32) * 5) / 9 : n;
  return Math.round(c * 10) / 10;
}

function toMs(unixtime) {
  const n = Number(unixtime);
  if (!Number.isFinite(n) || n <= 0) return null;
  return n < 1e12 ? Math.round(n * 1000) : Math.round(n);
}

function pickChannelUnit(channels, channelNum) {
  if (!Array.isArray(channels) || !channels.length) return 'C';
  const byNum = channels.find((c) => Number(c?.num) === Number(channelNum));
  if (byNum && byNum.unit) return String(byNum.unit);
  const byIdx = channels[Number(channelNum) - 1];
  return byIdx && byIdx.unit ? String(byIdx.unit) : 'C';
}

function pickCurrentChannel(device, channelNum) {
  const channels = Array.isArray(device?.channel) ? device.channel : [];
  if (!channels.length) return null;
  // T&D /v1/devices/current 的 channel[].num 可能是 1-based (1, 2) 或 0-based (0, 1)
  const hasOneBased = channels.some((c) => Number(c?.num) === 1) && !channels.some((c) => Number(c?.num) === 0);
  const targetNum = hasOneBased ? Number(channelNum) : Number(channelNum) - 1;
  return channels.find((c) => Number(c?.num) === targetNum) || channels[Number(channelNum) - 1] || null;
}

function extractLatestFromResponse(latestResp, currentDevice, channelNum) {
  const chNum = Number(channelNum) || 1;
  const chKey = `ch${chNum}`;
  const unit = pickChannelUnit(latestResp?.channel || currentDevice?.channel, chNum);

  const byMin = new Map();
  let newestPoint = null;

  const rows = Array.isArray(latestResp?.data) ? latestResp.data : [];
  for (const row of rows) {
    const ts = toMs(row?.unixtime);
    if (!ts) continue;
    const v = parseTandDValue(row?.[chKey], unit);
    if (v === null) continue;
    const m = Math.floor(ts / MINUTE) * MINUTE;
    byMin.set(m, { t: m, rawT: ts, v });
    if (!newestPoint || ts >= newestPoint.t) newestPoint = { t: ts, v };
  }

  let currentReading = null;
  if (currentDevice) {
    const curTs = toMs(currentDevice.unixtime);
    const chObj = pickCurrentChannel(currentDevice, chNum);
    const curVal = chObj ? parseTandDValue(chObj.value, chObj.unit || unit) : null;
    if (curTs && curVal !== null) {
      currentReading = { t: curTs, v: curVal };
      const m = Math.floor(curTs / MINUTE) * MINUTE;
      if (!byMin.has(m) || curTs >= byMin.get(m).rawT) {
        byMin.set(m, { t: m, rawT: curTs, v: curVal });
      }
      if (!newestPoint || curTs >= newestPoint.t) newestPoint = currentReading;
    }
  }

  const points = [...byMin.values()]
    .sort((a, b) => a.t - b.t)
    .map(({ t, v }) => ({ t, v }));

  return {
    latest: newestPoint,
    points,
    battery: currentDevice?.battery ?? null,
    unit,
  };
}

class TandDClient {
  constructor({ apiKey, loginId, loginPass, baseUrl } = {}) {
    this.apiKey = String(apiKey || '').trim();
    this.loginId = String(loginId || '').trim();
    this.loginPass = String(loginPass || '').trim();
    this.baseUrl = String(baseUrl || 'https://api.webstorage-service.com').replace(/\/+$/, '');
  }

  isConfigured() {
    return Boolean(this.apiKey && this.loginId && this.loginPass);
  }

  async _post(path, extra = {}) {
    if (!this.isConfigured()) throw new Error('尚未設定 T&D WebStorage API 金鑰或唯讀帳號');
    const body = JSON.stringify({
      'api-key': this.apiKey,
      'login-id': this.loginId,
      'login-pass': this.loginPass,
      ...extra,
    });
    const res = await fetch(`${this.baseUrl}${path}`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-HTTP-Method-Override': 'GET',
      },
      body,
      signal: AbortSignal.timeout(12_000),
    });
    const text = await res.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      throw new Error(`T&D API 回應非 JSON (HTTP ${res.status})`);
    }
    if (!res.ok || data?.error) {
      const code = data?.error?.code ? `[${data.error.code}] ` : '';
      const msg = data?.error?.message || `HTTP ${res.status}`;
      throw new Error(`T&D API 失敗 ${code}${msg}`);
    }
    return data;
  }

  async getCurrent(serials = []) {
    const extra = {};
    const list = (serials || []).map((s) => String(s).trim()).filter(Boolean);
    if (list.length) extra['remote-serial'] = list;
    const data = await this._post('/v1/devices/current', extra);
    return Array.isArray(data?.devices) ? data.devices : [];
  }

  async getLatestData(serial) {
    const s = String(serial || '').trim();
    if (!s) throw new Error('缺少 T&D 裝置序號');
    return this._post('/v1/devices/latest-data', { 'remote-serial': s });
  }
}

module.exports = {
  TandDClient,
  parseTandDValue,
  extractLatestFromResponse,
};
