"""联网歌词来源（全部由后端转发，前端不再直连第三方，避免 CORS / 混合内容问题）。

来源：
  * 网易云：优先走原项目部署的 Cloudflare Worker（JLS_PROXY_BASE，返回已归一化的 JSON，
    含逐字时间轴）；Worker 不可用时回落到网易云公开接口直连解析（lrc / tlyric / romalrc / yrc）。
  * LRCLIB：https://lrclib.net/api/search （分两波检索，与原前端策略一致）
  * Marumaru：后端直连 marumaru-x.com（按歌手查找 + 解析歌词页），失败时再试 Worker
  * PetitLyrics：逐字时间轴补充
  * MyMemory：日→中机器翻译

统一网易云歌词结构：
  {id, title, artist, album, duration,
   lines: [{time(秒), duration(秒|None), text, zh, romaji, wordTiming:[{starttime,endtime,text}](毫秒)|None}]}
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import quote

import httpx

PROXY_BASE = os.environ.get("JLS_PROXY_BASE", "https://jp-lyrics-proxy.nepqaq.workers.dev").rstrip("/")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_client: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0),
                                    headers={"User-Agent": UA}, follow_redirects=True)
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


class SourceError(Exception):
    pass


def _stamp() -> str:
    return f"{int(time.time() * 1000):x}"


async def _proxy_json(path: str, timeout: float = 15.0) -> dict:
    if not PROXY_BASE:
        raise SourceError("未配置歌词代理（JLS_PROXY_BASE）")
    r = await client().get(PROXY_BASE + path, timeout=timeout, headers={"Cache-Control": "no-cache"})
    try:
        data = r.json()
    except ValueError:
        data = None
    if r.status_code >= 400:
        msg = (data or {}).get("error", {}).get("message") if isinstance(data, dict) else None
        raise SourceError(msg or f"代理 HTTP {r.status_code}")
    return data or {}


# ================================================================ 网易云
async def netease_search(q: str, limit: int = 8) -> list[dict]:
    errors = []
    try:
        data = await _proxy_json(f"/api/search/{quote(q, safe='')}?limit={limit}&_t={_stamp()}", 10)
        if str(data.get("query", "")).strip().lower() == q.strip().lower() or "query" not in data:
            res = data.get("results") or []
            if isinstance(res, list):
                return res[:limit]
        errors.append("代理返回结果与关键词不一致")
    except Exception as e:  # noqa: BLE001
        errors.append(f"代理：{e}")
    try:
        return await _netease_search_direct(q, limit)
    except Exception as e:  # noqa: BLE001
        errors.append(f"直连：{e}")
    raise SourceError("；".join(errors))


async def _netease_search_direct(q: str, limit: int) -> list[dict]:
    r = await client().post(
        "https://music.163.com/api/search/get/web",
        data={"s": q, "type": 1, "limit": limit, "offset": 0},
        headers={"Referer": "https://music.163.com/"},
    )
    r.raise_for_status()
    songs = (r.json().get("result") or {}).get("songs") or []
    return [{
        "id": s.get("id"),
        "title": s.get("name", ""),
        "artist": " / ".join(a.get("name", "") for a in s.get("artists") or []),
        "album": (s.get("album") or {}).get("name", ""),
        "duration": s.get("duration", 0),
    } for s in songs]


async def netease_lyric(song_id: str) -> dict:
    errors = []
    try:
        data = await _proxy_json(f"/api/lyric?id={quote(str(song_id))}", 15)
        if isinstance(data.get("lines"), list) and data["lines"]:
            return data
        errors.append("代理未返回歌词")
    except Exception as e:  # noqa: BLE001
        errors.append(f"代理：{e}")
    try:
        return await _netease_lyric_direct(song_id)
    except Exception as e:  # noqa: BLE001
        errors.append(f"直连：{e}")
    raise SourceError("；".join(errors))


_LRC_TAG = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")


def _parse_simple_lrc(text: str) -> list[tuple[float, str]]:
    out = []
    for raw in (text or "").splitlines():
        if raw.startswith("{"):
            continue  # 网易云的 JSON 元数据行（作词/作曲）
        stamps = []
        for m in _LRC_TAG.finditer(raw):
            frac = m.group(3)
            stamps.append(int(m.group(1)) * 60 + int(m.group(2)) + (int(frac.ljust(3, "0")[:3]) / 1000 if frac else 0))
        content = _LRC_TAG.sub("", raw).strip()
        for t in stamps:
            out.append((round(t, 3), content))
    out.sort(key=lambda x: x[0])
    return out


_YRC_LINE = re.compile(r"^\[(\d+),(\d+)\](.*)$")
_YRC_META = re.compile(r"\((\d+),(\d+),(\d+)\)")


def _parse_yrc(text: str) -> list[dict]:
    """网易云 yrc 逐字歌词：[行开始ms,行时长ms](字开始ms,字时长ms,0)文字…（与原 Worker 解析一致）"""
    lines = []
    for raw in (text or "").splitlines():
        m = _YRC_LINE.match(raw.strip())
        if not m:
            continue
        start, dur, body = int(m.group(1)), int(m.group(2)), m.group(3)
        metas = list(_YRC_META.finditer(body))
        words = []
        for i, meta in enumerate(metas):
            chunk = body[meta.end(): metas[i + 1].start() if i + 1 < len(metas) else len(body)]
            if chunk:
                st = int(meta.group(1))
                words.append({"starttime": st, "endtime": st + int(meta.group(2)), "text": chunk})
        text_ = "".join(w["text"] for w in words).strip() if metas else body.strip()
        if text_:
            lines.append({"start": start, "dur": dur, "text": text_, "words": words})
    return lines


def _nearest(pairs: list[tuple[float, str]], t: float, tol: float = 0.6) -> str:
    best, gap = "", tol
    for tt, txt in pairs:
        d = abs(tt - t)
        if d <= gap and txt:
            best, gap = txt, d
    return best


async def _netease_lyric_direct(song_id: str) -> dict:
    headers = {"Referer": "https://music.163.com/"}
    r = await client().get(
        f"https://music.163.com/api/song/lyric?os=pc&id={quote(str(song_id))}&lv=-1&tv=-1&rv=-1&yv=-1",
        headers=headers)
    r.raise_for_status()
    j = r.json()
    lrc = _parse_simple_lrc((j.get("lrc") or {}).get("lyric", ""))
    tl = _parse_simple_lrc((j.get("ytlrc") or {}).get("lyric", "") or (j.get("tlyric") or {}).get("lyric", ""))
    ro = _parse_simple_lrc((j.get("yromalrc") or {}).get("lyric", "") or (j.get("romalrc") or {}).get("lyric", ""))
    yrc = _parse_yrc((j.get("yrc") or {}).get("lyric", ""))
    lines = []
    if yrc:
        for y in yrc:
            if not y["text"]:
                continue
            t = y["start"] / 1000
            lines.append({"time": t, "duration": y["dur"] / 1000, "text": y["text"],
                          "zh": _nearest(tl, t), "romaji": _nearest(ro, t), "wordTiming": y["words"] or None})
    else:
        for i, (t, txt) in enumerate(lrc):
            if not txt:
                continue
            nxt = next((tt for tt, _ in lrc[i + 1:] if tt > t), None)
            lines.append({"time": t, "duration": (nxt - t) if nxt else None, "text": txt,
                          "zh": _nearest(tl, t, 0.05), "romaji": _nearest(ro, t, 0.05), "wordTiming": None})
    meta = {"title": "", "artist": "", "album": "", "duration": 0}
    try:
        d = await client().get(f"https://music.163.com/api/song/detail/?ids=[{quote(str(song_id))}]", headers=headers)
        s = (d.json().get("songs") or [{}])[0]
        meta = {"title": s.get("name", ""), "artist": " / ".join(a.get("name", "") for a in s.get("artists") or []),
                "album": (s.get("album") or {}).get("name", ""), "duration": s.get("duration", 0)}
    except Exception:  # noqa: BLE001
        pass
    if not lines:
        raise SourceError("该歌曲没有歌词")
    return {"id": song_id, **meta, "lines": lines}


# ================================================================ LRCLIB
async def _lrclib(params: dict) -> list[dict]:
    clean = {k: v for k, v in params.items() if v}
    for attempt in range(2):
        try:
            r = await client().get("https://lrclib.net/api/search", params=clean, timeout=9,
                                   headers={"Lrclib-Client": "jp-lyrics-studio"})
            if r.status_code in (429, 503):
                await asyncio.sleep(0.5)
                continue
            if r.status_code >= 400:
                return []
            data = r.json()
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            if attempt == 0:
                await asyncio.sleep(0.5)
    return []


async def lrclib_search(q: str) -> list[dict]:
    waves = [[{"q": q}, {"track_name": q}]]
    tokens = q.split()
    if len(tokens) >= 2:
        second = [{"track_name": " ".join(tokens[:-1]), "artist_name": tokens[-1]}]
        if " ".join(tokens[1:]) != " ".join(tokens[:-1]):
            second.append({"track_name": " ".join(tokens[1:]), "artist_name": tokens[0]})
        waves.append(second)
    seen, out = set(), []
    for wave in waves:
        results = await asyncio.gather(*[_lrclib(p) for p in wave])
        for lst in results:
            for item in lst:
                if item.get("id") in seen:
                    continue
                seen.add(item.get("id"))
                out.append(item)
        if len(out) >= 5:
            break
    # 有同步歌词的排前面
    out.sort(key=lambda x: 0 if x.get("syncedLyrics") else 1)
    return out[:20]


# ================================================================ Marumaru（直连 marumaru-x.com）
# 2026-11 起 marumaru 的站内歌名搜索（search-all / search-song）已失效：search-all 跳转到 Google 站内搜索，
# search-song 不论关键词都返回全部 17000+ 首。原项目 Worker（JLS_PROXY_BASE）上也没有部署 /api/marumaru/*（「接口不存在」）。
# 现在改为后端直连站点、按「歌手」查：
#   1. search-singer/<歌手>（每页 40 首，/2、/3 翻页）——歌手名需与站内一致；
#   2. 不一致时从 singer-list（全部歌手，约 900KB，缓存 1 天）里模糊找到站内的写法再查；
#   3. 在该歌手的歌里按歌名匹配，匹配到的排前面并标 match=True（自动补充只用 match 的结果）。
# 歌词页（japanese-song/play-xxx）结构未变：li.mr-lyrics-list > p[lang=ja]（ruby 注音）+ p.lyrics-translate-zh。
MARUMARU_BASE = "https://www.marumaru-x.com"
MARUMARU_HEADERS = {
    "User-Agent": UA,
    "Referer": MARUMARU_BASE + "/",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja;q=0.9,zh-CN,zh;q=0.8,en;q=0.7",
}
_MM_CARD_RE = re.compile(
    r'<h2[^>]*class="[^"]*card-title[^"]*"[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*title="([^"]*)"[^>]*>[\s\S]*?</a>\s*</h2>'
    r'\s*<h3[^>]*class="[^"]*card-subtitle[^"]*"[^>]*>([\s\S]*?)</h3>')
_MM_COUNT_RE = re.compile(r"共有\s*([\d,]+)\s*筆")
_MM_SINGER_RE = re.compile(r'<a[^>]*href="/?japanese-song/search-singer/([^"]+)"[^>]*>([\s\S]*?)</a>')
_MM_LI_RE = re.compile(r'<li[^>]*class="[^"]*mr-lyrics-list[^"]*"[^>]*>([\s\S]*?)</li>')
_MM_JA_RE = re.compile(r'<p[^>]*lang="ja"[^>]*>([\s\S]*?)</p>')
_MM_ZH_RE = re.compile(r'<p[^>]*class="[^"]*lyrics-translate-zh[^"]*"[^>]*>([\s\S]*?)</p>')
_MM_PLAY_RE = re.compile(r"^(?:https?://(?:www\.)?marumaru-x\.com)?/?(japanese-song/play-[A-Za-z0-9_-]+)/?$", re.I)
_MM_PAGE_SIZE = 40
_mm_singers: dict = {"at": 0.0, "list": []}   # [(站内歌手名, 歌曲数)]


def _strip_tags(s: str) -> str:
    return re.sub(r"<[^>]*>", "", s or "")


def _unescape(s: str) -> str:
    import html as _html
    return _html.unescape(s or "")


def _mm_norm(s: str) -> str:
    """比较用：全半角统一、小写、去掉空白与常见符号"""
    import unicodedata
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"[\s\-_~〜・･.,，。、!！?？'\"“”‘’()（）\[\]【】「」『』/／&＆:：]+", "", s)


async def _mm_get(path: str, timeout: float = 20.0) -> httpx.Response:
    url = path if path.startswith("http") else f"{MARUMARU_BASE}/{path.lstrip('/')}"
    return await client().get(url, headers=MARUMARU_HEADERS, timeout=timeout, follow_redirects=False)


def parse_marumaru_cards(html: str) -> list[dict]:
    out = []
    for href, title, artist in _MM_CARD_RE.findall(html or ""):
        m = re.search(r"japanese-song/play-[\w-]+", href)
        if not m:
            continue
        title = _unescape(title).strip()
        if title:
            out.append({"url": f"{MARUMARU_BASE}/{m.group(0)}", "title": title,
                        "artist": _unescape(_strip_tags(artist)).strip()})
    return out


def parse_marumaru_lyric(html: str) -> dict:
    h2 = re.search(r"<h2[^>]*>([\s\S]*?)</h2>", html or "")
    title = _unescape(_strip_tags(re.sub(r"<rt[^>]*>[\s\S]*?</rt>", "", h2.group(1)))).strip() if h2 else ""
    lines = []
    for row in _MM_LI_RE.findall(html or ""):
        ja = _MM_JA_RE.search(row)
        if not ja:
            continue
        zh = _MM_ZH_RE.search(row)
        lines.append({"ja": ja.group(1).strip(), "zh": _unescape(_strip_tags(zh.group(1))).strip() if zh else ""})
    return {"source": "marumaru", "url": "", "title": title, "lineCount": len(lines), "lines": lines}


async def _mm_singer_songs(name: str, max_pages: int = 6) -> list[dict]:
    """站内歌手名 → 该歌手的全部歌曲（翻页）"""
    songs: list[dict] = []
    total = None
    for page in range(1, max_pages + 1):
        path = f"japanese-song/search-singer/{quote(name, safe='')}" + (f"/{page}" if page > 1 else "")
        r = await _mm_get(path)
        if r.status_code != 200:
            break
        if total is None:
            m = _MM_COUNT_RE.search(r.text)
            total = int(m.group(1).replace(",", "")) if m else 0
        cards = parse_marumaru_cards(r.text)
        songs.extend(c for c in cards if not any(x["url"] == c["url"] for x in songs))
        if not cards or not total or page * _MM_PAGE_SIZE >= total:
            break
    return songs


async def _mm_singer_list() -> list[tuple[str, int]]:
    if _mm_singers["list"] and time.time() - _mm_singers["at"] < 86400:
        return _mm_singers["list"]
    r = await _mm_get("japanese-song/singer-list", timeout=30)
    r.raise_for_status()
    out = []
    from urllib.parse import unquote
    for href, label in _MM_SINGER_RE.findall(r.text):
        name = unquote(href.split("?")[0].split("/")[0])
        m = re.search(r"\((\d+)\)\s*$", _strip_tags(label))
        out.append((name, int(m.group(1)) if m else 0))
    if out:
        _mm_singers.update(at=time.time(), list=out)
    return out


def _split_artists(artist: str) -> list[str]:
    parts = re.split(r"\s*(?:/|／|,|，|、|&|＆|×|\bx\b|\bfeat\.?|\bft\.?|\bwith\b)\s*", artist or "", flags=re.I)
    return [p.strip() for p in dict.fromkeys([artist.strip(), *parts]) if p and p.strip()]


async def _mm_resolve_singers(artist: str) -> list[str]:
    """歌曲里的歌手名 → 站内歌手名（可能多个）"""
    names = _split_artists(artist)
    if not names:
        return []
    try:
        singers = await _mm_singer_list()
    except Exception:  # noqa: BLE001
        return names[:3]
    found: list[str] = []
    for n in names:
        key = _mm_norm(n)
        if not key:
            continue
        exact = [s for s, _ in singers if _mm_norm(s) == key]
        fuzzy = [s for s, c in sorted(singers, key=lambda x: -x[1])
                 if len(key) >= 2 and (key in _mm_norm(s) or (len(_mm_norm(s)) >= 3 and _mm_norm(s) in key))]
        for s in exact + fuzzy[:3]:
            if s not in found:
                found.append(s)
    return found[:5]


def _title_score(song_title: str, cand_title: str) -> int:
    a, b = _mm_norm(song_title), _mm_norm(cand_title)
    if not a or not b:
        return 0
    if a == b:
        return 3
    # 去掉括号里的副标题再比（「夜に駆ける (Racing into the Night)」）
    a2 = _mm_norm(re.sub(r"[（(\[【].*?[)）\]】]", "", song_title))
    b2 = _mm_norm(re.sub(r"[（(\[【].*?[)）\]】]", "", cand_title))
    if a2 and a2 == b2:
        return 3
    if a in b or b in a or (a2 and b2 and (a2 in b2 or b2 in a2)):
        return 2
    return 0


async def marumaru_search(title: str, artist: str = "") -> list[dict]:
    if not artist.strip():
        raise SourceError("Marumaru 已停用站内歌名搜索，只能按歌手查找：请先在「歌曲信息」里填写歌手，"
                          "或直接粘贴 Marumaru 歌曲页链接")
    errors: list[str] = []
    try:
        singers = await _mm_resolve_singers(artist)
        songs: list[dict] = []
        for name in singers:
            for s in await _mm_singer_songs(name):
                if not any(x["url"] == s["url"] for x in songs):
                    songs.append(s)
        if songs:
            for s in songs:
                s["score"] = _title_score(title, s["title"])
                s["match"] = s["score"] > 0
            songs.sort(key=lambda s: -s["score"])
            return songs[:60]
        if not singers:
            errors.append(f"站内没有找到歌手「{artist}」")
    except Exception as e:  # noqa: BLE001
        errors.append(f"直连：{e}")
    # 直连不通时再试原项目 Worker（若以后部署了 /api/marumaru/*）
    try:
        data = await _proxy_json(f"/api/marumaru/search/{quote(title.strip() or artist.strip(), safe='')}?_t={_stamp()}", 25)
        items = data.get("results") or []
        if items:
            return items[:10]
    except Exception as e:  # noqa: BLE001
        errors.append(f"代理：{e}")
    if errors and not any(e.startswith("站内没有") for e in errors):
        raise SourceError("；".join(errors))
    return []


async def marumaru_lyric(url: str) -> dict:
    m = _MM_PLAY_RE.match((url or "").strip())
    if not m:
        raise SourceError("链接必须是 marumaru-x.com 的 japanese-song/play-xxx 歌曲页")
    path = m.group(1)
    errors: list[str] = []
    try:
        r = await _mm_get(path)
        if r.status_code == 200:
            data = parse_marumaru_lyric(r.text)
            if data["lines"]:
                data["url"] = f"{MARUMARU_BASE}/{path}"
                return data
            errors.append("页面未能解析出歌词")
        else:
            errors.append(f"直连 HTTP {r.status_code}")
    except Exception as e:  # noqa: BLE001
        errors.append(f"直连：{e}")
    try:
        data = await _proxy_json(f"/api/marumaru/lyric?url={quote(path, safe='')}", 25)
        if isinstance(data.get("lines"), list) and data["lines"]:
            return data
    except Exception as e:  # noqa: BLE001
        errors.append(f"代理：{e}")
    raise SourceError("Marumaru 歌词获取失败：" + "；".join(errors))


# ================================================================ PetitLyrics 逐字时间轴
async def petit_word_timing(title: str, artist: str = "") -> list[dict]:
    clean_artist = re.split(r"[,/&]| feat\.? ", artist or "", flags=re.I)[0].strip()
    for key_artist in dict.fromkeys([clean_artist, ""]):
        form = {"clientAppId": "p1110417", "lyricsType": "3", "terminalType": "10", "key_title": title}
        if key_artist:
            form["key_artist"] = key_artist
        try:
            r = await client().post("https://p0.petitlyrics.com/api/GetPetitLyricsData.php", data=form, timeout=12)
            if r.status_code >= 400:
                continue
            root = ET.fromstring(r.content)
            ltype = root.findtext(".//lyricsType")
            ldata = root.findtext(".//lyricsData")
            if ltype != "3" or not ldata:
                continue
            inner = ET.fromstring(base64.b64decode(ldata).decode("utf-8"))
            lines = []
            for line in inner.iter("line"):
                words = []
                for w in line.iter("word"):
                    txt = w.findtext("wordstring") or ""
                    if txt:
                        words.append({"starttime": int(w.findtext("starttime") or 0),
                                      "endtime": int(w.findtext("endtime") or 0), "text": txt})
                text = line.findtext("linestring") or ""
                if text or words:
                    lines.append({"text": text, "words": words})
            if lines:
                return lines
        except Exception:  # noqa: BLE001
            continue
    return []


# ================================================================ 翻译
async def translate_ja_zh(text: str) -> str:
    """日语 / 韩语 → 中文（含韩文时按韩语翻译）"""
    src = "ko" if re.search(r"[가-힣ㄱ-ㆎ]", text or "") else "ja"
    r = await client().get("https://api.mymemory.translated.net/get",
                           params={"q": text, "langpair": f"{src}|zh-CN"}, timeout=12)
    r.raise_for_status()
    return ((r.json() or {}).get("responseData") or {}).get("translatedText", "") or ""


def dumps(obj) -> str:  # 调试用
    return json.dumps(obj, ensure_ascii=False)


# ================================================================ 封面（联网查找）
async def _download_image(url: str) -> tuple[bytes, str] | None:
    from .cover import sniff_image
    r = await client().get(url, timeout=15)
    if r.status_code >= 400:
        return None
    mime = sniff_image(r.content)
    return (r.content, mime) if mime else None


def _norm(s: str) -> str:
    return re.sub(r"[\s　・･\-－—~〜()（）\[\]【】「」『』'\"!！?？.,，。]+", "", s or "").lower()


async def fetch_cover(title: str, artist: str = "") -> tuple[bytes, str, str] | None:
    """按歌名 / 歌手联网查找专辑封面：网易云 → iTunes。返回 (图片字节, mime, 来源)。"""
    q = " ".join(x for x in (title, artist) if x).strip()
    if not q:
        return None
    nt, na = _norm(title), _norm(artist.split("/")[0] if artist else "")

    def good(t: str, a: str) -> bool:
        return (_norm(t) == nt or nt in _norm(t)) and (not na or na in _norm(a))

    # 1) 网易云 cloudsearch（返回 al.picUrl）
    try:
        r = await client().get("https://music.163.com/api/cloudsearch/pc",
                               params={"s": q, "type": 1, "limit": 8, "offset": 0},
                               headers={"Referer": "https://music.163.com/"}, timeout=10)
        songs = ((r.json() or {}).get("result") or {}).get("songs") or []
        songs.sort(key=lambda s: 0 if good(s.get("name", ""), " ".join(a.get("name", "") for a in s.get("ar") or [])) else 1)
        for s in songs[:3]:
            url = ((s.get("al") or {}).get("picUrl") or "")
            if url:
                img = await _download_image(url.replace("http://", "https://") + "?param=600y600")
                if img:
                    return img[0], img[1], "网易云"
    except Exception:  # noqa: BLE001
        pass
    # 2) iTunes Search API
    try:
        r = await client().get("https://itunes.apple.com/search",
                               params={"term": q, "entity": "song", "limit": 8, "country": "jp"}, timeout=10)
        items = (r.json() or {}).get("results") or []
        items.sort(key=lambda s: 0 if good(s.get("trackName", ""), s.get("artistName", "")) else 1)
        for it in items[:3]:
            url = it.get("artworkUrl100") or ""
            if url:
                img = await _download_image(url.replace("100x100bb", "600x600bb"))
                if img:
                    return img[0], img[1], "iTunes"
    except Exception:  # noqa: BLE001
        pass
    return None
