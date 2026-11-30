// 联网搜索歌词：网易云 / LRCLIB / 曲库，结果可「新建到曲库」或「绑定到当前歌曲（保留音频）」。
// 选中结果后进入导入确认（importflow.js）：Marumaru 补充注音 / 中文 → 预览 → 确认后才入库。
import { $, $$, h, escapeHTML, toast, bus, setStatus } from './util.js';
import { state } from './state.js';
import { api } from './api.js';
import { openSong, autoEnrich } from './song.js';
import { confirmImport } from './importflow.js';

let reqId = 0;

function fmtDur(sec) {
  if (!sec) return '';
  const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
  return `${m}:${String(s).padStart(2, '0')}`;
}

export function openSearch({ q = '', bind = null } = {}) {
  const dlg = $('#dlg-search');
  const input = $('#sr-q');
  if (q) input.value = q;
  else if (!input.value && state.song) input.value = [state.song.title, state.song.artist].filter(Boolean).join(' ');
  const canBind = !!state.song;
  $('#sr-bind-row').hidden = !canBind;
  if (canBind) {
    $('#sr-bind-name').textContent = `「${state.song.title}」`;
    $('#sr-bind').checked = bind ?? (!!state.song.audio && !state.song.lines?.length);
  }
  if (!dlg.open) dlg.showModal();
  input.focus();
  input.select();
  if (q) doSearch();
}

function setTab(src) {
  $$('#dlg-search .sr-tab').forEach(t => t.classList.toggle('active', t.dataset.src === src));
  $$('#dlg-search .sr-pane').forEach(p => { p.hidden = p.dataset.pane !== src; });
}

function setDot(src, st) {
  const dot = $(`#dlg-search .sr-tab[data-src="${src}"] .dot`);
  if (dot) dot.dataset.state = st;
}

async function doSearch() {
  const q = $('#sr-q').value.trim();
  if (!q) return;
  const id = ++reqId;
  const panes = { netease: $('#sr-netease'), lrclib: $('#sr-lrclib'), library: $('#sr-library') };
  Object.values(panes).forEach(p => p.replaceChildren(h('div', { class: 'muted pad', text: '搜索中…' })));
  setDot('netease', 'loading');
  setDot('lrclib', 'loading');

  // 曲库：本地即时过滤
  const lq = q.toLowerCase();
  const libHits = state.songs.filter(s => lq.split(/\s+/).every(tok => `${s.title} ${s.artist}`.toLowerCase().includes(tok)));
  panes.library.replaceChildren(...(libHits.length ? libHits.map(s => resultItem({
    title: s.title, meta: `${s.artist || ''} · ${s.lineCount} 行${s.hasAudio ? ' · 有音频' : ''}`, badge: '曲库',
    onClick: async () => { $('#dlg-search').close(); await openSong(s.id); },
  })) : [h('div', { class: 'muted pad', text: '曲库中没有匹配的歌曲' })]));
  setDot('library', libHits.length ? 'done' : 'empty');

  const counts = { netease: 0, lrclib: 0 };
  const settle = () => {
    const active = $('#dlg-search .sr-tab.active')?.dataset.src;
    if (active && active !== 'library' && counts[active] === 0) {
      const better = ['netease', 'lrclib'].find(s => counts[s] > 0);
      if (better) setTab(better);
    }
  };

  api.online.neteaseSearch(q).then(res => {
    if (id !== reqId) return;
    const list = res.results || [];
    counts.netease = list.length;
    setDot('netease', list.length ? 'done' : 'empty');
    panes.netease.replaceChildren(...(list.length ? list.map(item => resultItem({
      title: item.title, badge: '网易云',
      meta: [item.artist, item.album, fmtDur((item.duration || 0) / 1000)].filter(Boolean).join(' · '),
      onClick: () => loadNetease(item),
    })) : [h('div', { class: 'muted pad', text: '网易云未找到匹配歌曲' })]));
    settle();
  }).catch(e => {
    if (id !== reqId) return;
    setDot('netease', 'error');
    panes.netease.replaceChildren(h('div', { class: 'error pad', text: '网易云搜索失败：' + e.message }));
    settle();
  });

  api.online.lrclibSearch(q).then(res => {
    if (id !== reqId) return;
    const list = res.results || [];
    counts.lrclib = list.length;
    setDot('lrclib', list.length ? 'done' : 'empty');
    panes.lrclib.replaceChildren(...(list.length ? list.map(item => resultItem({
      title: item.trackName, badge: item.syncedLyrics ? '同步' : '纯文本',
      meta: [item.artistName, item.albumName, fmtDur(item.duration)].filter(Boolean).join(' · '),
      onClick: () => loadLrclib(item),
    })) : [h('div', { class: 'muted pad', text: 'LRCLIB 未找到' })]));
    settle();
  }).catch(e => {
    if (id !== reqId) return;
    setDot('lrclib', 'error');
    panes.lrclib.replaceChildren(h('div', { class: 'error pad', text: 'LRCLIB 搜索失败：' + e.message }));
    settle();
  });
}

function resultItem({ title, meta, badge, onClick }) {
  const el = h('button', { type: 'button', class: 'sr-item', html: `
    <div class="sr-title">${escapeHTML(title || '(无标题)')}${badge ? ` <span class="badge">${escapeHTML(badge)}</span>` : ''}</div>
    <div class="sr-meta">${escapeHTML(meta || '')}</div>` });
  el.addEventListener('click', async () => {
    if (el.disabled) return;
    el.disabled = true;
    el.classList.add('loading');
    try { await onClick(); } finally { el.disabled = false; el.classList.remove('loading'); }
  });
  return el;
}

const binding = () => !$('#sr-bind-row').hidden && $('#sr-bind').checked && state.song;

const SOURCE_NAME = { netease: '网易云', lrclib: 'LRCLIB' };

/**
 * 选中一个联网结果 → 导入确认（Marumaru 注音 / 中文 → 预览）→ 确认后：绑定到当前歌曲 或 新建 / 复用曲库条目。
 * 取消时停留在搜索结果。
 */
async function confirmAndCommit(meta) {
  const bindTo = binding() ? state.song : null;
  const { source, sourceId, album, duration, lines, timeline } = meta;
  const label = SOURCE_NAME[source] || source;
  const result = await confirmImport({
    mode: bindTo ? 'bind' : 'new',
    title: meta.title, artist: meta.artist || bindTo?.artist || '', lines, timeline,
    sourceLabel: bindTo ? `${label} → 绑定到「${bindTo.title}」` : label,
    note: bindTo?.lines?.length ? `将替换「${bindTo.title}」现有的 ${bindTo.lines.length} 行歌词：原文相同的行保留你的分词 / 读音修改，可在修改历史中撤销。` : '',
    commit: async (info, task) => {
      task.plan([
        { id: 'save', label: bindTo ? `替换「${bindTo.title}」的歌词` : '保存到曲库（歌词、注音、中文）' },
        { id: 'open', label: '打开歌曲' },
      ]);
      if (bindTo) {
        task.start('save');
        const song = await api.replaceLyrics(bindTo.id, {
          lines: info.lines, timeline, keepEdits: true, note: `绑定${label}歌词：${info.title}`, source, sourceId,
        });
        if (info.artist && info.artist !== bindTo.artist) await api.patchSong(bindTo.id, { artist: info.artist });
        task.lock();
        task.start('open');
        await openSong(bindTo.id, { keepPosition: true });
        return song;
      }
      task.start('save');
      const res = await api.importSong({ source, sourceId, title: info.title, artist: info.artist, album, duration, lines: info.lines, timeline });
      task.lock();
      task.start('open');
      await openSong(res.song.id);
      if (res.existed) toast('曲库中已有这首歌，已打开（保留了你之前的修改；如需重新导入请先删除旧的）');
      else if (info.marumaru) toast(`已导入，Marumaru 补充了 ${info.marumaru.cov.hits} 行注音`);
      return res.song;
    },
  });
  if (!result) return null;
  $('#dlg-search').close();
  bus.emit('app:mode', 'lyrics');
  bus.emit('library:refresh');
  return result;
}

async function loadNetease(item) {
  setStatus(`正在载入网易云歌词：${item.title}…`);
  let data;
  try {
    data = await api.online.neteaseLyric(item.id);
  } catch (e) {
    toast('网易云载入失败：' + e.message, { error: true });
    return;
  }
  setStatus('');
  const lines = (data.lines || []).map(l => ({
    time: Number(l.time),
    end: Number(l.duration) > 0 ? Number(l.time) + Number(l.duration) : null,
    text: l.text || '',
    zh: l.zh || '',
    wordTiming: Array.isArray(l.wordTiming) && l.wordTiming.length ? l.wordTiming : null,
  })).filter(l => Number.isFinite(l.time) && l.text);
  if (!lines.length) { toast('该结果没有可用歌词', { error: true }); return; }
  const song = await confirmAndCommit({
    source: 'netease', sourceId: String(data.id || item.id),
    title: data.title || item.title, artist: data.artist || item.artist, album: data.album || item.album,
    duration: (item.duration || 0) / 1000, lines, timeline: 'synced',
  });
  if (song && !lines.some(l => l.wordTiming)) {
    setStatus('已载入，正在后台获取逐字时间轴…');
    autoEnrich(state.song, { timing: true }).then(() => setStatus(''));
  }
}

async function loadLrclib(item) {
  const text = item.syncedLyrics || item.plainLyrics || '';
  if (!text) { toast('该结果没有歌词内容', { error: true }); return; }
  const parsed = await api.parseLrc(text);
  const song = await confirmAndCommit({
    source: 'lrclib', sourceId: String(item.id), title: item.trackName, artist: item.artistName,
    album: item.albumName, duration: item.duration, lines: parsed.lines, timeline: parsed.timeline,
  });
  if (song) {
    setStatus('已载入，正在后台获取逐字时间轴…');
    autoEnrich(state.song, { timing: true }).then(() => setStatus(''));
  }
}

export function initSearch() {
  $('#sr-form').addEventListener('submit', e => { e.preventDefault(); doSearch(); });
  $$('#dlg-search .sr-tab').forEach(t => t.addEventListener('click', () => setTab(t.dataset.src)));
  $('#sr-close').addEventListener('click', () => $('#dlg-search').close());
  bus.on('search:open', opts => openSearch(opts || {}));
  setTab('netease');
}
