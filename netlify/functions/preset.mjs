// GET / POST /api/preset
// 用途 1 (網頁設定每條產線的目前鞋型與溫度上下限，或新增鞋型配方)：
//   /api/preset?action=setLine&line=line2&shoeName=Nike-001&minTemp=48&maxTemp=56&cardUid=8A3F91C2
//   /api/preset?action=saveShoe&id=s1&name=Nike-001&minTemp=48&maxTemp=56&cardUid=8A3F91C2
//   /api/preset?action=deleteShoe&id=s1
// 用途 2 (榮士 IC-19FT-HTTP Wi-Fi 讀卡機刷卡自動切換鞋型)：
//   讀卡機可設定目標網址為 /api/preset?line=line2 (或讀卡機傳來的 info/card/uid/serial 參數)
//   刷卡時自動比對 shoeCatalog 中的 cardUid，切換該產線的鞋型與標準溫度，並回傳榮士 TTS 中文語音指令！
import { getConfig, store, readJson, json } from '../lib/cloud.mjs';

export const config = { path: '/api/preset' };

export default async (req) => {
  const cfg = getConfig();
  const url = new URL(req.url);
  let params = Object.fromEntries(url.searchParams.entries());
  if (req.method === 'POST') {
    try {
      const ct = req.headers.get('content-type') || '';
      if (ct.includes('application/json')) {
        params = { ...params, ...(await req.json()) };
      } else {
        const text = await req.text();
        for (const [k, v] of new URLSearchParams(text)) params[k] = v;
      }
    } catch (e) { /* ignore parse errors */ }
  }

  const s = store();
  const state = cfg.mock ? { linePresets: {}, shoeCatalog: [] } : await readJson(s, 'state', { sensors: {}, linePresets: {}, shoeCatalog: [] });
  state.linePresets ||= {};
  state.shoeCatalog ||= [];
  const now = Date.now();

  const action = params.action || '';
  const infoSeq = String(params.info || '0');
  // 讀卡機心跳包（無刷卡號）直接回 200，不覆蓋最後刷卡紀錄
  if (params.heartbeattype && !params.card && !params.uid && !params.cardno && !params.cardUid) {
    return json({ ok: true, heartbeat: true, info: infoSeq });
  }
  // 若帶有讀卡機常見卡號欄位 (card / uid / cardno / cardUid)，視為 RFID 刷卡事件
  const rawCard = (params.card || params.uid || params.cardno || params.cardUid || '').trim().toUpperCase();

  const optNum = (v) => (v !== undefined && v !== null && String(v).trim() !== '' && Number.isFinite(Number(v)) ? Number(v) : null);
  // 常見繁體→簡體轉換，確保榮士硬體 GB2312/GBK TTS 晶片發音清晰不漏字
  const T2S = { '勞': '劳', '爾': '尔', '雲': '云', '氣': '气', '墊': '垫', '線': '线', '層': '层', '區': '区', '溫': '温', '體': '体', '標準': '标准', '號': '号', '設': '设', '網': '网', '頁': '页', '綁': '绑', '點': '点', '飛': '飞', '馬': '马', '龍': '龙', '風': '风', '電': '电', '藍': '蓝', '紅': '红', '綠': '绿', '黃': '黄', '銀': '银', '鐵': '铁', '鋼': '钢', '極': '极', '輕': '轻', '運': '运', '動': '动', '跑': '跑', '衛': '卫', '國': '国', '際': '际', '雙': '双', '單': '单', '號': '号', '達': '达', '亞': '亚', '歐': '欧', '華': '华', '麗': '丽', '寶': '宝', '貝': '贝', '邁': '迈', '凱': '凯', '萊': '莱', '傑': '杰', '羅': '罗', '蘭': '兰', '維': '维', '諾': '诺', '瑪': '玛', '薩': '萨', '蘇': '苏', '盧': '卢', '倫': '伦', '頓': '顿', '聖': '圣', '喬': '乔', '麥': '麦', '樂': '乐', '奧': '奥', '愛': '爱', '優': '优', '勝': '胜', '銳': '锐', '勁': '劲', '戰': '战', '神': '神', '鷹': '鹰', '獵': '猎', '豹': '豹', '虎': '虎', '獅': '狮', '鯨': '鲸', '鯊': '鲨', '翼': '翼', '網': '网', '織': '织', '針': '针', '編': '编', '膠': '胶', '壓': '压', '彈': '弹', '緩': '缓', '震': '震', '護': '护', '穩': '稳' };
  const toSimpleTts = (str) => String(str || '').replace(/[\u4e00-\u9fff]/g, (ch) => T2S[ch] || ch);

  if (action === 'saveShoe') {
    const id = (params.id || '').trim() || ('shoe_' + now.toString(36));
    const name = (params.name || '').trim();
    if (!name) return json({ ok: false, error: '請輸入鞋型名稱' }, 400);
    const voiceName = (params.voiceName || '').trim();
    const minTemp = optNum(params.minTemp) ?? cfg.minTemp;
    const maxTemp = optNum(params.maxTemp) ?? cfg.maxTemp;
    const soleMinTemp = optNum(params.soleMinTemp);
    const soleMaxTemp = optNum(params.soleMaxTemp);
    const item = { id, name, voiceName, minTemp, maxTemp, soleMinTemp, soleMaxTemp, cardUid: rawCard };
    const idx = state.shoeCatalog.findIndex((x) => x.id === id || (rawCard && x.cardUid && x.cardUid.toUpperCase() === rawCard));
    const prevItem = idx >= 0 ? state.shoeCatalog[idx] : null;
    if (idx >= 0) state.shoeCatalog[idx] = { ...item, id: state.shoeCatalog[idx].id };
    else state.shoeCatalog.push(item);
    // 若某條產線目前正套用這張卡／這個鞋型，同步更新其顯示與標準溫度
    for (const [lid, lp] of Object.entries(state.linePresets)) {
      if (!lp) continue;
      const sameCard = rawCard && lp.cardUid && lp.cardUid.toUpperCase() === rawCard;
      const samePrev = prevItem && ((prevItem.cardUid && lp.cardUid === prevItem.cardUid) || (prevItem.name && lp.shoeName === prevItem.name));
      if (sameCard || samePrev) {
        state.linePresets[lid] = { shoeName: name, voiceName, minTemp, maxTemp, soleMinTemp, soleMaxTemp, cardUid: rawCard, updatedAt: now };
      }
    }
    if (!cfg.mock) await s.setJSON('state', state);
    return json({ ok: true, shoeCatalog: state.shoeCatalog, linePresets: state.linePresets });
  }

  if (action === 'deleteShoe') {
    state.shoeCatalog = state.shoeCatalog.filter((x) => x.id !== params.id);
    if (!cfg.mock) await s.setJSON('state', state);
    return json({ ok: true, shoeCatalog: state.shoeCatalog, linePresets: state.linePresets });
  }

  if (action === 'setLine') {
    const lineId = params.line || 'line2';
    const shoeName = (params.shoeName || '').trim();
    const voiceName = (params.voiceName || '').trim();
    const minTemp = optNum(params.minTemp) ?? cfg.minTemp;
    const maxTemp = optNum(params.maxTemp) ?? cfg.maxTemp;
    const soleMinTemp = optNum(params.soleMinTemp);
    const soleMaxTemp = optNum(params.soleMaxTemp);
    state.linePresets[lineId] = { shoeName, voiceName, minTemp, maxTemp, soleMinTemp, soleMaxTemp, cardUid: rawCard, updatedAt: now };
    // 若有填鞋型名稱，順便同步到常用鞋型清單，方便下次下拉直接選
    if (shoeName) {
      const idx = state.shoeCatalog.findIndex((x) => x.name === shoeName || (rawCard && x.cardUid === rawCard));
      const item = {
        id: idx >= 0 ? state.shoeCatalog[idx].id : 'shoe_' + now.toString(36),
        name: shoeName,
        voiceName,
        minTemp,
        maxTemp,
        soleMinTemp,
        soleMaxTemp,
        cardUid: rawCard || (idx >= 0 ? state.shoeCatalog[idx].cardUid : ''),
      };
      if (idx >= 0) state.shoeCatalog[idx] = item;
      else state.shoeCatalog.push(item);
    }
    if (!cfg.mock) await s.setJSON('state', state);
    return json({ ok: true, lineId, preset: state.linePresets[lineId], shoeCatalog: state.shoeCatalog });
  }

  // RFID 讀卡機自動刷卡觸發 (預設綁定 A2 線 = line2，未來多台可在網址帶 ?line=line1 / line3)
  if (rawCard) {
    const lineId = params.line || 'line2';
    const lineObj = cfg.lines.find((l) => l.id === lineId) || { id: lineId, name: lineId };
    const matched = state.shoeCatalog.find((x) => (x.cardUid || '').toUpperCase() === rawCard);
    state.lastRfid = { cardUid: rawCard, lineId, at: now, matchedShoe: matched ? matched.name : null };
    const cardTail = rawCard.slice(-4);
    let ttsText;
    let beepType = '1'; // 1 = 短嘀兩聲 (成功)
    if (matched) {
      const soleMin = optNum(matched.soleMinTemp);
      const soleMax = optNum(matched.soleMaxTemp);
      state.linePresets[lineId] = {
        shoeName: matched.name,
        voiceName: matched.voiceName || '',
        minTemp: matched.minTemp,
        maxTemp: matched.maxTemp,
        soleMinTemp: soleMin,
        soleMaxTemp: soleMax,
        cardUid: rawCard,
        updatedAt: now,
      };
      // 使用簡體中文＋[n1]/[n0] 逐位讀卡號標記，若有設「語音念法」則優先唸語音念法（避免英文逐字母拼讀）
      const speakLine = toSimpleTts(lineObj.name);
      const speakShoe = toSimpleTts((matched.voiceName || '').trim() || matched.name);
      const solePart = soleMin != null && soleMax != null ? `，大底温度${soleMin}到${soleMax}度` : '';
      ttsText = `${speakLine}，刷入鞋型温控卡[n1]${cardTail}[n0]，鞋型${speakShoe}${solePart}，烘箱设定温度${matched.minTemp}到${matched.maxTemp}度`;
    } else {
      beepType = '0'; // 0 = 短嘀一聲 (新卡待綁定)
      ttsText = `收到新卡号[n1]${cardTail}[n0]，请在网页绑定鞋型`;
    }
    if (!cfg.mock) await s.setJSON('state', state);
    if (params.format === 'json') {
      return json({ ok: true, info: infoSeq, cardUid: rawCard, lineId, matched: matched || null, beeptype: beepType, tts: ttsText });
    }
    // 同時相容一般文字與榮士 HTTP 讀卡機回傳格式
    return new Response(
      `Strings=${ttsText}&tts=${ttsText}&json=` + JSON.stringify({ ok: true, info: infoSeq, cardUid: rawCard, lineId, matched: matched || null, beeptype: beepType, tts: ttsText }),
      { status: 200, headers: { 'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store' } }
    );
  }

  return json({ ok: true, linePresets: state.linePresets, shoeCatalog: state.shoeCatalog, lastRfid: state.lastRfid || null });
};
