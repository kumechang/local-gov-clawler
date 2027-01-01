import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import select_unread_pages as sp  # noqa: E402


def _page(url, title, text, kind="facility", role="facility", sha="x"):
    return {"url": url, "title": title, "text": text, "text_len": len(text), "kind": kind, "role": role, "sha256": sha, "code": "11201", "name": "テスト市", "prefecture": "テスト県", "route": "r"}


def test_stage_splits_title_and_count():
    assert sp.stage(_page("https://x/a", "グラウンドゴルフ大会", "本文")) == "A"
    assert sp.stage(_page("https://x/a", "公園", "グラウンドゴルフ グランドゴルフ グラウンド・ゴルフ")) == "A"
    assert sp.stage(_page("https://x/a", "公園", "グラウンドゴルフができます")) == "C"
    assert sp.stage(_page("https://x/a", "公園", "なし")) == "語なし"


def test_score_prefers_facility_titles_and_penalizes_minutes():
    good, _ = sp.score(_page("https://x/shisetsu/a", "中央公園運動広場", "施設案内\nグラウンドゴルフ | 可\n" + "あ" * 400))
    bad, f = sp.score(_page("https://x/a", "審議会の議事録", "あ" * 400 + "グラウンドゴルフ", kind="other", role="listing"))
    assert good > bad
    assert f["negative"]


def test_select_skips_read_dup_and_caps_per_municipality():
    pages = {}
    for i in range(5):
        u = f"https://x/{i}"
        pages[u] = _page(u, f"運動場{i}", "グラウンドゴルフ可 " + "あ" * 400, sha=f"s{i}")
    pages["https://x/dup"] = _page("https://x/dup", "運動場の複製", "グラウンドゴルフ可 " + "あ" * 400, sha="s0")
    pages["https://x/a"] = _page("https://x/a", "グラウンドゴルフ大会", "本文")  # A段
    chosen, rows = sp.select(pages, {"https://x/1"}, top=10, per_municipality=3)
    urls = [r["url"] for r in chosen]
    assert "https://x/1" not in urls and "https://x/a" not in urls  # 読み済み・A段は対象外
    assert len(chosen) == 3  # 1自治体3ページまで
    assert sum(1 for r in rows if r["selected"] == "dup") <= 1
    assert [r["rank"] for r in chosen] == [1, 2, 3]


def test_read_urls_and_stored_pages(tmp_path):
    d = tmp_path / "survey" / "grandgolf" / "weekly_ev_a" / "_pagetext" / "11"
    d.mkdir(parents=True)
    (d / "11201.json").write_text(json.dumps({"municipality": {"code": "11201", "name": "テスト市", "prefecture": "テスト県"}, "pages": [{"url": "https://x/1", "title": "t", "text": "グラウンドゴルフ", "text_len": 8}]}, ensure_ascii=False), encoding="utf-8")
    ex = tmp_path / "extract" / "grandgolf"
    ex.mkdir(parents=True)
    (ex / "11201.json").write_text(json.dumps({"documents": [{"pdf_url": "https://x/1"}]}), encoding="utf-8")
    assert sp.read_urls(ex) == {"https://x/1"}
    assert set(sp.stored_pages(tmp_path / "survey" / "grandgolf")) == {"https://x/1"}
