// 导入确认（标准流程）：
//   ① 歌词：本地导入 / 联网搜索下载 / 绑定到当前歌曲 —— 调用方准备好「草稿」（还没入库）；
//   ② 注音 / 中文：按歌手在 Marumaru 查找，把歌名匹配的候选逐个取来算「覆盖率」（歌词里有多少行原文能对上），
//      默认选覆盖率最高的；可以换候选、粘贴歌曲页链接，或不使用；
//   ③ 确认：预览补充后的歌词（注音、中文及其来源），确认后才真正入库 / 绑定。
// 同一个对话框也用于给已有歌曲补充（mode: 'existing'，菜单「Marumaru 补充注音 / 中文」）。
import { $, h, escapeHTML, toast, fmtTime, normText as normKey } from './util.js';   // normKey 与 marumaru.js 的匹配规则一致
import { state } from './state.js';
import { parseRubyHTML, detectSongLang } from './analyzer.js';
import { searchCandidates, fetchLyric, buildIndex, coverage, enrichLines } from './marumaru.js';
import { applyMarumaruData } from './song.js';

const AUTO_SELECT_RATIO = 0.3;   // 覆盖率低于这个就不默认选（多半是同名的另一首或另一个版本）
const AUTO_CHECK = 4;            // 自动取来算覆盖率的候选数（只取歌名匹配的）

const S = {
  draft: null,
  resolve: null,
  done: false,
  cands: [],            // [{url, title, artist, match, manual?}]
  checked: new Map(),   // url → {data, index, cov} | {error}
  selected: null,       // url | null（不使用）
  seq: 0,
  busy: false,
};

const MODE_TEXT = {
  new: { title: '确认导入', ok: '确认导入' },
  bind: { title: '确认绑定歌词', ok: '确认绑定' },
  existing: { title: 'Marumaru 补充注音 / 中文', ok: '应用到当前歌曲' },
};

/**
 * 打开导入确认。
 * draft = {
 *   mode: 'new' | 'bind' | 'existing',
 *   title, artist, lines: [{time, text, zh, ruby?}], timeline,
 *   sourceLabel: '本地：xxx.mp3 + xxx.lrc' / '网易云' …,
 *   note?: 额外说明（如绑定时会替换多少行）,
 *   commit: async ({title, artist, lines, marumaru}, progress) => 结果（入库后的歌曲；返回 null 视为未完成）
 *            lines 已按所选候选补充 ruby / zh；marumaru = {item, data, index, cov} | null；progress(0~1) 可更新进度条
 *   onBack?: () => void   「返回」时调用（如重新显示导入对话框）
 * }
 * 返回 Promise：确认并完成后为 commit 的结果；取消为 null。
 */
export function confirmImport(draft) {
  if (S.resolve) finish(null);
  Object.assign(S, { draft, done: false, cands: [], checked: new Map(), selected: null, busy: false });
  const txt = MODE_TEXT[draft.mode] || MODE_TEXT.new;
  $('#cf-h').textContent = txt.title;
  $('#cf-ok').textContent = txt.ok;
  $('#cf-steps').hidden = draft.mode === 'existing';
  $('#cf-back').hidden = !draft.onBack;
  $('#cf-title').value = draft.title || '';
  $('#cf-artist').value = draft.artist || '';
  $('#cf-title').readOnly = draft.mode === 'existing';
  $('#cf-mm-url').value = '';
  $('#cf-progress').hidden = true;
  renderSummary();
  const dlg = $('#dlg-confirm');
  if (!dlg.open) dlg.showModal();
  const korean = detectSongLang(draft.lines) === 'ko';
  $('#cf-mm').hidden = korean;
  $('#cf-ko-note').hidden = !korean;
  if (!korean) runSearch();
  renderPreview();
  return new Promise((resolve) => { S.resolve = resolve; });
}

/** 菜单「Marumaru 补充注音 / 中文」：给已入库的当前歌曲补充 */
export function enrichCurrentSong() {
  const song = state.song;
  if (!song) { toast('请先打开一首歌'); return null; }
  return confirmImport({
    mode: 'existing',
    title: song.title, artist: song.artist, lines: song.lines, timeline: song.timeline,
    sourceLabel: '当前歌曲',
    note: '手动编辑过分词 / 读音的行不会被改注音；已有中文的行不会被覆盖。',
    commit: async (info) => {
      if (!info.marumaru) return null;
      await applyMarumaruData(song, info.marumaru.data, { sourceUrl: info.marumaru.item.url });
      return song;
    },
  });
}

function finish(result) {
  const r = S.resolve;
  S.resolve = null;
  S.done = true;
  S.seq++;
  if ($('#dlg-confirm').open) $('#dlg-confirm').close();
  r?.(result);
}

// ---------------------------------------------------------------- 候选查找与覆盖率
async function runSearch() {
  const seq = ++S.seq;
  const artist = $('#cf-artist').value.trim();
  const title = $('#cf-title').value.trim();
  S.cands = S.cands.filter(c => c.manual);
  if (!S.cands.some(c => c.url === S.selected)) S.selected = null;
  if (!artist) {
    setStatus('Marumaru 只能按歌手查找：填写歌手后点「查找」，或粘贴歌曲页链接。');
    renderCands();
    renderPreview();
    return;
  }
  setStatus(`正在 Marumaru 查找「${artist}」的歌…`, true);
  renderCands();
  let cands = [];
  try {
    cands = await searchCandidates(title, artist);
  } catch (e) {
    if (seq !== S.seq) return;
    setStatus('Marumaru 查找失败：' + e.message, false, true);
    return;
  }
  if (seq !== S.seq) return;
  S.cands = [...S.cands, ...cands.filter(c => !S.cands.some(x => x.url === c.url))];
  const matched = cands.filter(c => c.match);
  if (!cands.length) {
    setStatus(`Marumaru 上没有找到歌手「${artist}」。试试站内的写法（日文名 / 英文名），或粘贴歌曲页链接；也可以不使用直接导入。`);
    renderCands();
    return;
  }
  if (!matched.length) {
    setStatus(`「${artist}」在站内有 ${cands.length} 首歌，但歌名都对不上；可以点开候选看覆盖率，或不使用直接导入。`);
    renderCands();
    return;
  }
  setStatus(`找到 ${matched.length} 首歌名匹配的歌，正在比对歌词…`, true);
  renderCands();
  await Promise.all(matched.slice(0, AUTO_CHECK).map(c => check(c, seq)));
  if (seq !== S.seq) return;
  autoSelect();
}

/** 取一个候选的歌词页并算覆盖率 */
async function check(cand, seq = S.seq) {
  if (S.checked.has(cand.url) && !S.checked.get(cand.url).error) return S.checked.get(cand.url);
  try {
    const data = await fetchLyric(cand.url);
    const index = buildIndex(data);
    const res = { data, index, cov: coverage(S.draft.lines, index) };
    if (seq === S.seq || cand.manual) S.checked.set(cand.url, res);
    if (!cand.title && data.title) cand.title = data.title;
    return res;
  } catch (e) {
    S.checked.set(cand.url, { error: e.message });
    return null;
  } finally {
    if (seq === S.seq) renderCands();
  }
}

function autoSelect() {
  let best = null;
  for (const c of S.cands) {
    const r = S.checked.get(c.url);
    if (r?.cov && (!best || r.cov.ratio > best.cov.ratio)) best = { url: c.url, cov: r.cov };
  }
  if (best && best.cov.ratio >= AUTO_SELECT_RATIO) {
    S.selected = best.url;
    setStatus(`已自动选择覆盖率最高的版本（${best.cov.hits}/${best.cov.total} 行能对上）。可以换其它候选，或选「不使用」。`);
  } else {
    S.selected = null;
    setStatus(best ? `歌名匹配的版本覆盖率都很低（最高 ${best.cov.hits}/${best.cov.total} 行），默认不使用；可以手动选择。` : '歌名匹配的版本都取不到歌词，默认不使用。');
  }
  renderCands();
  renderPreview();
}

async function select(url) {
  if (!url) { S.selected = null; renderCands(); renderPreview(); return; }
  const cand = S.cands.find(c => c.url === url);
  if (!cand) return;
  if (!S.checked.get(url)?.cov) {
    setStatus(`正在取「${cand.title || 'Marumaru 歌曲页'}」的歌词…`, true);
    const res = await check(cand, S.seq);
    if (!res) { setStatus('这个候选取不到歌词：' + (S.checked.get(url)?.error || ''), false, true); return; }
    setStatus(`「${cand.title}」：${res.cov.hits}/${res.cov.total} 行能对上`);
  }
  S.selected = url;
  renderCands();
  renderPreview();
}

async function useUrl() {
  const url = $('#cf-mm-url').value.trim();
  const m = url.match(/marumaru-x\.com\/(japanese-song\/play-[\w-]+)/i);
  if (!m) { toast('请粘贴 marumaru-x.com 的 japanese-song/play-… 歌曲页链接', { error: true }); return; }
  const full = `https://www.marumaru-x.com/${m[1]}`;
  let cand = S.cands.find(c => c.url === full);
  if (!cand) {
    cand = { url: full, title: '', artist: '', match: false, manual: true };
    S.cands.unshift(cand);
  }
  await select(full);
}

// ---------------------------------------------------------------- 渲染
function setStatus(text, loading = false, error = false) {
  const el = $('#cf-mm-status');
  el.textContent = text;
  el.classList.toggle('loading', loading);
  el.classList.toggle('error', error);
}

function covText(r) {
  if (!r) return '';
  if (r.error) return '取不到歌词';
  const { hits, total, zh } = r.cov;
  return `覆盖 ${hits}/${total} 行` + (zh ? ` · 补中文 ${zh} 行` : '');
}

function renderCands() {
  const box = $('#cf-mm-list');
  const rows = S.cands.map(c => {
    const r = S.checked.get(c.url);
    const pct = r?.cov ? Math.round(r.cov.ratio * 100) : null;
    const row = h('button', { type: 'button', class: `cf-cand${S.selected === c.url ? ' on' : ''}`, dataset: { url: c.url } },
      h('span', { class: 'cf-radio' }),
      h('span', { class: 'cf-cand-main' },
        h('span', { class: 'cf-cand-title', text: c.title || 'Marumaru 歌曲页' }),
        h('span', { class: 'cf-cand-meta', text: [c.artist, c.manual ? '粘贴的链接' : ''].filter(Boolean).join(' · ') })),
      c.match ? h('span', { class: 'badge ok', text: '歌名匹配' }) : null,
      h('span', { class: `cf-cov${r?.error ? ' error' : ''}`, text: r ? covText(r) : '点击比对' }),
      pct !== null ? h('span', { class: 'cf-bar' }, h('i', { style: `width:${pct}%` })) : null);
    row.addEventListener('click', () => select(c.url));
    return row;
  });
  const none = h('button', { type: 'button', class: `cf-cand none${S.selected ? '' : ' on'}` },
    h('span', { class: 'cf-radio' }),
    h('span', { class: 'cf-cand-main' }, h('span', { class: 'cf-cand-title', text: '不使用 Marumaru' }),
      h('span', { class: 'cf-cand-meta', text: S.draft?.mode === 'existing' ? '' : '只用歌词自带的内容，注音由本地词典自动生成' })));
  none.addEventListener('click', () => select(null));
  box.replaceChildren(...rows, none);
  $('#cf-ok').disabled = S.busy || (S.draft?.mode === 'existing' && !S.selected);
}

function renderSummary() {
  const d = S.draft;
  const lines = d.lines || [];
  const zh = lines.filter(l => l.zh).length;
  const wt = lines.filter(l => l.wordTiming?.length).length;
  const tl = { synced: '同步时间轴', synthetic: '纯文本（估算时间轴）', none: '无歌词' }[d.timeline] || d.timeline || '';
  const parts = [d.sourceLabel, `${lines.length} 行`, tl, zh ? `自带中文 ${zh} 行` : '', wt ? `逐字时间轴 ${wt} 行` : ''].filter(Boolean);
  $('#cf-summary').textContent = parts.join(' · ');
  $('#cf-note').textContent = d.note || '';
  $('#cf-note').hidden = !d.note;
}

function rubySafeHTML(html) {
  const segs = parseRubyHTML(html);
  if (!segs) return null;
  return segs.map(s => (s.rt ? `<ruby>${escapeHTML(s.b)}<rt>${escapeHTML(s.rt)}</rt></ruby>` : escapeHTML(s.b))).join('');
}

function currentPick() {
  if (!S.selected) return null;
  const r = S.checked.get(S.selected);
  if (!r?.cov) return null;
  return { item: S.cands.find(c => c.url === S.selected), ...r };
}

function renderPreview() {
  const d = S.draft;
  if (!d) return;
  const pick = currentPick();
  const lines = pick ? enrichLines(d.lines, pick.index) : d.lines;
  let rubyN = 0, zhOwn = 0, zhMm = 0;
  const rows = lines.map((ln, i) => {
    const orig = d.lines[i];
    const fromMm = pick && !orig.zh && ln.zh;
    const newRuby = pick && ln.ruby && ln.ruby !== orig.ruby;
    if (ln.ruby) rubyN++;
    if (orig.zh) zhOwn++; else if (fromMm) zhMm++;
    const jp = (ln.ruby && rubySafeHTML(ln.ruby)) || escapeHTML(ln.text);
    const hit = !pick || newRuby || fromMm || pick.index.has(normKey(ln.text));
    return `<div class="cf-row${hit ? '' : ' nohit'}">
      <span class="cf-time">${Number.isFinite(ln.time) ? fmtTime(ln.time, 0) : ''}</span>
      <span class="cf-jp" lang="${/[가-힣]/.test(ln.text) ? 'ko' : 'ja'}">${jp}${newRuby ? '<span class="cf-tag">注音</span>' : ''}</span>
      <span class="cf-zh">${escapeHTML(ln.zh || '')}${fromMm ? '<span class="cf-tag">Marumaru</span>' : ''}</span>
    </div>`;
  });
  $('#cf-preview').innerHTML = rows.join('') || '<div class="muted pad">没有歌词行</div>';
  const total = lines.length;
  $('#cf-preview-meta').textContent = total
    ? `外部注音 ${rubyN}/${total} 行 · 中文 ${zhOwn + zhMm}/${total} 行（歌词自带 ${zhOwn}${pick ? ` · Marumaru ${zhMm}` : ''}）${pick ? ' · 灰色 = Marumaru 里没有这句' : ''}`
    : '';
}

// ---------------------------------------------------------------- 确认
async function onOk() {
  if (S.busy) return;
  const d = S.draft;
  const pick = currentPick();
  const info = {
    title: $('#cf-title').value.trim() || d.title || '',
    artist: $('#cf-artist').value.trim(),
    lines: pick ? enrichLines(d.lines, pick.index) : d.lines.map(l => ({ ...l })),
    marumaru: pick,
  };
  S.busy = true;
  $('#cf-ok').disabled = true;
  $('#cf-progress').hidden = false;
  $('#cf-progress-bar').style.width = '0%';
  try {
    const res = await d.commit(info, (p) => { $('#cf-progress-bar').style.width = `${Math.round(p * 100)}%`; });
    S.busy = false;
    if (res === null || res === undefined) { renderCands(); $('#cf-progress').hidden = true; return; }
    finish(res);
  } catch (e) {
    S.busy = false;
    $('#cf-progress').hidden = true;
    renderCands();
    toast((MODE_TEXT[d.mode]?.ok || '导入') + '失败：' + e.message, { error: true });
  }
}

export function initImportFlow() {
  const dlg = $('#dlg-confirm');
  $('#cf-ok').addEventListener('click', onOk);
  $('#cf-close').addEventListener('click', () => finish(null));
  $('#cf-back').addEventListener('click', () => { const back = S.draft?.onBack; finish(null); back?.(); });
  dlg.addEventListener('cancel', (e) => { if (S.busy) e.preventDefault(); });
  dlg.addEventListener('close', () => { if (!S.done && S.resolve) finish(null); });
  $('#cf-mm-form').addEventListener('submit', (e) => { e.preventDefault(); runSearch(); });
  $('#cf-mm-url-form').addEventListener('submit', (e) => { e.preventDefault(); useUrl(); });
}
