import csv
import importlib.util
import json
import shutil
import sys
from argparse import Namespace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load():
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("weekly_compare", ROOT / "scripts" / "weekly_compare.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PLACE_COLS = ["prefecture", "municipality_code", "municipality_name", "page_kind", "page_title", "page_url", "matched_text", "match_count", "in_title", "found_via", "via_link_text", "site_url", "survey_route", "surveyed_at"]


def write_csv(path: Path, rows: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=PLACE_COLS)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in PLACE_COLS})


def place(pref, code, name, url, text="グラウンドゴルフ大会"):
    return {"prefecture": pref, "municipality_code": code, "municipality_name": name, "page_url": url, "page_title": name + "のページ", "matched_text": text}


def survey(root: Path, keyword, route, pref, code, name, **kw):
    d = root / "data" / "survey" / keyword / route / code[:2]
    d.mkdir(parents=True, exist_ok=True)
    j = {"municipality": {"code": code, "name": name, "prefecture": pref}, "outcome": "surveyed", "failure_class": "", "found": False, "stopped": "exhausted", "pages_fetched": 10, "pages": [], "run": {"route": route, "finished_at": "2026-12-18T10:00:00Z"}}
    j.update(kw)
    (d / f"{code}.json").write_text(json.dumps(j, ensure_ascii=False), encoding="utf-8")


def make_roots(tmp_path):
    prev, new = tmp_path / "prev", tmp_path / "new"
    shutil.copytree(ROOT / "config" / "keywords", new / "config" / "keywords")
    # 前回: 秋田県(05201)・東京都(13101=残る, 13102=無くなる)。今回: 13102 が消え、13103 が出る。秋田のイベント探索は更新されない
    write_csv(prev / "data/export/weekly/grandgolf_places.csv", [place("東京都", "13101", "甲区", "https://a/1"), place("東京都", "13102", "乙区", "https://a/2"), place("秋田県", "05201", "秋田市", "https://a/3")])
    write_csv(new / "data/export/weekly/grandgolf_places.csv", [place("東京都", "13101", "甲区", "https://a/1"), place("東京都", "13103", "丙区", "https://a/4", "グランド・ゴルフ"), place("秋田県", "05201", "秋田市", "https://a/3")])
    for root in (prev, new):
        for name in ("events", "others"):
            write_csv(root / f"data/export/weekly/grandgolf_{name}.csv", [])
    # 調査: 13102 は今回、調査できなかった(取り損ない)。13104 は前回届かず、今回も届かない。13105 は新たに届かない
    survey(prev, "grandgolf", "weekly_pdf_tokyo", "東京都", "13102", "乙区", found=True, pages=[{"hit": True}], hit_pages=1)
    survey(new, "grandgolf", "weekly_pdf_tokyo", "東京都", "13102", "乙区", outcome="no_seed", pages=[], pages_fetched=0)
    for root, bad in ((prev, ["13104"]), (new, ["13104", "13105"])):
        for code in ("13104", "13105"):
            if code in bad:
                survey(root, "grandgolf", "weekly_pdf_tokyo", "東京都", code, "丙" + code, outcome="fetch_failed", failure_class="robots_unreachable", robots_error="tls" if root is new else "", late_retried=True)
            else:
                survey(root, "grandgolf", "weekly_pdf_tokyo", "東京都", code, "丙" + code)
    # 追加のワードは前回なし。今回の1件を、全件『初回(比較なし)』として出す
    write_csv(new / "data/export/weekly/ultimate/ultimate_places.csv", [place("東京都", "13101", "甲区", "https://a/u", "フライングディスク協会 / アルティメット")])
    stage = {"stages": {"秋田県": {"survey_facility": "ok", "survey_event": "ng", "extract": "ok", "events": "ok"}, "東京都": {s: "ok" for s in ("survey_facility", "survey_event", "extract", "events")}}}
    return prev, new, stage


def test_freshness_by_stage():
    m = load()
    st = {"stages": {"A県": {"survey_facility": "ok", "survey_event": "ng", "extract": "ng", "events": "ok"}}}
    assert m.freshness(st, "A県", "facility") == "更新"
    assert m.freshness(st, "A県", "event_focus") == "古い"
    assert m.freshness(st, "A県", "places_detail") == "古い"
    assert m.freshness(st, "A県", "events_detail") == "一部古い"  # イベントの詳細は動いたが、元のイベント探索が古い
    assert m.freshness(st, "未知県", "facility") == "更新"


def test_fetch_jobs_stage_status(monkeypatch):
    m = load()
    jobs = [
        {"name": "prefecture (秋田県, akita, 1, x) / survey_event / merge", "conclusion": "failure", "steps": [{"name": "Run actions/checkout@v4", "conclusion": "failure"}]},
        {"name": "prefecture (秋田県, akita, 1, x) / survey_facility / survey (0)", "conclusion": "success", "steps": []},
        {"name": "prefecture (秋田県, akita, 1, x) / survey_extra", "conclusion": "skipped", "steps": []},
        {"name": "plan", "conclusion": "success", "steps": []},
    ]

    class R:
        stdout = json.dumps(jobs)
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: R())
    out = m.fetch_jobs("1", "o/r")
    assert out["stages"]["秋田県"] == {"survey_event": "ng", "survey_facility": "ok"}  # survey_extra は対象外
    assert out["not_ok_jobs"][0]["failed_steps"] == ["Run actions/checkout@v4"]


def test_compare_pages_municipalities_words_robots(tmp_path):
    m = load()
    prev, new, stage = make_roots(tmp_path)
    (tmp_path / "stage.json").write_text(json.dumps(stage), encoding="utf-8")
    out = tmp_path / "out"
    res = m.run(Namespace(prev_root=str(prev), new_root=str(new), out=str(out), stage_status=str(tmp_path / "stage.json"), keywords=["grandgolf", "ultimate"], new_label="x"))
    g = res["grandgolf"]
    assert g["municipalities"] == {"prev": 3, "new": 3, "gained": 1, "lost": 1}
    rows = list(csv.DictReader(open(out / "grandgolf_municipalities.csv", encoding="utf-8-sig")))
    lost = next(r for r in rows if r["区分"] == "無くなった")
    assert lost["自治体コード"] == "13102" and "取り損ない" in lost["理由の推定"]
    pages = list(csv.DictReader(open(out / "grandgolf_pages.csv", encoding="utf-8-sig")))
    assert {(r["区分"], r["自治体コード"]) for r in pages} == {("新しい", "13103"), ("無くなった", "13102")}
    assert next(r for r in pages if r["自治体コード"] == "13103")["ワードの表記"] == "グランドゴルフ"
    words = {r["ワードの表記"]: r for r in csv.DictReader(open(out / "grandgolf_words.csv", encoding="utf-8-sig"))}
    assert words["グランドゴルフ"]["区分"] == "新しい表記" and words["グラウンドゴルフ"]["今回のページ数"] == "2"
    # ロボットファイル: 13104=継続、13105=新たに
    assert (g["robots"]["continuing"], g["robots"]["new_unreachable"], g["robots"]["recovered"]) == (1, 1, 0)
    # 県ごとの状況: 秋田県のイベント探索が更新されなかったことが別扱いとして出る
    pref = {r["都道府県"]: r for r in csv.DictReader(open(out / "grandgolf_prefectures.csv", encoding="utf-8-sig"))}
    assert "別扱い" in pref["秋田県"]["扱い"] and pref["東京都"]["扱い"] == ""
    # 追加のワード: 前回なし=全件『初回(比較なし)』
    u = list(csv.DictReader(open(out / "ultimate_pages.csv", encoding="utf-8-sig")))
    assert u and all(r["区分"] == "初回(比較なし)" for r in u)
    # D-199(アルティメットを2区分で取る)で「フライングディスク」単独の語も拾うようになったので、表記は協会名ではなく語そのもの
    assert "アルティメット" in u[0]["ワードの表記"] and "フライングディスク" in u[0]["ワードの表記"]
    if importlib.util.find_spec("openpyxl"):  # 無い環境では、Excelは作らずCSVだけ
        assert (out / "weekly_compare_x.xlsx").exists()
