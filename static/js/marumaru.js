// Marumaru（marumaru-x.com）注音 / 中文：候选查找、歌词页缓存、按原文逐行匹配。
// 导入确认流程（importflow.js）与「给当前歌曲补充」共用；不依赖 DOM 与当前歌曲状态。
import { api } from './api.js';
import { normText } from './util.js';
import { rubyPlainText } from './analyzer.js';

const lyricCache = new Map();   // url → Promise<data>

/** 按歌手查找候选（后端按歌手列出站内歌曲，歌名匹配的排前面并带 match=true） */
export async function searchCandidates(title, artist) {
  if (!String(artist || '').trim()) return [];
  const res = await api.online.marumaruSearch(title || '', artist || '');
  return res.results || [];
}

/** 歌词页（带缓存）：{title, lines: [{ja: ruby HTML, zh}]} */
export function fetchLyric(url) {
  if (!lyricCache.has(url)) {
    const p = api.online.marumaruLyric(url).catch((e) => { lyricCache.delete(url); throw e; });
    lyricCache.set(url, p);
  }
  return lyricCache.get(url);
}

/** 歌词页 → 原文索引：normText(原文) → {ruby, text, zh} */
export function buildIndex(data) {
  const byText = new Map();
  for (const raw of data?.lines || []) {
    const text = rubyPlainText(raw.ja || '');
    const key = normText(text);
    if (key && !byText.has(key)) byText.set(key, { ruby: raw.ja || '', text, zh: String(raw.zh || '').trim() });
  }
  return byText;
}

/** 覆盖率：歌词里有多少行能在这个页面里找到（按原文），其中多少行能补上中文 */
export function coverage(lines, index) {
  let total = 0, hits = 0, zh = 0;
  for (const ln of lines || []) {
    const key = normText(ln.text);
    if (!key) continue;
    total++;
    const hit = index.get(key);
    if (!hit) continue;
    hits++;
    if (!ln.zh && hit.zh) zh++;
  }
  return { total, hits, zh, ratio: total ? hits / total : 0 };
}

/**
 * 把注音 / 中文补到「还没入库」的行上（返回新数组，不改原数组）：
 * 有注音的行写入 ruby（前端分析时用它覆盖 kuromoji 读音），没有中文的行补上 Marumaru 的中文。
 */
export function enrichLines(lines, index) {
  return (lines || []).map((ln) => {
    const hit = index?.get(normText(ln.text));
    if (!hit) return { ...ln };
    const out = { ...ln };
    if (hit.ruby) out.ruby = hit.ruby;
    if (!out.zh && hit.zh) out.zh = hit.zh;
    return out;
  });
}

/**
 * 自动选择（批量导入时用，不弹确认）：查找候选 → 取前几个歌名匹配的算覆盖率 → 覆盖率 ≥ minRatio 的最高者。
 * 返回 {item, data, index, cov} 或 null。
 */
export async function autoPick(lines, title, artist, { minRatio = 0.6, maxCheck = 3 } = {}) {
  let cands = [];
  try { cands = await searchCandidates(title, artist); } catch { return null; }
  const check = cands.filter(c => c.match).slice(0, maxCheck);
  let best = null;
  for (const item of check) {
    try {
      const data = await fetchLyric(item.url);
      const index = buildIndex(data);
      const cov = coverage(lines, index);
      if (!best || cov.ratio > best.cov.ratio) best = { item, data, index, cov };
    } catch { /* 这一页取不到就跳过 */ }
  }
  return best && best.cov.ratio >= minRatio ? best : null;
}
