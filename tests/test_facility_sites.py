"""体育施設サイトの台帳と巡回(D-186)のテスト。モックだけ。実サイトには接続しない。"""
import json
import re

from conftest import make_fetcher
from localgov_crawler import facility_sites as fs
from localgov_crawler import facility_survey as fv
from localgov_crawler import survey as sv
from localgov_crawler.municipalities import Municipality

M = Municipality("13210", "小金井市", "小金井市", "13", "東京都", "city", "municipality", "", "https://www.city.example.jp/", "", "")
SPEC = sv.KeywordSpec("grandgolf", "グラウンドゴルフ", [re.compile(r"グラウ?ンド[\s・･\-ー]*ゴルフ")])
HTML = "text/html; charset=utf-8"


def page(title, body, nav=""):
    return (200, HTML, f"<html><head><title>{title}</title></head><body>{nav}<main>{body}</main></body></html>")


def test_survey_records_external_links_and_does_not_spend_slots_on_national_orgs():
    sports = page("スポーツ施設", '<a href="/f/1">中央運動場</a>'
                  '<a href="https://gym.example.jp/">小金井市総合体育館(指定管理者運営) (外部サイト)</a>'
                  '<a href="https://www.toto-growing.com/">スポーツくじ 協会</a>'
                  '<a href="https://twitter.com/koganei">公式 X</a>'
                  '<a href="https://shisetsu.example.jp/yoyaku/">体育館の予約システム</a>')
    routes = {"/robots.txt": (404, "text/plain", ""), "/sports/": sports, "/f/1": page("中央運動場", "<p>運動場です</p>"), "/": page("小金井市スポーツ施設", "<p>体育館のご案内</p>")}
    r = {"nav_links": [], "genre_entrypoints": [{"selected": None, "candidates": [dict(url="https://www.city.example.jp/sports/", text="スポーツ施設", kind="sports_pure", score=20)]}]}
    f = make_fetcher(routes)
    out = sv.survey_municipality(M, r, f, SPEC, sv.SurveyConfig(route="t", follow_external=True, retry_wait=0))
    links = {l["url"]: l for l in out["external_links"]}
    assert links["https://gym.example.jp/"]["followed"] is True and links["https://gym.example.jp/"]["parent"].endswith("/sports/")
    assert not any("toto-growing" in u or "twitter" in u or "yoyaku" in u for u in links)  # 全国組織・SNS・予約は記録しない
    assert not any("toto-growing" in q["url"] or "yoyaku" in q["url"] for q in out["requests"])  # 取りにも行かない
    assert any(p["role"] == "external" and p["external_host"] == "gym.example.jp" for p in out["pages"])


def test_external_links_are_not_recorded_when_follow_external_is_off():
    sports = page("スポーツ施設", '<a href="https://gym.example.jp/">体育館</a>')
    r = {"nav_links": [], "genre_entrypoints": [{"selected": None, "candidates": [dict(url="https://www.city.example.jp/sports/", text="スポーツ施設", kind="sports_pure", score=20)]}]}
    out = sv.survey_municipality(M, r, make_fetcher({"/robots.txt": (404, "text/plain", ""), "/sports/": sports}), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert "external_links" not in out


def _survey(code, name, pages=(), links=()):
    return {"municipality": {"code": code, "name": name, "prefecture": "x"}, "pages": list(pages), "external_links": list(links)}


def test_registry_merges_visited_pages_and_links_by_host_and_classifies():
    visited = {"url": "https://gym.example.jp/", "role": "external", "external_host": "gym.example.jp", "depth": 0, "title": "小金井市総合体育館", "link_text": "総合体育館", "parent": "https://c/p", "ext_hit": False}
    s1 = _survey("13210", "小金井市", [visited, dict(visited, url="https://gym.example.jp/school/", depth=1)])
    s2 = _survey("13211", "小平市", links=[{"url": "https://gym.example.jp/kodaira/", "text": "小平の体育館", "parent": "https://c2/p", "role": "listing", "followed": True},
                                          {"url": "https://ops.example.jp/", "text": "指定管理者ホームページ", "parent": "https://c2/p", "role": "listing", "followed": True},
                                          {"url": "https://club.example.jp/", "text": "グラウンドゴルフ協会", "parent": "https://c2/p", "role": "listing", "followed": True},
                                          {"url": "https://www.toto-growing.com/", "text": "スポーツくじ", "parent": "https://c2/p", "role": "listing", "followed": False}])
    reg = fs.build_registry([s1, s2])
    by = {x["host"]: x for x in reg["sites"]}
    assert set(by) == {"gym.example.jp", "ops.example.jp", "club.example.jp"} and reg["denied_hosts"] == 1
    assert by["gym.example.jp"]["class"] == "facility" and by["gym.example.jp"]["crawl"]
    assert [m["code"] for m in by["gym.example.jp"]["municipalities"]] == ["13210", "13211"]
    assert sorted(e["municipality_code"] for e in by["gym.example.jp"]["entries"]) == ["13210", "13211"]  # 入口は自治体ごと
    assert by["ops.example.jp"]["class"] == "operator" and by["ops.example.jp"]["crawl"]
    assert by["club.example.jp"]["class"] == "association" and not by["club.example.jp"]["crawl"]  # 協会は施設サイトの巡回対象にしない
    assert fs.build_registry([s2, s1]) == reg  # 入れる順番に依存しない(変わらないファイルを書き換えない)


def test_select_sites_by_prefecture_and_hash_shards_never_share_a_host():
    reg = {"sites": [{"host": f"h{i}.example.jp", "crawl": True, "class": "facility", "municipalities": [{"code": "13210", "name": "a"}, {"code": "27100", "name": "b"}],
                      "entries": [{"url": f"https://h{i}.example.jp/", "municipality_code": "13210"}, {"url": f"https://h{i}.example.jp/o", "municipality_code": "27100"}]} for i in range(30)]
                    + [{"host": "osaka-only.example.jp", "crawl": True, "class": "facility", "municipalities": [{"code": "27100", "name": "b"}], "entries": [{"url": "https://osaka-only.example.jp/", "municipality_code": "27100"}]},
                       {"host": "assoc.example.jp", "crawl": False, "class": "association", "municipalities": [{"code": "13210", "name": "a"}], "entries": [{"url": "https://assoc.example.jp/", "municipality_code": "13210"}]}]}
    tokyo = fs.select_sites(reg, "13")
    assert len(tokyo) == 30 and all(e["municipality_code"].startswith("13") for s in tokyo for e in s["entries"])  # 他県の入口は外す。大阪だけのホスト・協会は入らない
    shards = [{s["host"] for s in fs.select_sites(reg, "13", (i, 4))} for i in range(4)]
    assert sum(len(x) for x in shards) == 30 and len(set().union(*shards)) == 30  # どのホストも、ちょうど1つのシャードに入る


def _site(entry="https://gym.example.jp/"):
    return {"host": "gym.example.jp", "class": "facility", "municipalities": [{"code": "13210", "name": "小金井市"}], "entries": [{"url": entry, "link_text": "体育館", "municipality_code": "13210"}]}


def test_survey_site_follows_facility_pages_saves_keyword_text_and_respects_rules():
    routes = {
        "/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /secret/\n"),
        "/": page("小金井体育館", '<a href="/school/">教室案内</a><a href="/news/">お知らせ</a><a href="/yoyaku/">施設予約</a><a href="/secret/x">施設の内部資料</a><a href="/privacy/">個人情報</a><a href="https://other.example.jp/">教室の外部</a><a href="/doc.pdf">グラウンドゴルフ大会要項</a>'),
        "/school/": page("教室案内", "<p>卓球教室、ヨガ教室</p><a href='/school/gg'>グラウンド・ゴルフ体験会</a>"),
        "/school/gg": page("グラウンド・ゴルフ体験会", "<p>グラウンド・ゴルフ体験会を開催します。</p>"),
        "/news/": page("お知らせ", "<p>休館日のお知らせ</p>"),
        "/yoyaku/": page("予約", "グラウンドゴルフ"),
        "/secret/x": page("秘密", "グラウンドゴルフ"),
        "/privacy/": page("個人情報", "グラウンドゴルフ"),
    }
    out = fv.survey_site(_site(), make_fetcher(routes), [SPEC], fv.SiteConfig(route="t", retry_wait=0))
    assert out["outcome"] == "surveyed" and out["found"] and out["hit_keywords"] == ["grandgolf"]
    urls = {p["url"].replace("https://gym.example.jp", "") for p in out["pages"] if p["fetched"]}
    assert urls == {"/", "/school/", "/school/gg", "/news/"}
    requested = [q["url"] for q in out["requests"]]
    assert not any("yoyaku" in u or "secret" in u or "other.example.jp" in u for u in requested)  # 予約・robots不許可・他ホストには行かない
    assert out["robots_skipped"] >= 1
    hit_pages = {p["url"].replace("https://gym.example.jp", ""): p for p in out["pages"] if p.get("hit_keywords")}
    assert set(hit_pages) == {"/", "/school/", "/school/gg"}  # 本文・リンク文言にワードがあるページ。お知らせ(休館日)には無い
    texts = {t["url"].replace("https://gym.example.jp", ""): t for t in out["page_texts"]}
    assert set(texts) == set(hit_pages) and "グラウンド・ゴルフ体験会を開催" in texts["/school/gg"]["text"] and texts["/school/gg"]["keywords"] == ["grandgolf"]
    assert any(l["url"].endswith("/doc.pdf") for l in out["pdf_link_hits"])  # PDFは読まないが、リンク文言にワードがあれば記録する


def test_survey_site_robots_unreachable_fetches_nothing_and_page_caps_hold():
    out = fv.survey_site(_site(), make_fetcher({"/robots.txt": (503, "text/plain", "")}), [SPEC], fv.SiteConfig(route="t", retry_wait=0))
    assert out["outcome"] == "fetch_failed" and out["failure_class"] == "robots_unreachable" and not out["pages"]
    many = {"/robots.txt": (404, "text/plain", ""), "/": page("体育館", "".join(f'<a href="/p{i}">施設{i}</a>' for i in range(60)))}
    many.update({f"/p{i}": page(f"施設{i}", "x") for i in range(60)})
    out = fv.survey_site(_site(), make_fetcher(many), [SPEC], fv.SiteConfig(route="t", max_pages_per_entry=10, retry_wait=0))
    assert len([p for p in out["pages"] if p["fetched"]]) == 10 and out["stopped"] == "max_pages"


def test_write_merge_and_host_compliance(tmp_path):
    routes = {"/robots.txt": (404, "text/plain", ""), "/": page("体育館", '<a href="/a">施設案内</a>'), "/a": page("施設案内", "<p>グラウンドゴルフ</p>")}
    res = fv.survey_site(_site(), make_fetcher(routes), [SPEC], fv.SiteConfig(route="t", retry_wait=0))
    run1, dst = tmp_path / "run1", tmp_path / "data"
    fv.write_site(run1, res)
    assert (run1 / "t" / "sites" / "gym.example.jp.json").exists() and (run1 / "t" / "_pagetext" / "gym.example.jp.json").exists() and (run1 / "t" / "_requests" / "gym.example.jp.json").exists()
    assert fv.merge_tree(run1, dst)["new"] == 2 and not (dst / "t" / "_requests").exists()  # リクエストの記録は入れない
    # 時刻だけが違う2回目は上書きしない
    res2 = json.loads(json.dumps(res))
    res2["run"]["finished_at"] = "2099-01-01T00:00:00Z"
    for t in res2["page_texts"]:
        t["fetched_at"] = "2099-01-01T00:00:00Z"
    run2 = tmp_path / "run2"
    fv.write_site(run2, res2)
    assert fv.merge_tree(run2, dst) == {"new": 0, "copied": 0, "unchanged": 2, "skipped_requests": 1}
    c = fv.compliance(run1, "t")
    assert c["hosts"] == 1 and c["requests"] >= 3 and c["reservation_fetched"] == 0
    rows = fv.page_rows([res])
    assert {r["page_url"].replace("https://gym.example.jp", "") for r in rows} == {"/", "/a"} and any(r["hit_keywords"] == "grandgolf" for r in rows)
    assert fv.site_rows([res])[0]["host"] == "gym.example.jp"


def test_facility_sites_workflow_is_wired_to_the_cli():
    from pathlib import Path

    import yaml
    text = (Path(__file__).parent.parent / ".github/workflows/facility-sites.yml").read_text(encoding="utf-8")
    d = yaml.safe_load(text)
    assert set(d["jobs"]) == {"plan", "survey", "merge"} and "schedule" not in (d.get("on") or d.get(True))  # パイロット中は手動だけ
    assert 'facility-survey --keywords "${kws[@]}"' in text and '--shard "$SHARD/$TOTAL"' in text  # ホスト名のハッシュのシャード
    assert "name: facility-sites-${{ inputs.route }}-${{ matrix.shard }}" in text and "pattern: facility-sites-${{ inputs.route }}-*" in text
    assert "facility-compliance --collected collected" in text
    assert "rebuild_registry" in text and "--classes $CLASSES" in text


def test_survey_site_stops_on_repeated_403_and_records_robots_error():
    routes = {"/robots.txt": (404, "text/plain", ""), **{f"/e{i}": (403, HTML, "forbidden") for i in range(6)}}
    site = _site()
    site["entries"] = [{"url": f"https://gym.example.jp/e{i}", "link_text": "体育館", "municipality_code": "13210"} for i in range(6)]
    out = fv.survey_site(site, make_fetcher(routes), [SPEC], fv.SiteConfig(route="t", retry_wait=0))
    assert out["outcome"] == "blocked" and out["failure_class"] == "http_403" and out["stopped"] == "blocked"
    assert len([q for q in out["requests"] if not q["url"].endswith("/robots.txt")]) == fv.BLOCKED_LIMIT  # 突破せず、3回で止める
    bad = fv.survey_site(_site(), make_fetcher({"/robots.txt": (503, "text/plain", "")}), [SPEC], fv.SiteConfig(route="t", retry_wait=0))
    assert bad["robots_error"] == "http_503" or bad["robots_error"].startswith(("http_", "5"))


def test_select_sites_classes_option_adds_associations():
    reg = {"sites": [{"host": "a.example.jp", "class": "facility", "municipalities": [], "entries": [{"url": "https://a.example.jp/", "municipality_code": "13210"}]},
                     {"host": "b.example.jp", "class": "association", "municipalities": [], "entries": [{"url": "https://b.example.jp/", "municipality_code": "13210"}]}]}
    assert [s["host"] for s in fs.select_sites(reg, "13")] == ["a.example.jp"]
    assert [s["host"] for s in fs.select_sites(reg, "13", classes=("facility", "association"))] == ["a.example.jp", "b.example.jp"]


def test_slow_drip_response_is_cut_off_by_total_time_limit():
    """少しずつ送り続けるサイトで、1つのシャードが止まらなくなるのを防ぐ(D-196)。"""
    import time

    import httpx

    from localgov_crawler.fetcher import Fetcher

    class Slow(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(50):
                time.sleep(0.02)
                yield b"x" * 10

    f = Fetcher(min_interval=0, max_seconds=0.1, transport=httpx.MockTransport(lambda req: httpx.Response(200, headers={"content-type": "text/html"}, stream=Slow())))
    res = f.get("https://slow.example.jp/")
    assert res.error_class == "timeout" and res.elapsed_ms < 800


def test_survey_site_stops_after_the_time_budget_for_one_host():
    routes = {"/robots.txt": (404, "text/plain", ""), "/": page("体育館", '<a href="/a">施設案内</a>')}
    out = fv.survey_site(_site(), make_fetcher(routes), [SPEC], fv.SiteConfig(route="t", retry_wait=0, max_seconds_per_host=-1))
    assert out["stopped"] == "max_seconds" and not [p for p in out["pages"] if p.get("fetched")]


def test_survey_site_stops_after_consecutive_no_response_and_a_crash_is_recorded():
    import httpx

    from localgov_crawler.fetcher import Fetcher

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404, text="")
        raise httpx.ConnectTimeout("slow", request=req)

    f = Fetcher(min_interval=0, transport=httpx.MockTransport(handler))
    site = _site()
    site["entries"] = [{"url": f"https://gym.example.jp/e{i}", "link_text": "体育館", "municipality_code": "13210"} for i in range(10)]
    out = fv.survey_site(site, f, [SPEC], fv.SiteConfig(route="t", retry_wait=0))
    assert out["stopped"] == "unresponsive" and out["outcome"] == "fetch_failed" and out["failure_class"] == "timeout"
    failed = fv.failed_site(site, [SPEC], fv.SiteConfig(route="t"), RuntimeError("boom"))
    assert failed["outcome"] == "error" and "boom" in failed["error"] and failed["pages"] == []


def test_malformed_link_does_not_abort_the_site_survey():
    """`http://[abc/` のような壊れたリンクで ValueError になり、ホスト全体の結果が消えていた(D-212)。"""
    from bs4 import BeautifulSoup

    from localgov_crawler.nav import extract_links

    soup = BeautifulSoup('<a href="http://[abc/x">壊れたリンク</a><a href="/ok">施設案内</a>', "html.parser")
    assert [l.url for l in extract_links(soup, "https://gym.example.jp/", "gym.example.jp")] == ["https://gym.example.jp/ok"]
    routes = {"/robots.txt": (404, "text/plain", ""), "/": page("体育館", '<a href="http://[abc/x">壊れたリンク</a><a href="/a">施設案内</a>'), "/a": page("施設案内", "<p>グラウンドゴルフ</p>")}
    out = fv.survey_site(_site(), make_fetcher(routes), [SPEC], fv.SiteConfig(route="t", retry_wait=0))
    assert out["outcome"] == "surveyed" and any(p.get("hit_keywords") for p in out["pages"])


def test_survey_command_continues_after_an_exception_in_one_municipality(tmp_path, monkeypatch, capsys):
    """1自治体の予期しない例外で、同じホストの残りの自治体が調べられず、シャードが落ちていた(D-212。1/1の熊本)。"""
    import argparse

    from localgov_crawler import cli, store

    a = Municipality("43100", "甲市", "甲市", "43", "熊本県", "city", "municipality", "", "https://www.city.a.example.jp/", "", "")
    b = Municipality("43101", "乙市", "乙市", "43", "熊本県", "city", "municipality", "", "https://www.city.a.example.jp/b/", "", "")  # 同じホスト=同じ組で順に処理される
    seen = []

    def fake_survey(m, r, fetcher, spec, cfg):
        seen.append(m.code)
        if m.code == "43100":
            raise ValueError("Invalid IPv6 URL")
        return {"municipality": {"code": m.code, "name": m.name, "prefecture": m.prefecture_name}, "outcome": "surveyed", "found": False, "failure_class": "", "pages": [], "pages_fetched": 0, "run": {}}

    monkeypatch.setattr(cli, "_select", lambda args: ([], [a, b]))
    monkeypatch.setattr(store, "load_results", lambda *x, **k: [])
    monkeypatch.setattr(sv.KeywordSpec, "load", classmethod(lambda cls, p: SPEC))
    monkeypatch.setattr(sv, "survey_municipality", fake_survey)
    written = []
    monkeypatch.setattr(sv, "write_survey", lambda out, res, pref: written.append(res["municipality"]["code"]))
    args = argparse.Namespace(keywords="k", results=str(tmp_path), from_route="r", use_proxy=False, depth=1, event_focus=False, max_pages=10, read_pdf=False, ocr_pdf=False, follow_external=False, max_pdfs=1, save_text=False,
                              out=str(tmp_path / "o"), interval=0, headless=False, workers=1, late_retry_wait=-1, route="t")
    assert cli.cmd_survey(args) == 0
    assert seen == ["43100", "43101"] and written == ["43101"]  # 例外の自治体は保存しない(前回の結果が残る)。残りは調べる
    assert "::warning::例外で調べられなかった自治体 1: 43100 甲市" in capsys.readouterr().out
