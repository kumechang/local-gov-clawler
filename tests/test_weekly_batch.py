import importlib.util
import json
import shutil
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


plan_mod = load("plan_weekly_batch")
report_mod = load("weekly_report")
CFG = json.loads((ROOT / "config/weekly_batch.json").read_text(encoding="utf-8"))


def test_config_covers_47_prefectures_and_all_municipalities():
    from localgov_crawler import municipalities as mun
    prefs = CFG["prefectures"]
    assert len(prefs) == 47 and len({p["slug"] for p in prefs}) == 47 and len({p["name"] for p in prefs}) == 47
    items = mun.select(mun.load(mun.DEFAULT_MASTER), None, None, None, "municipality")
    names = {m.prefecture_name for m in items}
    assert names == {p["name"] for p in prefs}
    # シャードは自治体数÷50(切り上げ)以上。1シャードが長すぎてジョブの上限(350分)を超えないように
    for p in prefs:
        n = sum(1 for m in items if m.prefecture_name == p["name"])
        assert p["shards"] * 50 >= n, p


def test_survey_sets_match_config():
    fac = json.loads((ROOT / "config/survey_sets/weekly_facility.json").read_text(encoding="utf-8"))["routes"]
    ev = json.loads((ROOT / "config/survey_sets/weekly_events.json").read_text(encoding="utf-8"))["routes"]
    assert fac == report_mod.routes(CFG, "facility")
    assert ev == report_mod.routes(CFG, "event") + fac
    assert all(r.startswith("weekly_") for r in fac + ev)


def test_plan_all_and_filters(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    targets, notes = plan_mod.plan("config/weekly_batch.json")
    assert len(targets) == 47 and notes == []
    t = next(x for x in targets if x["slug"] == "fukui")
    assert t["facility_route"] == "weekly_pdf_fukui" and t["event_route"] == "weekly_ev_fukui" and t["detail_route"] == "weekly_fukui" and t["from_route"] == "redecide_v12_1"
    assert [x["slug"] for x in plan_mod.plan("config/weekly_batch.json", "福井県")[0]] == ["fukui"]
    assert [x["slug"] for x in plan_mod.plan("config/weekly_batch.json", "fukui")[0]] == ["fukui"]
    assert plan_mod.plan("config/weekly_batch.json", "どこか")[0] == []
    off = tmp_path / "off.json"
    off.write_text(json.dumps({**CFG, "enabled": False}, ensure_ascii=False), encoding="utf-8")
    assert plan_mod.plan(str(off))[0] == []


def test_workflows_are_wired():
    wf = {n: yaml.safe_load((ROOT / f".github/workflows/{n}.yml").read_text(encoding="utf-8")) for n in ("weekly-batch", "weekly-prefecture", "extract")}
    on = wf["weekly-batch"].get("on") or wf["weekly-batch"].get(True)
    assert on["schedule"] == [{"cron": "37 11 * * 5"}]  # 金曜11:37 UTC = 金曜20:37 JST(D-183)
    assert "workflow_dispatch" in on
    pref = wf["weekly-batch"]["jobs"]["prefecture"]
    assert pref["uses"] == "./.github/workflows/weekly-prefecture.yml" and pref["strategy"]["max-parallel"] == 12 and pref["strategy"]["fail-fast"] is False
    jobs = wf["weekly-prefecture"]["jobs"]
    assert jobs["survey_facility"]["uses"] == "./.github/workflows/survey.yml"
    assert jobs["survey_facility"]["with"]["read_pdf"] == "1" and jobs["survey_facility"]["with"]["ocr_pdf"] == "1"
    assert jobs["survey_event"]["with"]["event_focus"] == "1"
    assert jobs["extract"]["uses"] == "./.github/workflows/extract.yml" and jobs["extract"]["with"]["survey_set"] == "weekly_facility"
    # 同じサイトに同時にアクセスしない(1ホスト1リクエスト/秒以下。D-159): 県の中は順番
    assert jobs["survey_event"]["needs"] == "survey_facility" and set(jobs["extract"]["needs"]) == {"survey_facility", "survey_event"} and set(jobs["events"]["needs"]) == {"survey_facility", "survey_event", "extract"}
    assert jobs["events"]["uses"] == "./.github/workflows/events.yml" and jobs["events"]["with"]["survey_set"] == "weekly_events"
    # 結果をコミットする(定期実行はmainへ)
    assert all(j["with"]["commit_results"] is True and j["permissions"]["contents"] == "write" for j in jobs.values())
    on_ext = wf["extract"].get("on") or wf["extract"].get(True)
    assert "survey_set" in on_ext["workflow_call"]["inputs"] and "survey_set" in on_ext["workflow_dispatch"]["inputs"]


def test_weekly_routes_do_not_collide_with_auto_runs():
    """auto-* は『結果がある route は実行しない』ので、weekly_* の名前を使うと自動実行が止まる。重ならないこと。"""
    auto = json.loads((ROOT / "config/auto_survey.json").read_text(encoding="utf-8"))
    assert not any(t["route"].startswith("weekly_") for t in auto["targets"])
    # 保存先が 1 route = 1 県なので、artifact名(…-<route>-<shard>)が県をまたいで衝突しない
    routes = report_mod.routes(CFG, "facility") + report_mod.routes(CFG, "event")
    assert len(routes) == len(set(routes)) == 94


def test_pdf_rows_are_not_refetched_as_html():
    from localgov_crawler import cli
    assert "pdf" in cli.PDF_FOUND_VIA and "pdf_link" in cli.PDF_FOUND_VIA
    src = (ROOT / "src/localgov_crawler/cli.py").read_text(encoding="utf-8")
    assert src.count('not in PDF_FOUND_VIA') == 2 and 'found_via"] != "pdf_link"' not in src


def test_report_builds_from_stored_surveys(tmp_path):
    src = ROOT / "data/survey/grandgolf/pdf4_fukui"
    if not src.exists():
        return
    shutil.copytree(src, tmp_path / "data/survey/grandgolf/weekly_pdf_fukui")
    text = report_mod.build(CFG, "2026-11-07", tmp_path)
    assert "2026-11-07" in text and "PDF+OCRつき" in text and "結果がある自治体: 17 / 対象 1747" in text
    assert "施設の詳細" in text and "イベントの詳細" in text


def test_report_handles_unsurveyed_municipalities(tmp_path):
    """初回の実行で、調査できなかった自治体(no_seed等)があるとレポートが KeyError で落ちた(D-155)。"""
    src = ROOT / "data/survey/grandgolf/pdf4_fukui"
    if not src.exists():
        return
    dst = tmp_path / "data/survey/grandgolf/weekly_pdf_fukui"
    shutil.copytree(src, dst)
    f = sorted(dst.glob("*/*.json"))[0]
    d = json.loads(f.read_text(encoding="utf-8"))
    d["outcome"] = "no_seed"
    d["stopped"] = "max_requests"
    f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    text = report_mod.build(CFG, "2026-11-14", tmp_path)
    assert "調査できなかった内訳: no_seed 1" in text


def test_detail_stages_use_latest_branch_and_tolerate_no_pages():
    """同じ実行の中で調査がコミットした結果を、施設・イベントの取り出しが使う(初回は起動時点のコミットを取得して、結果が無く全県失敗した。D-155)。"""
    for name in ("extract", "events"):
        wf = yaml.safe_load((ROOT / f".github/workflows/{name}.yml").read_text(encoding="utf-8"))
        first = wf["jobs"][name]["steps"][0]
        assert first["uses"].startswith("actions/checkout") and first["with"]["ref"] == "${{ github.ref_name }}"
        text = (ROOT / f".github/workflows/{name}.yml").read_text(encoding="utf-8")
        assert "if-no-files-found: ignore" in text and "if [ -d collected ]" in text


def test_details_only_skips_surveys():
    wf = yaml.safe_load((ROOT / ".github/workflows/weekly-prefecture.yml").read_text(encoding="utf-8"))
    jobs = wf["jobs"]
    assert "details_only" in (wf.get("on") or wf.get(True))["workflow_call"]["inputs"]
    assert "details_only" in jobs["survey_facility"]["if"] and "details_only" in jobs["survey_event"]["if"]
    assert "skipped" in jobs["extract"]["if"] and "skipped" in jobs["events"]["if"]
    batch = yaml.safe_load((ROOT / ".github/workflows/weekly-batch.yml").read_text(encoding="utf-8"))
    assert "details_only" in (batch.get("on") or batch.get(True))["workflow_dispatch"]["inputs"]
    assert batch["jobs"]["prefecture"]["with"]["details_only"] == "${{ inputs.details_only }}"


def test_weekly_diff(tmp_path):
    diff_mod = load("weekly_diff")
    prev, new = tmp_path / "prev", tmp_path / "new"
    prev.mkdir(), new.mkdir()

    def w(d, name, rows):
        import csv
        with open(d / name, "w", encoding="utf-8-sig", newline="") as f:
            cw = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            cw.writeheader()
            cw.writerows(rows)

    r = lambda code, url, pref="福井県", name="X市": {"prefecture": pref, "municipality_code": code, "municipality_name": name, "page_url": url}
    w(prev, "grandgolf_places.csv", [r("1", "u1"), r("2", "u2", name="Y町")])
    w(new, "grandgolf_places.csv", [r("1", "u1"), r("3", "u3", name="Z村"), r("3", "u3b", name="Z村")])
    text = diff_mod.build(prev, new, tmp_path / "out")
    assert "新しく 1、無くなった 1" in text and "福井県Z村" in text and "福井県Y町" in text
    added = (tmp_path / "out/grandgolf_places_new.csv").read_text(encoding="utf-8-sig")
    assert "u3" in added and "u1" not in added
    allcsv = (tmp_path / "out/grandgolf_diff_all.csv").read_text(encoding="utf-8-sig")
    assert "区分,項目" in allcsv and "新しい,ワードのあったページ(場所)" in allcsv and "無くなった,ワードのあったページ(場所)" in allcsv and "u3" in allcsv
    munis = (tmp_path / "out/grandgolf_diff_municipalities.csv").read_text(encoding="utf-8-sig")
    assert "新しく見つかった,3,福井県Z村" in munis and "無くなった,2,福井県Y町" in munis
    assert "前週のCSVが無い" in diff_mod.build(tmp_path / "none", new, tmp_path / "o2")
    wf = (ROOT / ".github/workflows/weekly-batch.yml").read_text(encoding="utf-8")
    assert "prev/event_focus" in wf and "--list event" in wf
    assert "cp data/export/weekly/*.csv prev/" in wf and "scripts/weekly_diff.py" in wf and wf.index("cp data/export/weekly/*.csv prev/") < wf.index("survey-export")


def test_discovery_options_flow_from_config_to_cli():
    """発見を増やす設定(PDF40件・外部サイト)が、設定 → 計画 → ワークフロー → CLI までつながっている(D-161)。"""
    assert CFG["facility_max_pdfs"] == 60 and CFG["follow_external"] is True
    t = plan_mod.plan("config/weekly_batch.json", "福井県")[0][0]
    assert t["facility_max_pdfs"] == "60" and t["follow_external"] == "1"
    pref = yaml.safe_load((ROOT / ".github/workflows/weekly-prefecture.yml").read_text(encoding="utf-8"))["jobs"]
    assert pref["survey_facility"]["with"]["max_pdfs"] == "${{ inputs.facility_max_pdfs }}" and pref["survey_facility"]["with"]["follow_external"] == "${{ inputs.follow_external }}"
    assert "follow_external" not in pref["survey_event"]["with"]  # イベント探索は外部サイトを見ない(重複を避ける)
    batch = yaml.safe_load((ROOT / ".github/workflows/weekly-batch.yml").read_text(encoding="utf-8"))["jobs"]["prefecture"]["with"]
    assert batch["follow_external"] == "${{ matrix.follow_external }}" and batch["facility_max_pdfs"] == "${{ matrix.facility_max_pdfs }}"
    survey = (ROOT / ".github/workflows/survey.yml").read_text(encoding="utf-8")
    assert "--follow-external" in survey and '--max-pdfs "${MAX_PDFS:-20}"' in survey


def test_compliance_summary_files_are_added_up_by_the_report(tmp_path):
    """取得ルールの遵守は、routeごとの集計ファイル(D-179)を足し合わせてレポートに出す。リクエストの記録が無くても出せる。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("weekly_report_mod", ROOT / "scripts" / "weekly_report.py")
    wr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wr)
    d = tmp_path / "data/summary/compliance/grandgolf"
    d.mkdir(parents=True)
    (d / "weekly_pdf_aichi.json").write_text(json.dumps({"requests": 10, "timed_pairs": 6, "interval_violations": 0, "worst_gap": None, "reservation_fetched": 0, "robots_skipped": 2, "untimed_requests": 1, "surveyed_on": "2026-12-12"}), encoding="utf-8")
    (d / "weekly_ev_aichi.json").write_text(json.dumps({"requests": 5, "timed_pairs": 3, "interval_violations": 0, "worst_gap": None, "reservation_fetched": 0, "robots_skipped": 1, "untimed_requests": 0, "surveyed_on": "2026-12-12"}), encoding="utf-8")
    c, days = wr.load_compliance(tmp_path, "grandgolf", ["weekly_pdf_aichi", "weekly_ev_aichi"], [])
    assert c["requests"] == 15 and c["timed_pairs"] == 9 and c["robots_skipped"] == 3 and days == "2026-12-12"
    text = "\n".join(wr.compliance_section(c, days))
    assert "計測日: 2026-12-12" in text and "**0** / 9組" in text


def test_weekly_diff_year_hint():
    """ページの年度の目安(D-180): 令和・西暦・R表記・開催日(4月始まりの年度)から読み取り、書いてあるうち一番新しいものを返す。"""
    import datetime
    d = load("weekly_diff")
    assert d.year_hint({"page_title": "令和7年度 第33回市民グラウンド・ゴルフ大会"}) == 2025
    assert d.year_hint({"page_title": "R8年度施設利用予約状況", "page_url": "https://x.jp/2025/a.html"}) == 2026
    assert d.year_hint({"event_name": "春季大会", "date_start": "2026-02-22"}) == 2025  # 2月は前年度
    assert d.year_hint({"date_start": "2026-10-11"}) == 2026
    assert d.year_hint({"page_title": "令和元年度 大会"}) == 2019
    assert d.year_hint({"page_title": "お知らせ"}) is None
    assert d.current_fiscal_year(datetime.date(2026, 12, 6)) == 2026 and d.current_fiscal_year(datetime.date(2027, 3, 31)) == 2026
    assert d.hint_counts([{"page_title": "令和8年度"}, {"page_title": "令和6年度"}, {"page_title": "x"}], 2026) == (1, 1, 1)


def test_chromium_install_retries_and_skips_microsoft_repo():
    """実行環境のaptの一時的な失敗でジョブが落ちないようにする(D-183)。"""
    for name in ("survey", "extract", "events"):
        wf = (ROOT / ".github/workflows" / f"{name}.yml").read_text(encoding="utf-8")
        assert "for i in 1 2 3" in wf and "playwright install --with-deps chromium && exit 0" in wf and "microsoft" in wf


# --- 追加のワード(アルティメット。D-188〜D-190) ---

EX = CFG["extra_keywords"][0]


def _matrix_entry(slug, cfg_path="config/weekly_batch.json"):
    return next(x for x in plan_mod.plan(cfg_path)[0] if x["slug"] == slug)


def _with_extra(tmp_path, **over):
    p = tmp_path / "w.json"
    p.write_text(json.dumps({**CFG, "extra_keywords": [{**EX, **over}]}, ensure_ascii=False), encoding="utf-8")
    return str(p)


def test_extra_keyword_is_configured_as_pilot_and_does_not_replace_grandgolf():
    """アルティメットはパイロット3県から(CLAUDE.md『全国分をいきなり回さない』)。主のワード(グラウンドゴルフ)の設定は変えない。"""
    assert CFG["keyword"] == "grandgolf" and EX["keyword"] == "ultimate" and EX["stages"] == ["survey"]
    assert EX["prefectures"] == ["fukui", "aichi", "tokyo"] and {p["slug"] for p in CFG["prefectures"]} >= set(EX["prefectures"])
    assert (ROOT / f"config/keywords/{EX['keyword']}.json").exists()
    # 週の時間とリポジトリの増加を悪化させない初期設定: OCRなし・外部サイトなし・上限は施設側(200)と同じ以下
    assert EX["ocr_pdf"] is False and EX["follow_external"] is False and EX["max_pages"] <= CFG["facility_max_pages"] and EX["max_pdfs"] <= CFG["facility_max_pdfs"]


def test_plan_gives_extras_only_to_pilot_prefectures_and_keeps_grandgolf_fields(tmp_path):
    targets, notes = plan_mod.plan("config/weekly_batch.json")
    assert notes == [] and len(targets) == 47
    with_extras = {t["slug"] for t in targets if t["has_extras"]}
    assert with_extras == {"fukui", "aichi", "tokyo"}
    for t in targets:
        inc = json.loads(t["extras"])["include"]
        assert len(inc) == 1  # matrix は空にできない: 無い県は中身のない1件
        if t["has_extras"]:
            assert inc == [{"keyword": "ultimate", "route": f"weekly_ult_{t['slug']}", "max_pages": "200", "read_pdf": "1", "ocr_pdf": "", "follow_external": "", "save_text": "1", "max_pdfs": "40"}]
        else:
            assert inc[0]["keyword"] == "none" and t["has_extras"] == ""
    # 主のワードの項目は、追加のワードの有無と無関係に今までと同じ
    f = next(t for t in targets if t["slug"] == "fukui")
    assert (f["keyword"], f["facility_route"], f["event_route"], f["detail_route"], f["facility_max_pdfs"], f["follow_external"]) == ("grandgolf", "weekly_pdf_fukui", "weekly_ev_fukui", "weekly_fukui", "60", "1")
    # 追加のワードを外せば、主のワードの項目は同じまま extras だけ消える
    off = {**CFG}
    off.pop("extra_keywords")
    base = [{k: v for k, v in t.items() if k not in ("extras", "has_extras")} for t in targets]
    path = tmp_path / "off.json"
    path.write_text(json.dumps(off, ensure_ascii=False), encoding="utf-8")
    t2, _ = plan_mod.plan(str(path))
    assert [{k: v for k, v in t.items() if k not in ("extras", "has_extras")} for t in t2] == base and not any(t["has_extras"] for t in t2)


def test_extra_prefectures_all_expands_to_every_prefecture(tmp_path):
    t, _ = plan_mod.plan(_with_extra(tmp_path, prefectures="all"))
    assert len(t) == 47 and all(x["has_extras"] == "1" for x in t)
    assert len({json.loads(x["extras"])["include"][0]["route"] for x in t}) == 47


def test_extra_is_skipped_with_a_reason_when_disabled_missing_or_same_as_main(tmp_path):
    for over, word in (({"enabled": False}, "enabled が false"), ({"keyword": "nokeyword"}, "nokeyword.json が無い"), ({"keyword": "grandgolf"}, "主のワードと同じ")):
        t, notes = plan_mod.plan(_with_extra(tmp_path, **over))
        assert len(t) == 47 and not any(x["has_extras"] for x in t) and any(word in n for n in notes), (over, notes)


def test_extra_filter_by_prefecture_still_applies():
    t, _ = plan_mod.plan("config/weekly_batch.json", "福井県")
    assert [x["slug"] for x in t] == ["fukui"] and t[0]["has_extras"] == "1"
    t, _ = plan_mod.plan("config/weekly_batch.json", "沖縄県")
    assert t[0]["has_extras"] == ""


def test_extra_routes_do_not_collide_with_main_routes_or_artifacts():
    """保存先は data/survey/<keyword>/<route>/、artifact名は survey-<keyword>-<route>-<shard>。ワードが違えば、route名が同じでも衝突しない。ここでは route名自体も重ならないことを確認する。"""
    main = set(report_mod.routes(CFG, "facility") + report_mod.routes(CFG, "event") + report_mod.routes(CFG, "detail"))
    ex = report_mod.extra_routes(CFG, EX)
    assert len(ex) == len(set(ex)) == 3 and not (set(ex) & main) and all(r.startswith("weekly_ult_") for r in ex)
    # 週次の取り出し(施設・イベント)の入力は、追加のワードの route を含まない(取り出しは主のワードだけ)
    fac = json.loads((ROOT / "config/survey_sets/weekly_facility.json").read_text(encoding="utf-8"))["routes"]
    assert not (set(ex) & set(fac))


def test_report_cli_lists_extra_keywords_and_routes(capsys):
    assert report_mod.main.__name__ == "main"
    import sys
    argv = sys.argv
    try:
        sys.argv = ["weekly_report.py", "--list", "extra-keywords"]
        assert report_mod.main() == 0
        sys.argv = ["weekly_report.py", "--list", "extra-routes", "--keyword", "ultimate"]
        assert report_mod.main() == 0
        sys.argv = ["weekly_report.py", "--list", "extra-routes", "--keyword", "grandgolf"]
        assert report_mod.main() == 1
    finally:
        sys.argv = argv
    out = capsys.readouterr().out.split("\n")
    assert out[0] == "ultimate" and set(out[1].split()) == {"weekly_ult_fukui", "weekly_ult_aichi", "weekly_ult_tokyo"}


def test_workflows_run_extra_survey_after_main_stages_one_at_a_time():
    """追加のワードは、主のワードの4段階が終わってから、同じ県の中で1本ずつ(同じサイトに同時にアクセスしない。D-159)。主の4段階の配線は変えない。"""
    wf = yaml.safe_load((ROOT / ".github/workflows/weekly-prefecture.yml").read_text(encoding="utf-8"))
    jobs, inputs = wf["jobs"], (wf.get("on") or wf.get(True))["workflow_call"]["inputs"]
    assert set(inputs) >= {"extras", "has_extras"} and inputs["has_extras"]["default"] == ""
    assert json.loads(inputs["extras"]["default"])["include"][0]["keyword"] == "none"
    j = jobs["survey_extra"]
    assert set(j["needs"]) == {"survey_facility", "survey_event", "extract", "events"}
    assert j["strategy"]["max-parallel"] == 1 and j["strategy"]["fail-fast"] is False and j["strategy"]["matrix"] == "${{ fromJSON(inputs.extras) }}"
    assert "details_only" in j["if"] and "has_extras" in j["if"] and "!cancelled()" in j["if"]
    assert j["uses"] == "./.github/workflows/survey.yml" and j["permissions"]["contents"] == "write" and j["with"]["commit_results"] is True
    w = j["with"]
    for k in ("keyword", "route", "max_pages", "read_pdf", "ocr_pdf", "follow_external", "save_text", "max_pdfs"):
        assert w[k] == "${{ matrix." + k + " }}", k
    assert w["prefecture"] == "${{ inputs.prefecture }}" and w["from_route"] == "${{ inputs.from_route }}" and w["shards"] == "${{ inputs.shards }}"
    # 主のワードの4段階は、追加のワードを待たない・入力も変わらない
    assert all("survey_extra" not in (jobs[n].get("needs") or []) for n in ("survey_facility", "survey_event", "extract", "events"))
    assert jobs["survey_facility"]["with"]["keyword"] == "${{ inputs.keyword }}" and jobs["events"]["with"]["keyword"] == "${{ inputs.keyword }}"
    # survey.yml が受ける入力で、追加のワードに渡すものはすべて定義されている
    sv_on = yaml.safe_load((ROOT / ".github/workflows/survey.yml").read_text(encoding="utf-8"))
    sv_inputs = (sv_on.get("on") or sv_on.get(True))["workflow_call"]["inputs"]
    assert set(w) - {"commit_results"} <= set(sv_inputs)
    batch = yaml.safe_load((ROOT / ".github/workflows/weekly-batch.yml").read_text(encoding="utf-8"))["jobs"]["prefecture"]["with"]
    assert batch["extras"] == "${{ matrix.extras }}" and batch["has_extras"] == "${{ matrix.has_extras }}"


def test_weekly_batch_report_exports_extras_in_a_separate_non_blocking_step():
    wf = yaml.safe_load((ROOT / ".github/workflows/weekly-batch.yml").read_text(encoding="utf-8"))
    steps = wf["jobs"]["report"]["steps"]
    names = [s.get("name", "") for s in steps]
    i = next(k for k, n in enumerate(names) if "追加のワード" in n)
    assert steps[i]["continue-on-error"] is True and names.index("commit") > i > names.index("全国のCSVとレポートを作る")
    text = (ROOT / ".github/workflows/weekly-batch.yml").read_text(encoding="utf-8")
    run = steps[i]["run"]
    assert "--list extra-keywords" in run and "--list extra-routes" in run and "weekly_diff.py --keyword" in run and 'data/export/weekly/$kw' in run
    # 前週のCSVの退避は、書き出し(survey-export)より前
    assert text.index('mkdir -p "prev/$kw"') < text.index("localgov-crawler survey-export")
    # 主のワードのCSVの出力先(data/export/weekly/直下)・コミットの対象は変わらない
    assert "git add data/export/weekly data/summary/weekly" in text and "--out data/export/weekly\n" in text


def test_report_has_extra_section_from_stored_surveys(tmp_path):
    src = ROOT / "data/survey/grandgolf/pdf4_fukui"
    if not src.exists():
        return
    shutil.copytree(src, tmp_path / "data/survey/grandgolf/weekly_pdf_fukui")
    shutil.copytree(src, tmp_path / "data/survey/ultimate/weekly_ult_fukui")
    text = report_mod.build(CFG, "2026-12-18", tmp_path)
    assert "## 追加のワード: アルティメットとディスク競技(フライングディスク) (keyword: ultimate)" in text
    assert "対象の県: 3県(愛知県、東京都、福井県)。対象の自治体 133" in text and "結果がある自治体: 17 / 対象 133" in text
    assert "ワード調査だけ(PDFを読む=あり、OCR=なし、外部サイト=なし)" in text
    assert text.index("## 追加のワード") < text.index("## 施設の詳細") or text.index("## 施設の詳細") < text.index("## 追加のワード")
    # 主のワードのレポートの項目は残っている
    assert "結果がある自治体: 17 / 対象 1747" in text and "## イベントの詳細" in text
    # 追加のワードの結果が1件も無くても、レポートは作れる
    text0 = report_mod.build(CFG, "2026-12-18", tmp_path / "none")
    assert "結果がある自治体: 0 / 対象 133" in text0


def test_report_survives_a_failing_extra_section(tmp_path, monkeypatch):
    """追加のワードの集計が落ちても、主のワードのレポートは出る(失敗は報告に書く)。"""
    monkeypatch.setattr(report_mod, "extra_section", lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")))
    text = report_mod.build(CFG, "2026-12-18", tmp_path)
    assert "集計に失敗した: ValueError: boom" in text and "## 施設の詳細" in text


def test_weekly_diff_for_extra_keyword(tmp_path):
    diff_mod = load("weekly_diff")
    prev, new = tmp_path / "prev", tmp_path / "new"
    prev.mkdir(), new.mkdir()

    def w(d, name, rows):
        import csv
        with open(d / name, "w", encoding="utf-8-sig", newline="") as f:
            cw = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            cw.writeheader()
            cw.writerows(rows)

    r = lambda code, url, name: {"prefecture": "東京都", "municipality_code": code, "municipality_name": name, "page_url": url}
    w(prev, "ultimate_places.csv", [r("13201", "u1", "A市")])
    w(new, "ultimate_places.csv", [r("13201", "u1", "A市"), r("13202", "u2", "B市")])
    text = diff_mod.build(prev, new, tmp_path / "out", "ultimate")
    assert "前週との差分(ultimate)" in text and "新しく 1、無くなった 0" in text and "東京都B市" in text
    assert (tmp_path / "out/ultimate_diff_all.csv").exists() and (tmp_path / "out/ultimate_diff_municipalities.csv").exists()
    assert not (tmp_path / "out/grandgolf_diff_all.csv").exists()
    assert "前週のCSVが無い" in diff_mod.build(tmp_path / "none", new, tmp_path / "o2", "ultimate")


def test_facility_sites_stage_is_wired():
    """体育施設サイトの段(D-186〜)。県ごとの調査・詳細がすべて終わったあとに、台帳を作り直して全国を巡回する。"""
    fsc = CFG["facility_sites"]
    assert fsc["route"].startswith("weekly_") and fsc["shards"] >= 1 and (ROOT / "config/keywords" / f"{fsc['keywords'][0]}.json").exists()
    batch = yaml.safe_load((ROOT / ".github/workflows/weekly-batch.yml").read_text(encoding="utf-8"))
    job = batch["jobs"]["facility_sites"]
    assert job["uses"] == "./.github/workflows/facility-sites.yml" and set(job["needs"]) == {"plan", "prefecture"}
    assert job["with"]["prefecture"] == "全国" and job["with"]["rebuild_registry"] == "1" and job["with"]["commit_results"] is True and job["permissions"]["contents"] == "write"
    assert "fs_enabled" in job["if"] and "details_only" in job["if"]
    called = yaml.safe_load((ROOT / ".github/workflows/facility-sites.yml").read_text(encoding="utf-8"))
    inputs = (called.get("on") or called.get(True))["workflow_call"]["inputs"]
    assert set(job["with"]) <= set(inputs) and all(v.get("type") for v in inputs.values())
    # 週次の route は weekly_ で始まるが、役所サイトの調査の route(weekly_pdf_* など)とは別の保存先(data/facility_sites/)
    assert fsc["route"] not in report_mod.routes(CFG, "facility") + report_mod.routes(CFG, "event")


def test_plan_outputs_facility_sites_flags(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    assert plan_mod.facility_sites_plan(CFG)["fs_enabled"] == ("1" if CFG["facility_sites"]["enabled"] else "")
    on = {**CFG, "facility_sites": {**CFG["facility_sites"], "enabled": True}}
    p = plan_mod.facility_sites_plan(on)
    assert p == {"fs_enabled": "1", "fs_route": "weekly_facility_sites", "fs_keywords": "grandgolf", "fs_classes": "facility operator", "fs_shards": "12"}
    assert plan_mod.facility_sites_plan({**on, "enabled": False})["fs_enabled"] == ""  # 週次全体が止まっていれば動かさない
    assert plan_mod.facility_sites_plan({**on, "facility_sites": {**on["facility_sites"], "keywords": ["none_such"]}})["fs_enabled"] == ""


def test_survey_manual_dispatch_has_the_same_options_as_the_weekly_call():
    """手動実行(workflow_dispatch)でも、週次(workflow_call)と同じ設定(外部サイト・本文の保存・PDFの数)で回せる(D-209)。"""
    wf = yaml.safe_load((ROOT / ".github/workflows/survey.yml").read_text(encoding="utf-8"))
    on = wf.get("on") or wf.get(True)
    assert set(on["workflow_call"]["inputs"]) == set(on["workflow_dispatch"]["inputs"])
    assert on["workflow_dispatch"]["inputs"]["max_pdfs"]["default"] == "20"


def test_extra_report_shows_category_counts(tmp_path):
    """区分のあるワード(D-199)のレポートに、区分ごとの自治体数・県別・両方の数が出る。区分の無い主のワードのレポートには出ない。"""
    from conftest import make_fetcher
    from localgov_crawler import survey as sv
    from localgov_crawler.municipalities import Municipality
    page = lambda title, body: (200, "text/html; charset=utf-8", f"<html><head><title>{title}</title></head><body><main>{body}</main></body></html>")
    spec = sv.KeywordSpec.load(ROOT / "config/keywords/ultimate.json")
    for code, name, body in (("18201", "福井市", "サッカー、アルティメット"), ("18202", "敦賀市", "ディスクゴルフ教室"), ("18203", "小浜市", "アルティメットとドッヂビー")):
        m = Municipality(code, name, name, "18", "福井県", "city", "municipality", "", f"https://www.city.{code}.jp/", "", "")
        routes = {"/robots.txt": (404, "text/plain", ""), "/sports/": page("スポーツ", '<a href="/f/1">運動広場</a>'), "/f/1": page("運動広場", f"<p>{body}</p>")}
        r = {"nav_links": [], "genre_entrypoints": [{"selected": None, "candidates": [dict(url=f"https://www.city.{code}.jp/sports/", text="スポーツ", kind="sports_pure", score=20)]}]}
        out = sv.survey_municipality(m, r, make_fetcher(routes, host=f"www.city.{code}.jp"), spec, sv.SurveyConfig(route="weekly_ult_fukui", retry_wait=0))
        sv.write_survey(tmp_path / "data/survey", out, "18")
    text = "\n".join(report_mod.extra_section(CFG, EX, [], tmp_path))
    assert "アルティメット 2自治体" in text and "アルティメット以外のディスク競技 2自治体" in text and "両方 1自治体" in text
    assert "県別" in text


def test_export_keyword_all_adds_categories_from_saved_text_or_snippet():
    """区分つきの全件CSV(D-199)。本文があれば本文全体で、無い・当たらないときは抜粋・題名で区分を付ける。グラウンドゴルフのような区分の無いワードでも落ちない。"""
    ex = load("export_keyword_all")
    from localgov_crawler import survey as sv
    spec = sv.KeywordSpec.load(ROOT / "config/keywords/ultimate.json")
    m = {"code": "13210", "name": "福生市", "prefecture": "東京都", "official_url": "https://x.jp/"}
    s = {"municipality": m, "run": {"route": "r", "finished_at": "2026-12-16T00:00:00Z"}, "pdf_link_hits": [], "pages": [
        {"url": "https://x.jp/a", "hit": True, "title": "競技場", "kind": "facility", "role": "facility", "snippets": ["サッカー、アルティメット"], "count": 1},
        {"url": "https://x.jp/b", "hit": True, "title": "教室", "kind": "event", "role": "event", "snippets": ["フライングディスク協会"], "count": 1},
        {"url": "https://x.jp/c", "hit": True, "title": "一覧", "kind": "other", "role": "listing", "snippets": [], "link_hits": [{"text": "アルティメット教室", "url": "https://x.jp/c2"}], "count": 0},
        {"url": "https://x.jp/d", "hit": False, "title": "x", "kind": "other", "role": "listing", "snippets": []}]}
    texts = {("13210", "https://x.jp/b"): ("ディスクゴルフ教室。アルティメット体験もあります", "data/survey/ultimate/r/_pagetext/13/13210.json")}
    rows = {r["page_url"]: r for r in ex.build_rows(spec, [s], texts)}
    assert set(rows) == {"https://x.jp/a", "https://x.jp/b", "https://x.jp/c"}
    assert rows["https://x.jp/a"]["category"] == "ultimate" and rows["https://x.jp/a"]["category_label"] == "アルティメット"
    assert rows["https://x.jp/b"]["category"] == "ultimate|other_disc" and rows["https://x.jp/b"]["text_file"].endswith("13210.json")  # 本文のほうが抜粋より広く見える
    assert rows["https://x.jp/c"]["category"] == "ultimate"  # リンク文言だけで当たった
    muni = ex.municipality_rows(list(rows.values()))
    assert muni == [{"prefecture": "東京都", "municipality_code": "13210", "municipality_name": "福生市", "categories": "ultimate|other_disc", "ultimate_pages": 3, "other_disc_pages": 1, "pages": 3, "page_kinds": "event|facility|other", "first_url": "https://x.jp/a"}]


# --- 届かない自治体の別扱い(D-212) ---

def _survey(code, name, failure="", error="", outcome=None, pref="熊本県"):
    s = {"municipality": {"code": code, "name": name, "prefecture": pref}, "found": False, "pages": [], "nav_hits": [], "pdf_link_hits": [], "hit_roles": [], "outcome": outcome or ("fetch_failed" if failure else "surveyed"), "failure_class": failure}
    if error:
        s["robots_error"] = error
    return s


def test_unreachable_needs_every_route_to_fail():
    """別扱いにするのは、施設側・イベント探索側のどちらでも届かなかった自治体だけ。片方だけなら参考(一時的な不通)。"""
    U = "robots_unreachable"
    surveys = [_survey("1", "A町", U, "tls"), _survey("1", "A町", U, "tls"),
               _survey("2", "B村", U, "dns"), _survey("2", "B村"),
               _survey("3", "C市")]
    un = report_mod.unreachable_of(surveys)
    assert list(un) == ["1"] and un["1"] == {"name": "A町", "prefecture": "熊本県", "cause": "tls"}
    assert report_mod.partly_unreachable_of(surveys, un) == {"2": "B村"}


def test_unreachable_ledger_counts_weeks_recovers_and_is_idempotent():
    cur = {"1": {"name": "A町", "prefecture": "熊本県", "cause": "tls"}}
    l1 = report_mod.update_ledger({}, cur, "2027-01-01", {"1", "2", "3"})
    assert l1["items"]["1"]["consecutive"] == 1 and l1["items"]["1"]["first_week"] == "2027-01-01"
    # 同じ週をもう一度実行しても増えない
    assert report_mod.update_ledger(l1, cur, "2027-01-01", {"1"})["items"]["1"]["consecutive"] == 1
    l2 = report_mod.update_ledger(l1, cur, "2027-01-08", {"1", "2"})
    assert l2["items"]["1"]["consecutive"] == 2 and l2["items"]["1"]["first_week"] == "2027-01-01"
    # 結果が無い週(段階の失敗)は持ち越し。届いたとは言わない
    l3 = report_mod.update_ledger(l2, {}, "2027-01-15", {"2"})
    assert l3["items"]["1"]["carried_over"] and l3["items"]["1"]["consecutive"] == 2 and l3["recovered"] == {}
    # 届くようになったら台帳から外して recovered に
    l4 = report_mod.update_ledger(l2, {}, "2027-01-15", {"1", "2"})
    assert l4["items"] == {} and l4["recovered"]["1"]["recovered_week"] == "2027-01-15"


def test_survey_section_shows_rate_with_and_without_unreachable():
    U = "robots_unreachable"
    surveys = [_survey("1", "A町", U, "tls"), _survey("2", "B村"), _survey("3", "C市"), _survey("4", "D市", "no_seeds", outcome="no_entrance")]
    un = report_mod.unreachable_of(surveys)
    text = "\n".join(report_mod.survey_section("t", surveys, "grandgolf", 4, un))
    assert "調査できた: 2 (50.0%)、**届かない自治体 1 を除くと 2 / 3 (66.7%)**" in text
    assert "届かない自治体" not in "\n".join(report_mod.survey_section("t", surveys, "grandgolf", 4))


def test_weekly_diff_separates_rows_lost_to_unreachable(tmp_path):
    """届かなかった自治体の行が『無くなった』のは、ページが消えたのではなく調べられなかったため。数を分ける。"""
    import csv
    d = load("weekly_diff")
    prev, new = tmp_path / "prev", tmp_path / "new"
    prev.mkdir(), new.mkdir()
    r = lambda code, url, name: {"prefecture": "熊本県", "municipality_code": code, "municipality_name": name, "page_url": url}
    for dd, rows in ((prev, [r("1", "u1", "A町"), r("2", "u2", "B村")]), (new, [r("2", "u2", "B村")])):
        with open(dd / "grandgolf_places.csv", "w", encoding="utf-8-sig", newline="") as f:
            cw = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            cw.writeheader()
            cw.writerows(rows)
    text = d.build(prev, new, tmp_path / "o1")
    assert "新しく 0、無くなった 1)" in text and "届かず確認できない" not in text
    text = d.build(prev, new, tmp_path / "o2", unreachable={"1"})
    assert "無くなった 0、届かず確認できない 1" in text and "(うち届かない自治体 1)" in text and "熊本県A町" in text
    assert "届かず確認できない,ワードのあったページ(場所)" in (tmp_path / "o2/grandgolf_diff_all.csv").read_text(encoding="utf-8-sig")
    led = tmp_path / "u.json"
    led.write_text(json.dumps({"items": {"1": {}}}), encoding="utf-8")
    assert d.load_unreachable(str(led)) == {"1"} and d.load_unreachable("") == set() and d.load_unreachable(str(tmp_path / "none.json")) == set()


def test_report_builds_unreachable_section_and_ledger(tmp_path, monkeypatch):
    """レポートの頭に『届かない自治体(別扱い)』の節が出て、台帳が更新される。除外ではない(調査の対象は変わらない)。"""
    from localgov_crawler import survey as sv
    U = "robots_unreachable"
    ss = [{**_survey("43423", "南小国町", U, "dns"), "run": {"route": "weekly_pdf_kumamoto"}}, {**_survey("43423", "南小国町", U, "dns"), "run": {"route": "weekly_ev_kumamoto"}}]
    monkeypatch.setattr(sv, "load_surveys", lambda root, kw, route: [s for s in ss if s["run"]["route"] == route])
    monkeypatch.setattr(sv, "stats_of", lambda s: {"pdf_pages": 0, "ocr_pages": 0, "external_pages": 0, "external_hosts": []})
    monkeypatch.setattr(sv, "compliance", lambda surveys: {"requests": 0, "untimed_requests": 0, "interval_violations": 0, "timed_pairs": 0, "worst_gap": None, "reservation_fetched": 0, "robots_skipped": 0})
    cfg = {**CFG, "extra_keywords": []}
    ledger = {}
    text = report_mod.build(cfg, "2027-01-01", tmp_path, ledger_out=ledger)
    assert text.index("## 届かない自治体(別扱い)") < text.index("## ワード調査")
    assert "熊本県南小国町 | dns | 1週 | 2027-01-01" in text and "届かない自治体: **1**" in text
    assert ledger["items"]["43423"]["consecutive"] == 1
    assert "--unreachable data/summary/weekly/unreachable.json" in (ROOT / ".github/workflows/weekly-batch.yml").read_text(encoding="utf-8")
