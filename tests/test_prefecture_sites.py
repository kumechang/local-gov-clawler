"""都道府県の公式サイトの巡回(D-201。パイロット)。市区町村の既存の動作を変えないこと、台帳の形、県サイトでの入口の判定と調査をモックで確認する。"""
import csv
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from conftest import fixture_text, make_fetcher
from localgov_crawler import municipalities as mun
from localgov_crawler import survey as sv
from localgov_crawler.pipeline import Config, analyze

ROOT = Path(__file__).parent.parent
HTML = "text/html; charset=utf-8"
PILOT = {"福井県": "18000", "愛知県": "23000", "奈良県": "29000"}


def prefectures():
    return mun.load(ROOT / mun.PREFECTURE_MASTER)


def test_municipality_master_is_unchanged_and_has_no_prefecture_rows():
    items = mun.load(ROOT / mun.DEFAULT_MASTER)
    assert len(items) == 1918
    assert {m.scope for m in items} == {"municipality", "designated_city_ward"}
    assert len(mun.select(items, scope="municipality")) == 1747
    assert mun.select(items, scope="prefecture") == []
    # 既存の市区町村の週次(survey.yml・crawl.yml)は台帳を指定せず --scope municipality などで動く。県の台帳は混ざらない
    assert "prefectures_master" not in (ROOT / ".github/workflows/survey.yml").read_text(encoding="utf-8")
    assert "prefectures_master" not in (ROOT / ".github/workflows/weekly-batch.yml").read_text(encoding="utf-8")
    assert "prefectures_master" not in (ROOT / ".github/workflows/crawl.yml").read_text(encoding="utf-8")


def test_prefecture_ledger_shape():
    prefs = prefectures()
    assert {m.name: m.code for m in prefs} == PILOT
    municipal = mun.load(ROOT / mun.DEFAULT_MASTER)
    taken = {m.code for m in municipal}
    names = {m.prefecture_name: m.prefecture_code for m in municipal}
    for m in prefs:
        assert m.scope == "prefecture" and m.kind == "prefecture" and m.parent_code == ""
        assert re.fullmatch(r"\d{2}000", m.code) and m.code[:2] == m.prefecture_code == names[m.name]
        assert m.code not in taken  # 市区町村のコードと衝突しない(結果は同じ県番号のフォルダに入る)
        assert urlsplit(m.url).scheme == "https" and m.host.startswith("www.pref.")
    assert len({m.host for m in prefs}) == len(prefs)
    # 列は市区町村の台帳と同じ(同じ読み込みで動く)
    head = lambda p: next(csv.reader(open(p, encoding="utf-8-sig")))
    assert head(ROOT / mun.PREFECTURE_MASTER) == head(ROOT / mun.DEFAULT_MASTER)


def test_select_by_scope_and_prefecture():
    prefs = prefectures()
    assert len(mun.select(prefs, scope="prefecture")) == 3
    assert mun.select(prefs, scope="municipality") == []
    assert [m.code for m in mun.select(prefs, prefecture="福井県")] == ["18000"]
    assert [m.code for m in mun.select(prefs, prefecture="29")] == ["29000"]


def test_pref_routes_do_not_collide_with_other_runs():
    wf = (ROOT / ".github/workflows/prefecture-sites.yml").read_text(encoding="utf-8")
    routes = re.findall(r"^\s+(?:HUB|DECIDED|FACILITY|EVENT)_ROUTE: (\S+)", wf, re.M)
    assert routes == ["pref_hub", "pref_redecide_v12_1", "pref_pdf", "pref_ev"]
    others = json.loads((ROOT / "config/weekly_batch.json").read_text(encoding="utf-8"))
    used = {others["facility_route_prefix"], others["event_route_prefix"], others["detail_route_prefix"], others["from_route"]}
    assert not any(r.startswith(u) or r == u for r in routes for u in used)


def test_workflow_is_manual_only_and_uses_the_prefecture_ledger():
    wf = yaml.safe_load((ROOT / ".github/workflows/prefecture-sites.yml").read_text(encoding="utf-8"))
    on = wf.get("on") or wf.get(True)
    assert list(on) == ["workflow_dispatch"]  # 定期実行(schedule)にも、週次バッチからの呼び出し(workflow_call)にもしない
    assert on["workflow_dispatch"]["inputs"]["commit_results"]["default"] is False
    job = wf["jobs"]["prefecture_sites"]
    assert job["env"]["MASTER"] == "data/input/prefectures_master.csv"
    text = (ROOT / ".github/workflows/prefecture-sites.yml").read_text(encoding="utf-8")
    for cmd in ("localgov-crawler list", "localgov-crawler run", '--master "$MASTER"'):
        assert cmd in text
    assert text.count('--master "$MASTER"') >= 3  # 入口の判定(list・run)・調査2本。台帳を外すと市区町村の全国が動いてしまう
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    assert "follow-external" not in code and "follow_external" not in code
    # 週次バッチは県のワークフローを呼ぶだけで、県サイトのワークフローには触れない
    batch = (ROOT / ".github/workflows/weekly-batch.yml").read_text(encoding="utf-8")
    assert "prefecture-sites" not in batch


def prefecture_site(host_path_routes=None):
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/": (200, HTML, fixture_text("top_city.html")),
        "/sports/shisetsu.html": (200, HTML, fixture_text("sports_hub.html")),
    }
    routes.update(host_path_routes or {})
    return routes


def test_prefecture_site_goes_through_hub_and_survey_with_mocks():
    """県サイトのトップ → ハブの判定 → ワード調査まで、市区町村と同じ処理で通る(モック)。"""
    pref = next(m for m in prefectures() if m.name == "福井県")
    r = analyze(pref, make_fetcher(prefecture_site()), Config(route="pref_hub"))
    assert r["municipality"]["scope"] == "prefecture" and r["municipality"]["code"] == "18000" and r["municipality"]["prefecture"] == "福井県"
    assert r["outcome"] == "hub_selected"
    hub = r["genre_entrypoints"][0]["selected"]["url"]
    assert hub.startswith("https://www.pref.fukui.lg.jp/") and hub.endswith("/sports/shisetsu.html")

    spec = sv.KeywordSpec("grandgolf", "グラウンドゴルフ", [re.compile(r"グラウ?ンド[\s・･\-ー]*ゴルフ")])
    gg = '<html><head><title>県民体育大会</title></head><body><main><p>グラウンド・ゴルフ大会の開催要項</p></main></body></html>'
    hub_html = fixture_text("sports_hub.html")
    routes = prefecture_site({
        "/sports/shisetsu.html": (200, HTML, hub_html.replace("</body>", '<a href="/sports/gg.html">グラウンドゴルフ大会</a><a href="https://www.city.example.lg.jp/gg.html">市のグラウンドゴルフ</a></body>')),
        "/sports/gg.html": (200, HTML, gg),
    })
    out = sv.survey_municipality(pref, r, make_fetcher(routes), spec, sv.SurveyConfig(route="pref_pdf", retry_wait=0))
    assert out["outcome"] == "surveyed" and out["found"]
    assert out["municipality"]["scope"] == "prefecture"
    hits = [p["url"] for p in out["pages"] if p["hit"]]
    assert "https://www.pref.fukui.lg.jp/sports/gg.html" in hits and all(urlsplit(u).hostname == "www.pref.fukui.lg.jp" for u in hits)
    # 県のサイトの外(市町のサイト)へは出ない。この設定は外部サイトをたどらない(follow_external なし)
    assert all(urlsplit(q["url"]).hostname == "www.pref.fukui.lg.jp" for q in out["requests"])


def test_external_deny_still_blocks_prefecture_hosts_from_municipality_surveys():
    """市区町村の調査が外部サイトをたどるとき、県・市町村のサイトは今までどおり除く(県の台帳を足しても変わらない)。"""
    spec = sv.KeywordSpec("grandgolf", "グラウンドゴルフ", [re.compile("グラウンドゴルフ")])
    for url in ("https://www.pref.fukui.lg.jp/sports/", "https://www.city.example.lg.jp/", "https://www.pref.nara.jp/"):
        assert not sv.external_ok(url, "グラウンドゴルフ協会", spec), url
    assert sv.external_ok("https://example-gg.or.jp/", "グラウンドゴルフ協会", spec)
