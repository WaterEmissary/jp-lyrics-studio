"""后端冒烟测试：python -m pytest tests -q   （需要 pip install pytest）"""
import os
import tempfile

os.environ["JLS_DATA_DIR"] = tempfile.mkdtemp(prefix="jls-test-")

from fastapi.testclient import TestClient  # noqa: E402

from server import lrc  # noqa: E402
from server.app import app  # noqa: E402

LRC = """[ti:テスト]
[ar:歌手]
[00:01.00]風に触った中で
[00:01.00]在风中触碰
[00:05.50]君の声が聞こえた
[00:10.00]風に触った中で
"""


def test_parse_lrc_bilingual_and_ends():
    lines, meta, timeline = lrc.parse_lrc(LRC)
    assert timeline == "synced"
    assert meta["ti"] == "テスト"
    assert [l["text"] for l in lines] == ["風に触った中で", "君の声が聞こえた", "風に触った中で"]
    assert lines[0]["zh"] == "在风中触碰"
    assert lines[0]["end"] == 5.5 and lines[-1]["end"] is None


def test_parse_plain_text_is_synthetic():
    lines, _, timeline = lrc.parse_lrc("一行目\n二行目")
    assert timeline == "synthetic"
    assert [l["time"] for l in lines] == [0, 4]


def test_song_edit_history_and_revert():
    c = TestClient(app)
    song = c.post("/api/songs", data={"lrc": LRC}).json()
    assert song["title"] == "テスト" and len(song["lines"]) == 3
    l0, _, l2 = song["lines"]
    words = [{"t": "風に触った", "k": "かぜにさわった", "r": "kaze ni sawatta"}, {"t": "中で", "k": "なかで", "r": "naka de"}]
    # 同一次操作改两行（副歌同步）→ 同组历史
    r = c.put(f"/api/songs/{song['id']}/lines", json={
        "lines": [{"id": l0["id"], "words": words, "wordsEdited": True}, {"id": l2["id"], "words": words, "wordsEdited": True}],
        "record": True, "kind": "merge"}).json()
    assert len(r["updated"]) == 2
    hist = c.get(f"/api/songs/{song['id']}/history").json()
    assert len(hist) == 2 and hist[0]["group"] == hist[1]["group"]
    reverted = c.post(f"/api/songs/{song['id']}/history/{hist[0]['id']}/revert").json()
    assert all(not ln.get("wordsEdited") for ln in reverted["lines"])


def test_replace_lyrics_keeps_edits():
    c = TestClient(app)
    song = c.post("/api/songs", data={"lrc": LRC}).json()
    lid = song["lines"][1]["id"]
    c.put(f"/api/songs/{song['id']}/lines", json={"lines": [{"id": lid, "words": [{"t": "君の声が聞こえた", "k": "", "r": ""}], "wordsEdited": True}], "record": True})
    new = c.post(f"/api/songs/{song['id']}/lyrics", json={"lrc": "[00:02.00]君の声が聞こえた\n[00:04.00]新しい", "keepEdits": True}).json()
    assert new["lines"][0]["id"] == lid and new["lines"][0]["wordsEdited"] is True
    assert new["lines"][1]["words"] is None


def test_audio_upload_and_range():
    c = TestClient(app)
    song = c.post("/api/songs", data={"title": "a"}, files={"audio": ("x.mp3", b"ID3" + b"\0" * 5000, "audio/mpeg")}).json()
    assert song["audio"]["mime"] == "audio/mpeg"
    r = c.get(f"/api/songs/{song['id']}/audio", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and len(r.content) == 10


def test_delete_song_cascades():
    c = TestClient(app)
    song = c.post("/api/songs", data={"lrc": LRC}, files={"audio": ("x.mp3", b"ID3" + b"\0" * 100, "audio/mpeg")}).json()
    lid = song["lines"][0]["id"]
    c.put(f"/api/songs/{song['id']}/lines", json={"lines": [{"id": lid, "zh": "x"}], "record": True})
    from server import storage
    path = storage.audio_path(storage.get_song(song["id"]))
    assert path and path.exists()
    assert c.delete(f"/api/songs/{song['id']}").status_code == 200
    assert not path.exists()
    assert storage.get_history(song["id"]) == []
    assert c.get(f"/api/songs/{song['id']}").status_code == 404


def test_migrate_legacy_json(tmp_path, monkeypatch):
    """旧版 data/songs/<id>/song.json 存储在首次启动时迁移到 SQLite"""
    import json
    from server import storage
    legacy = tmp_path / "songs" / "261112-abcdef"
    legacy.mkdir(parents=True)
    (legacy / "audio.mp3").write_bytes(b"ID3data")
    (legacy / "song.json").write_text(json.dumps({
        "id": "261112-abcdef", "title": "旧歌", "artist": "", "source": "local", "timeline": "synced",
        "audio": {"file": "audio.mp3", "mime": "audio/mpeg", "size": 7, "name": "a.mp3"},
        "lines": [{"id": "l_1", "time": 1.0, "end": None, "text": "テスト", "zh": "", "words": None}],
    }, ensure_ascii=False), encoding="utf-8")
    (legacy / "history.jsonl").write_text(json.dumps({"id": "h_x", "ts": 1, "lineId": "l_1", "kind": "edit",
                                                      "summary": "s", "before": None, "after": None}) + "\n", encoding="utf-8")
    (tmp_path / "settings.json").write_text('{"layout": "inline"}', encoding="utf-8")
    storage.close()
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "studio.db")
    monkeypatch.setattr(storage, "AUDIO_DIR", tmp_path / "audio")
    try:
        storage.init()
        song = storage.get_song("261112-abcdef")
        assert song["title"] == "旧歌" and song["lines"][0]["text"] == "テスト"
        assert storage.audio_path(song).read_bytes() == b"ID3data"
        assert storage.get_history("261112-abcdef")[0]["id"] == "h_x"
        assert storage.get_settings()["layout"] == "inline"
        assert not (tmp_path / "songs").exists() and (tmp_path / "_legacy_json_backup").exists()
    finally:
        storage.close()


def test_song_order_and_new_song_on_top():
    c = TestClient(app)
    a = c.post("/api/songs", data={"title": "A", "lrc": LRC}).json()
    b = c.post("/api/songs", data={"title": "B", "lrc": LRC}).json()
    ids = [s["id"] for s in c.get("/api/songs").json()]
    assert ids.index(b["id"]) < ids.index(a["id"])  # 新歌在最上面
    new_order = [a["id"], b["id"]] + [i for i in ids if i not in (a["id"], b["id"])]
    res = c.put("/api/songs/order", json={"ids": new_order}).json()
    assert [s["id"] for s in res][:2] == [a["id"], b["id"]]
    assert [s["id"] for s in c.get("/api/songs").json()][:2] == [a["id"], b["id"]]


def test_audio_version_changes_on_reupload():
    c = TestClient(app)
    song = c.post("/api/songs", data={"title": "v"}, files={"audio": ("x.mp3", b"ID3" + b"\0" * 10, "audio/mpeg")}).json()
    v1 = next(s for s in c.get("/api/songs").json() if s["id"] == song["id"])["audioVersion"]
    import time as _t
    _t.sleep(1.1)
    c.put(f"/api/songs/{song['id']}/audio", files={"audio": ("y.mp3", b"ID3" + b"\0" * 10, "audio/mpeg")})
    v2 = next(s for s in c.get("/api/songs").json() if s["id"] == song["id"])["audioVersion"]
    assert v1 and v2 and v1 != v2


def test_vocab_follows_edits_and_notes():
    c = TestClient(app)
    song = c.post("/api/songs", data={"title": "voc", "lrc": "[00:01.00]君の声が聞こえた\n[00:03.00]裏切りは暗いまま"}).json()
    l0, l1 = song["lines"]
    c.put(f"/api/songs/{song['id']}/lines", json={"lines": [
        {"id": l0["id"], "words": [{"t": "君の", "k": "きみの", "r": "kimi no"}, {"t": "声が", "k": "こえが", "r": "koe ga"},
                                   {"t": "聞こえた", "k": "きこえた", "r": "kikoeta"}]},
        {"id": l1["id"], "words": [{"t": "裏切りは", "k": "うらぎりは", "r": "uragiri wa"}, {"t": "暗い", "k": "くらい", "r": "kurai"},
                                   {"t": "まま", "k": "まま", "r": "mama"}]}], "record": False})
    entries = {e["t"]: e for e in c.get(f"/api/vocab?song={song['id']}").json()["entries"]}
    assert set(entries) == {"君", "声", "聞こえた", "裏切り", "暗い", "まま"}
    assert entries["裏切り"]["k"] == "うらぎり" and entries["裏切り"]["r"] == "uragiri"
    # 用户改读音 → 单词本跟随
    c.put(f"/api/songs/{song['id']}/lines", json={"lines": [
        {"id": l0["id"], "words": [{"t": "君の", "k": "あなたの", "r": "anata no"}, {"t": "声が", "k": "こえが", "r": "koe ga"},
                                   {"t": "聞こえた", "k": "きこえた", "r": "kikoeta"}], "wordsEdited": True}], "record": True})
    entries = {e["t"]: e for e in c.get(f"/api/vocab?song={song['id']}").json()["entries"]}
    assert entries["君"]["k"] == "あなた" and entries["君"]["edited"]
    # 释义：手动的不会被机翻覆盖
    c.put("/api/vocab/notes", json={"items": [{"surface": "君", "meaning": "你", "source": "user"}]})
    c.put("/api/vocab/notes", json={"items": [{"surface": "君", "meaning": "君主", "source": "auto"}]})
    entries = {e["t"]: e for e in c.get("/api/vocab?song=all").json()["entries"]}
    assert entries["君"]["meaning"] == "你" and entries["君"]["meaningSource"] == "user"


def test_upgrade_v1_database(tmp_path, monkeypatch):
    """v1 数据库（没有 sort_order 列）启动时自动升级，原有歌曲按最近打开排序"""
    import sqlite3
    from server import storage
    db = tmp_path / "studio.db"
    conn = sqlite3.connect(db)
    v1_schema = storage.SCHEMA.replace(",\n  sort_order     REAL                            -- 曲库手动排序（小的在前），v2 新增", "")
    conn.executescript(v1_schema)
    conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    conn.execute("INSERT INTO songs(id, title, last_opened_at) VALUES ('a', 'old', 1), ('b', 'recent', 2)")
    conn.commit()
    conn.close()
    storage.close()
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "DB_PATH", db)
    monkeypatch.setattr(storage, "AUDIO_DIR", tmp_path / "audio")
    try:
        storage.init()
        assert [s["id"] for s in storage.list_songs()] == ["b", "a"]
    finally:
        storage.close()


def test_categories_and_membership():
    c = TestClient(app)
    s1 = c.post("/api/songs", data={"title": "c1", "lrc": LRC}).json()
    s2 = c.post("/api/songs", data={"title": "c2", "lrc": LRC}).json()
    cat = c.post("/api/categories", json={"name": "练习中"}).json()
    c.post(f"/api/categories/{cat['id']}/songs", json={"songIds": [s1["id"], s2["id"]]})
    cats = {x["id"]: x for x in c.get("/api/categories").json()}
    assert cats[cat["id"]]["count"] == 2
    c.put(f"/api/songs/{s2['id']}/categories", json={"ids": []})
    songs = {s["id"]: s for s in c.get("/api/songs").json()}
    assert songs[s1["id"]]["categories"] == [cat["id"]] and songs[s2["id"]]["categories"] == []
    c.patch(f"/api/categories/{cat['id']}", json={"name": "已学会"})
    assert any(x["name"] == "已学会" for x in c.get("/api/categories").json())
    c.delete(f"/api/categories/{cat['id']}")
    assert c.get(f"/api/songs/{s1['id']}").status_code == 200  # 删分类不删歌
    assert all(x["id"] != cat["id"] for x in c.get("/api/categories").json())


def _id3_with_cover(img: bytes) -> bytes:
    import struct
    body = b"\x00" + b"image/jpeg\x00" + b"\x03" + b"\x00" + img
    frame = b"APIC" + struct.pack(">I", len(body)) + b"\x00\x00" + body
    size = len(frame)
    syncsafe = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F])
    return b"ID3\x03\x00\x00" + syncsafe + frame + b"\xff\xfb" + b"\0" * 200


def test_embedded_cover_and_manual_cover():
    c = TestClient(app)
    jpg = b"\xff\xd8\xff\xe0" + b"\0" * 50
    song = c.post("/api/songs", data={"title": "cv"}, files={"audio": ("x.mp3", _id3_with_cover(jpg), "audio/mpeg")}).json()
    summary = next(s for s in c.get("/api/songs").json() if s["id"] == song["id"])
    assert summary["coverVersion"]
    r = c.get(f"/api/songs/{song['id']}/cover")
    assert r.status_code == 200 and r.content == jpg and r.headers["content-type"] == "image/jpeg"
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 30
    c.put(f"/api/songs/{song['id']}/cover", files={"image": ("c.png", png, "image/png")})
    assert c.get(f"/api/songs/{song['id']}/cover").content == png
    assert c.get(f"/api/songs/{song['id']}").json()["cover"]["source"] == "user"
    c.delete(f"/api/songs/{song['id']}/cover")
    assert c.get(f"/api/songs/{song['id']}/cover").status_code == 404


def test_line_focus_flag():
    c = TestClient(app)
    song = c.post("/api/songs", data={"lrc": LRC}).json()
    lid = song["lines"][1]["id"]
    c.put(f"/api/songs/{song['id']}/lines", json={"lines": [{"id": lid, "focus": True}], "record": False})
    lines = c.get(f"/api/songs/{song['id']}").json()["lines"]
    assert [ln["focus"] for ln in lines] == [False, True, False]


def test_korean_bilingual_lrc_merges_translation():
    from server.lrc import parse_lrc
    lines, _, tl = parse_lrc("[00:01.53]날 찾는 것 같아\n[00:01.53]好像在找我\n[00:12.24]아득히 손을 내미는 너\n")
    assert tl == "synced" and len(lines) == 2
    assert lines[0]["text"] == "날 찾는 것 같아" and lines[0]["zh"] == "好像在找我"


def test_hangul_romanization_js():
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if not node:
        import pytest
        pytest.skip("没有 node，跳过前端韩语罗马字单测")
    ver = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip().lstrip("v")
    if int((ver.split(".") or ["0"])[0] or 0) < 22:
        import pytest
        pytest.skip(f"node {ver} 太旧（需要 ≥ 22 才能直接加载前端 ES 模块）")
    root = Path(__file__).resolve().parent.parent
    r = subprocess.run([node, str(root / "tests" / "test_hangul.mjs")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


MM_SINGER_PAGE = """<div>查詢到符合或類似於「Reol」的資料，共有 2 筆</div>
<div class="card-body" style="padding:0.5rem 1rem;">
  <h2 lang="ja" class="card-title name line-clamp font-jp1 size-16"><a href="japanese-song/play-72r9mv45oz" target="_blank" title="DEAD CENTER feat. LiSA">DEAD CENTER feat. LiSA</a></h2>
  <h3 lang="ja" class="card-subtitle singer line-clamp font-jp2 size-12">Reol</h3>
</div>
<div class="card-body" style="padding:0.5rem 1rem;">
  <h2 lang="ja" class="card-title name line-clamp font-jp1 size-16"><a href="japanese-song/play-abc123" target="_blank" title="ギミアブレスタッナウ">ギミアブレスタッナウ</a></h2>
  <h3 lang="ja" class="card-subtitle singer line-clamp font-jp2 size-12">Reol</h3>
</div>"""

MM_LYRIC_PAGE = """<h2 lang="ja" class="card-title font-jp1 line-clamp-2 size-20 size-lg-30" style="color:#fff;">星のダイアローグ</h2>
<ul id="lyrics-list"><li id="lyrics-359935" class="mr-lyrics-list" data-num="1">
  <div class="lyrics-source-display">
    <p lang="ja" class="lyrics-source font-jp1 no-line-height notranslate">あの<ruby><rb>星</rb><rt>ほし</rt></ruby>を<ruby><rb>掴</rb><rt>つか</rt></ruby>むのはだあれ?</p>
  </div>
  <p lang="zh-Hant" class="lyrics-translate-zh font-zh2 mt-1 translate-zh" style="">抓住那顆星的人是誰?</p>
  <p lang="en" class="lyrics-translate-en font-en1 mt-1 size-14 translate-en" style="">Who is the one to grasp that star?</p>
</li></ul>"""


def test_marumaru_parsers_and_title_match():
    from server import online
    cards = online.parse_marumaru_cards(MM_SINGER_PAGE)
    assert [c["title"] for c in cards] == ["DEAD CENTER feat. LiSA", "ギミアブレスタッナウ"]
    assert cards[0]["url"] == "https://www.marumaru-x.com/japanese-song/play-72r9mv45oz" and cards[0]["artist"] == "Reol"
    data = online.parse_marumaru_lyric(MM_LYRIC_PAGE)
    assert data["title"] == "星のダイアローグ" and data["lineCount"] == 1
    assert "<ruby><rb>星</rb><rt>ほし</rt></ruby>" in data["lines"][0]["ja"] and data["lines"][0]["zh"] == "抓住那顆星的人是誰?"
    assert online._title_score("夜に駆ける (Racing into the Night)", "夜に駆ける") == 3
    assert online._title_score("ＭＯＮＳＴＥＲ", "MONSTER") == 3
    assert online._title_score("LOUDER", "夜に駆ける") == 0
    assert online._split_artists("Reol / 梅とら")[1:] == ["Reol", "梅とら"]
    assert online._MM_PLAY_RE.match("https://www.marumaru-x.com/japanese-song/play-q9oqlgp6n4").group(1) == "japanese-song/play-q9oqlgp6n4"
    assert online._MM_PLAY_RE.match("https://evil.example.com/japanese-song/play-x") is None


def test_marumaru_search_by_singer(monkeypatch):
    import asyncio
    import httpx
    from server import online
    singer_list = '<li><a lang="ja" href="/japanese-song/search-singer/Reol" class="font-jp1">Reol (2)</a></li>'

    async def fake_get(path, timeout=20.0):
        if path.endswith("singer-list"):
            return httpx.Response(200, text=singer_list, request=httpx.Request("GET", "http://x"))
        if "search-singer/Reol" in path:
            return httpx.Response(200, text=MM_SINGER_PAGE, request=httpx.Request("GET", "http://x"))
        return httpx.Response(404, text="", request=httpx.Request("GET", "http://x"))

    monkeypatch.setattr(online, "_mm_get", fake_get)
    online._mm_singers.update(at=0.0, list=[])
    res = asyncio.run(online.marumaru_search("ギミアブレスタッナウ", "Reol / 梅とら"))
    assert res[0]["title"] == "ギミアブレスタッナウ" and res[0]["match"] is True
    assert res[1]["match"] is False
    try:
        asyncio.run(online.marumaru_search("x", ""))
        raise AssertionError("无歌手时应提示")
    except online.SourceError as e:
        assert "歌手" in str(e)


def test_create_song_with_enriched_lines_and_rebind_ruby():
    import json as _json
    c = TestClient(app)
    lines = [{"time": 1, "text": "風に触った中で", "ruby": "<ruby>風<rt>かぜ</rt></ruby>に触った中で", "zh": "在风中"},
             {"time": 5, "text": "君の声", "zh": ""}]
    song = c.post("/api/songs", data={"title": "t", "artist": "a", "lines": _json.dumps(lines), "timeline": "synced"}).json()
    assert song["timeline"] == "synced" and len(song["lines"]) == 2
    assert song["lines"][0]["ruby"].startswith("<ruby>") and song["lines"][0]["zh"] == "在风中"
    # 已分析过的行（words 已缓存）绑定带新注音的歌词：不沿用旧分词，交给前端按新注音重新分析
    lid = song["lines"][1]["id"]
    c.put(f"/api/songs/{song['id']}/lines", json={"lines": [{"id": lid, "words": [{"t": "君の声", "k": "きみのこえ", "r": "kimi no koe"}]}], "record": False})
    c.post(f"/api/songs/{song['id']}/lyrics", json={"lines": [
        {"time": 1, "text": "風に触った中で"}, {"time": 5, "text": "君の声", "ruby": "<ruby>君<rt>きみ</rt></ruby>の声"}]}).json()
    again = c.get(f"/api/songs/{song['id']}").json()["lines"]
    assert again[1]["id"] == lid and again[1]["ruby"].startswith("<ruby>君") and not again[1].get("words")
    assert again[0]["ruby"].startswith("<ruby>風")   # 新歌词没带注音的行保留旧注音


def test_staged_upload_adopted_by_create_song():
    from server import storage
    c = TestClient(app)
    body = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\xff\xfb" + b"\0" * 4000
    staged = c.post("/api/uploads", files={"audio": ("歌.mp3", body, "audio/mpeg")}).json()
    token = staged["token"]
    assert staged["size"] == len(body) and (storage.UPLOAD_DIR / f"{token}.bin").exists()
    song = c.post("/api/songs", data={"title": "pre", "lrc": LRC, "audioToken": token}).json()
    assert song["audio"]["size"] == len(body) and song["audio"]["name"] == "歌.mp3"
    assert not (storage.UPLOAD_DIR / f"{token}.bin").exists()          # 文件被移走，不是复制
    assert c.get(f"/api/songs/{song['id']}/audio").content == body
    # 同一个 token 不能再用；无效 token 不会留下空歌曲
    before = len(c.get("/api/songs").json())
    r = c.post("/api/songs", data={"title": "again", "audioToken": token})
    assert r.status_code == 400 and len(c.get("/api/songs").json()) == before
    # 放弃导入：丢弃预先上传的文件
    t2 = c.post("/api/uploads", files={"audio": ("b.mp3", body, "audio/mpeg")}).json()["token"]
    c.delete(f"/api/uploads/{t2}")
    assert not (storage.UPLOAD_DIR / f"{t2}.bin").exists()
    assert c.post("/api/uploads", files={"audio": ("x.txt", b"hi", "text/plain")}).status_code == 400
