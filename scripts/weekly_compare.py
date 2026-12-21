"""週次バッチの2回分の比較(D-203)。新しく見つかったページ・自治体・ワード、ロボットファイルに届かない自治体の増減を、前回と今回で一覧にする。

`weekly_diff.py`(実行の最後に自動で出る差分)との違い:
  - 一部の県の段階が失敗して更新されなかった週に、その県・段階を『古い可能性』として分ける(データの鮮度)
  - 自治体の増減に、調査の結果(調査できたか・上限で止まったか)から推定した理由をつける
  - ワードの表記(グラウンドゴルフ/グランドゴルフ…)ごとの増減
  - ロボットファイルに届かない自治体の増減(原因つき)

前回・今回は、どちらもリポジトリのルート(git worktree などで前回のコミットを取り出したもの)で渡す。
  git worktree add --no-checkout /tmp/prev <前回のコミット> && git -C /tmp/prev sparse-checkout set --no-cone '/data/export/weekly/' '/data/survey/*/weekly_*/[0-9][0-9]/*.json' && git -C /tmp/prev checkout
  python3 scripts/weekly_compare.py --fetch-jobs <RUN_ID> --stage-out data/summary/weekly_compare/2026-12-18/stage_status.json     # 段階ごとの成否(gh が要る)
  python3 scripts/weekly_compare.py --prev-root /tmp/prev --new-root . --stage-status data/summary/weekly_compare/2026-12-18/stage_status.json \\
      --out data/summary/weekly_compare/2026-12-18 --prev-label 2026-12-12 --new-label 2026-12-18
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import weekly_diff as wd  # noqa: E402  (TARGETS・差分・年度の目安を使い回す)

STAGES = ("survey_facility", "survey_event", "extract", "events")
STAGE_LABEL = {"survey_facility": "ワード調査(施設側)", "survey_event": "イベント探索", "extract": "施設の詳細", "events": "イベントの詳細"}
# CSVのデータごとに、どの段階の更新に依存するか。(主な段階, 元になる調査の段階)。主な段階が失敗なら『古い』、元になる調査だけ失敗なら『一部古い』
DATASET_STAGES = {
    "facility": (("survey_facility",), ()),                           # grandgolf_places/events/others/pdfs.csv
    "event_focus": (("survey_event",), ()),                           # event_focus/*.csv
    "places_detail": (("extract",), ("survey_facility",)),            # 施設の詳細
    "events_detail": (("events",), ("survey_facility", "survey_event")),  # イベントの詳細
}
DATASET_LABEL = {"facility": "ワード調査(施設側)", "event_focus": "イベント探索", "places_detail": "施設の詳細", "events_detail": "イベントの詳細"}

# 調査のroute。grandgolf は施設側とイベント探索側の2本、追加のワードは1本
SURVEY_ROUTES = {
    "grandgolf": (("facility", "weekly_pdf_"), ("event", "weekly_ev_")),
    "ultimate": (("ultimate", "weekly_ult_"),),
}
SEP = re.compile(r"[\s・･\-]")


# ---------- 段階の成否(GitHub Actions) ----------

def fetch_jobs(run_id: str, repo: str) -> dict:
    """Actionsの1回の実行のジョブから、県×段階の成否を作る。段階の全ジョブが success のときだけ ok。"""
    jobs: list[dict] = []
    page = 1
    while True:
        out = subprocess.run(["gh", "api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&page={page}", "--jq", ".jobs"], capture_output=True, text=True, check=True).stdout
        part = json.loads(out)
        jobs += part
        if len(part) < 100:
            break
        page += 1
    st: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    detail: list[dict] = []
    for j in jobs:
        m = re.match(r"prefecture \((\S+?),", j["name"])
        if not m:
            continue
        pref = m.group(1)
        stage = j["name"].split(" / ")[1].strip() if " / " in j["name"] else ""
        st[pref][stage].append(j["conclusion"])
        if j["conclusion"] not in ("success",) and stage in STAGES:
            detail.append({"prefecture": pref, "stage": stage, "job": j["name"].split(" / ", 1)[1], "conclusion": j["conclusion"],
                           "failed_steps": [s["name"] for s in j["steps"] if s["conclusion"] == "failure"]})
    stages = {p: {s: ("ok" if v and all(c == "success" for c in v) else "ng") for s, v in d.items() if s in STAGES} for p, d in st.items()}
    return {"run_id": run_id, "repo": repo, "note": "県×段階の成否。ok=段階のジョブがすべて success、ng=失敗またはスキップ(古いデータが残る)。survey_extra(追加のワード)は対象外", "stages": stages, "not_ok_jobs": detail}


def freshness(stage_status: dict, pref: str, dataset: str) -> str:
    """県×データの鮮度: 更新 / 一部古い / 古い。段階の成否が無い県は『更新』とみなす。"""
    s = stage_status.get("stages", {}).get(pref, {})
    main, inputs = DATASET_STAGES[dataset]
    if any(s.get(x) == "ng" for x in main):
        return "古い"
    if any(s.get(x) == "ng" for x in inputs):
        return "一部古い"
    return "更新"


def dataset_of(fname: str) -> str:
    if fname.startswith("event_focus/"):
        return "event_focus"
    if "places_detail" in fname:
        return "places_detail"
    if "events_detail" in fname:
        return "events_detail"
    return "facility"


# ---------- ワードの表記 ----------

def load_spec(root: Path, keyword: str):
    from localgov_crawler.survey import KeywordSpec
    return KeywordSpec.load(root / "config" / "keywords" / f"{keyword}.json")


def forms_of(spec, text: str) -> list[str]:
    """抜粋から、ワードの一致した表記(NFKC・区切りを除いた形)を取り出す。取り出せなければ空。"""
    return [SEP.sub("", m.group(0)).lower() for m in spec.find(text or "")]


# ---------- 調査の結果(自治体ごと) ----------

def load_surveys(root: Path, keyword: str) -> dict[str, dict[str, dict]]:
    """{kind: {自治体コード: 要約}}。kind は facility/event(grandgolf)、ultimate(追加のワード)。"""
    out: dict[str, dict[str, dict]] = {}
    for kind, prefix in SURVEY_ROUTES[keyword]:
        d: dict[str, dict] = {}
        for p in sorted((root / "data" / "survey" / keyword).glob(f"{prefix}*/[0-9][0-9]/*.json")):
            j = json.loads(p.read_text(encoding="utf-8"))
            m = j.get("municipality", {})
            pages = j.get("pages") or []
            d[m.get("code") or p.stem] = {
                "prefecture": m.get("prefecture", ""), "name": m.get("name", ""), "route": (j.get("run") or {}).get("route", p.parent.parent.name),
                "outcome": j.get("outcome", ""), "failure_class": j.get("failure_class", ""), "robots_error": j.get("robots_error") or "",
                "found": bool(j.get("found")), "stopped": j.get("stopped", ""), "pages_fetched": j.get("pages_fetched") or len(pages),
                "hit_pages": sum(1 for x in pages if x.get("hit")), "external_found": bool(j.get("external_found")), "finished_at": ((j.get("run") or {}).get("finished_at") or "")[:10], "late_retried": bool(j.get("late_retried")),
            }
        out[kind] = d
    return out


# ---------- ページの差分 ----------

def targets_of(keyword: str):
    return wd.TARGETS if keyword == "grandgolf" else wd.survey_targets(keyword)


def base_dir(root: Path, keyword: str) -> Path:
    return root / "data" / "export" / "weekly" / ("" if keyword == "grandgolf" else keyword)


NAME_KEYS, URL_KEYS, NOTE_KEYS = wd.NAME_KEYS, wd.URL_KEYS, wd.NOTE_KEYS


def page_rows(prev_root: Path, new_root: Path, keyword: str, stage_status: dict, spec, has_prev: bool):
    """(ページの差分の行, 項目ごとの集計, 自治体ごとの集計用 prev/new 行)。"""
    rows: list[dict] = []
    summary: list[dict] = []
    prev_all: dict[str, list[dict]] = {}
    new_all: dict[str, list[dict]] = {}
    for fname, label, key in targets_of(keyword):
        prev = wd.read(base_dir(prev_root, keyword) / fname) if has_prev else []
        new = wd.read(base_dir(new_root, keyword) / fname)
        prev_all[fname], new_all[fname] = prev, new
        added, removed = wd.diff(prev, new, key) if has_prev else (list(new), [])
        ds = dataset_of(fname)
        for kind, rs in ((("新しい" if has_prev else "初回(比較なし)"), added), ("無くなった", removed)):
            for r in rs:
                first = lambda keys: next((r[k] for k in keys if r.get(k)), "")  # noqa: E731
                note = first(NOTE_KEYS)
                rows.append({
                    "区分": kind, "項目": label, "都道府県": r.get("prefecture", ""), "自治体コード": r.get("municipality_code", ""), "自治体名": r.get("municipality_name", ""),
                    "名称": first(NAME_KEYS), "URL": first(URL_KEYS), "日付・住所": r.get("date_start", "") or r.get("address", ""), "根拠・抜粋": note[:150],
                    "ワードの表記": "・".join(dict.fromkeys(forms_of(spec, r.get("matched_text", "") or note))), "年度の目安": wd.year_hint(r) or "",
                    "データの鮮度": freshness(stage_status, r.get("prefecture", ""), ds) if keyword == "grandgolf" else "更新",
                })
        summary.append({"項目": label, "前回": len(prev), "今回": len(new), "新しい": len(added), "無くなった": len(removed)})
    return rows, summary, prev_all, new_all


# ---------- 自治体の増減 ----------

HIT_FILES = [t for t in wd.TARGETS if "_detail" not in t[0] and "pdfs" not in t[0]]  # weekly_diff.py と同じ定義(場所・イベント・団体 × 通常・イベント探索)


def towns_of(files: dict[str, list[dict]], keyword: str) -> dict[str, dict]:
    """ワードのあったページのある自治体。{コード: {県, 名前, ページ数}}"""
    names = {f for f, _, _ in (HIT_FILES if keyword == "grandgolf" else [t for t in wd.survey_targets(keyword) if "pdfs" not in t[0]])}
    out: dict[str, dict] = {}
    for fname, rows in files.items():
        if fname not in names:
            continue
        for r in rows:
            d = out.setdefault(r["municipality_code"], {"prefecture": r.get("prefecture", ""), "name": r.get("municipality_name", ""), "pages": 0})
            d["pages"] += 1
    return out


def survey_cell(s: dict | None) -> str:
    if not s:
        return "結果なし"
    t = s["outcome"] + (f"/{s['failure_class']}" if s["failure_class"] else "")
    return f"{t}・取得{s['pages_fetched']}・ワードのページ{s['hit_pages']}" + (f"・上限で停止({s['stopped']})" if s["stopped"] in ("max_pages", "max_requests") else "")


def reason_for(kind: str, pc: dict, nc: dict, stale_kinds: set[str]) -> str:
    """増減の理由の推定。pc・nc は kind→survey要約。"""
    notes = []
    ok = lambda s: bool(s) and s["outcome"] == "surveyed"  # noqa: E731
    for k in pc.keys() | nc.keys():
        p, n = pc.get(k), nc.get(k)
        tag = {"facility": "施設側", "event": "イベント探索側", "ultimate": ""}.get(k, k)
        if k in stale_kinds:
            notes.append(f"{tag}は今回更新されず(古い)")
            continue
        if ok(p) and not ok(n) and n and n["failure_class"].endswith("robots_disallowed"):
            notes.append(f"{tag}: 前回は調査できたが、今回は入口がrobots.txtで不許可になり取得せず(規約どおり。サイト側の設定変更)")
        elif ok(p) and not ok(n):
            notes.append(f"{tag}: 前回は調査できたが今回は調査できず({n['outcome']}/{n['failure_class']})=取り損ない" if n else f"{tag}: 今回の結果なし")
        elif not ok(p) and ok(n):
            notes.append(f"{tag}: 前回は調査できず({p['outcome']}/{p['failure_class']})、今回は調査できた" if p else f"{tag}: 今回から調査できた")
        elif ok(p) and ok(n):
            shrunk = p["pages_fetched"] >= 20 and n["pages_fetched"] <= p["pages_fetched"] * 0.6
            if shrunk:
                notes.append(f"{tag}: 取得したページ数が {p['pages_fetched']}→{n['pages_fetched']} と大きく減った(取りこぼしの可能性)")
            if n["stopped"] in ("max_pages", "max_requests") and p["stopped"] not in ("max_pages", "max_requests"):
                notes.append(f"{tag}: 今回は上限で止まった(取りこぼしの可能性)")
            elif kind == "無くなった" and p["external_found"] and not n["external_found"] and not n["hit_pages"]:
                notes.append(f"{tag}: 調査は成功。前回は外部サイト(民間・協会など)のページにだけあったワードが、今回は見つからず(外部リンクのたどり方の揺らぎ)")
            elif kind == "新しく" and n["external_found"] and not p["external_found"] and not p["hit_pages"]:
                notes.append(f"{tag}: 調査は成功。外部サイト(民間・協会など)のページにだけワードが見つかった")
            elif kind == "無くなった" and p["hit_pages"] and not n["hit_pages"]:
                notes.append(f"{tag}: 調査は成功。前回あったワードのページが今回は見つからず(掲載終了・改修・揺らぎ)")
            elif kind == "新しく" and not p["hit_pages"] and n["hit_pages"]:
                notes.append(f"{tag}: 調査は成功。今回ワードのページが見つかった(新規掲載・たどり方の揺らぎ)")
    return " / ".join(notes)


def urls_of(files: dict[str, list[dict]], keyword: str) -> dict[str, list[str]]:
    names = {f for f, _, _ in (HIT_FILES if keyword == "grandgolf" else [t for t in wd.survey_targets(keyword) if "pdfs" not in t[0]])}
    out: dict[str, list[str]] = defaultdict(list)
    for fname, rows in files.items():
        if fname in names:
            for r in rows:
                if r.get("page_url") and r["page_url"] not in out[r["municipality_code"]]:
                    out[r["municipality_code"]].append(r["page_url"])
    return out


def municipality_rows(prev_files, new_files, keyword, prev_sv, new_sv, stage_status, has_prev):
    pt, nt = towns_of(prev_files, keyword), towns_of(new_files, keyword)
    pu, nu = urls_of(prev_files, keyword), urls_of(new_files, keyword)
    rows = []
    allcodes = sorted(set(pt) | set(nt))
    for c in allcodes:
        pd_, nd = pt.get(c), nt.get(c)
        if has_prev and bool(pd_) == bool(nd):
            continue
        kind = ("新しく見つかった" if nd else "無くなった") if has_prev else "初回(比較なし)"
        info = nd or pd_
        pc = {k: prev_sv[k].get(c) for k in prev_sv if prev_sv[k].get(c)}
        nc = {k: new_sv[k].get(c) for k in new_sv if new_sv[k].get(c)}
        pref = info["prefecture"]
        stale = {k for k, ds in (("facility", "facility"), ("event", "event_focus")) if keyword == "grandgolf" and freshness(stage_status, pref, ds) == "古い"}
        k2 = "新しく" if nd else "無くなった"
        rows.append({
            "区分": kind, "都道府県": pref, "自治体コード": c, "自治体名": info["name"], "前回のページ数": pd_["pages"] if pd_ else 0, "今回のページ数": nd["pages"] if nd else 0,
            "前回の調査(施設側)": survey_cell(pc.get("facility") or pc.get("ultimate")), "今回の調査(施設側)": survey_cell(nc.get("facility") or nc.get("ultimate")),
            "前回の調査(イベント探索側)": survey_cell(pc.get("event")) if "event" in prev_sv else "", "今回の調査(イベント探索側)": survey_cell(nc.get("event")) if "event" in new_sv else "",
            "理由の推定": reason_for(k2, pc, nc, stale) if has_prev else "", "ページの例(前回にあった/今回あった)": " ".join((nu if nd else pu).get(c, [])[:2]), "データの鮮度": ("古い可能性あり" if stale else "更新") if keyword == "grandgolf" else "更新",
        })
    return rows, len(pt), len(nt)


# ---------- ワード ----------

def word_rows(prev_files, new_files, keyword, spec, has_prev):
    """表記ごと(ページ数・自治体数)と、自治体ごとに新しく出た表記。ワードのあったページ(場所・イベント・団体 × 通常・イベント探索)から数える。"""
    names = {f for f, _, _ in (HIT_FILES if keyword == "grandgolf" else [t for t in wd.survey_targets(keyword) if "pdfs" not in t[0]])}

    def count(files):
        pages, towns, unparsed, by_town = Counter(), defaultdict(set), 0, defaultdict(set)
        for fname, rows in files.items():
            if fname not in names:
                continue
            for r in rows:
                fs = set(forms_of(spec, r.get("matched_text", "")))
                if not fs:
                    unparsed += 1
                for f in fs:
                    pages[f] += 1
                    towns[f].add(r["municipality_code"])
                    by_town[r["municipality_code"]].add(f)
        return pages, towns, unparsed, by_town

    pp, pt, pu, pb = count(prev_files) if has_prev else (Counter(), defaultdict(set), 0, defaultdict(set))
    np_, nt, nu, nb = count(new_files)
    rows = []
    for f in sorted(set(pp) | set(np_), key=lambda x: -np_.get(x, 0)):
        status = ("初回(比較なし)" if not has_prev else "新しい表記" if f not in pp else "無くなった表記" if f not in np_ else "")
        rows.append({"ワードの表記": f, "前回のページ数": pp.get(f, 0), "今回のページ数": np_.get(f, 0), "増減": np_.get(f, 0) - pp.get(f, 0),
                     "前回の自治体数": len(pt.get(f, ())), "今回の自治体数": len(nt.get(f, ())), "区分": status})
    rows.append({"ワードの表記": "(表記を取り出せなかった行)", "前回のページ数": pu, "今回のページ数": nu, "増減": nu - pu, "前回の自治体数": "", "今回の自治体数": "", "区分": "抜粋が途中で切れている等"})
    names_ = {}
    for files in (prev_files, new_files):
        for fname, rs in files.items():
            if fname in names:
                for r in rs:
                    names_[r["municipality_code"]] = (r.get("prefecture", ""), r.get("municipality_name", ""))
    by_town_rows = []
    for c in sorted(nb):
        gained = sorted(nb[c] - pb.get(c, set())) if has_prev else sorted(nb[c])
        if gained and (not has_prev or pb.get(c)):  # 前回もワードのあった自治体に、新しい表記が出たものだけ(自治体ごと新しいものは自治体の一覧のほう)
            by_town_rows.append({"都道府県": names_[c][0], "自治体コード": c, "自治体名": names_[c][1], "新しく出た表記": "・".join(gained), "前回の表記": "・".join(sorted(pb.get(c, ()))), "今回の表記": "・".join(sorted(nb[c]))})
    return rows, by_town_rows


# ---------- ロボットファイルに届かない自治体 ----------

def robots_rows(prev_sv, new_sv, keyword, stage_status, has_prev, grandgolf_sv=None):
    """ロボットファイルに届かない(robots_unreachable)自治体の増減。施設側・イベント探索側のどちらかで届かなければ『届かない』。側ごとの状態も出す。"""
    kind_label = {"facility": "施設側", "event": "イベント探索側", "ultimate": "追加のワード"}
    stale_ds = {"facility": "facility", "event": "event_focus"}

    def bad(sv):
        return {c: s for d in sv.values() for c, s in d.items() if s["failure_class"] == "robots_unreachable"}

    def state(sv, kind, c, stale=False):
        s = sv.get(kind, {}).get(c)
        if not s:
            return "結果なし"
        t = f"届かない({s['robots_error'] or '原因の記録なし'})" if s["failure_class"] == "robots_unreachable" else (s["outcome"] + (f"/{s['failure_class']}" if s["failure_class"] else ""))
        return t + ("・今回更新されず(前回のまま)" if stale else "")

    prev_bad = {c for k in prev_sv for c, s in prev_sv[k].items() if s["failure_class"] == "robots_unreachable"}
    new_bad = {c for k in new_sv for c, s in new_sv[k].items() if s["failure_class"] == "robots_unreachable"}
    gg_new = {c for d in (grandgolf_sv or {}).values() for c, s in d.items() if s["failure_class"] == "robots_unreachable"}
    rows = []
    for c in sorted(prev_bad | new_bad):
        info = next(s for sv in (new_sv, prev_sv) for d in sv.values() for cc, s in d.items() if cc == c)
        pref = info["prefecture"]
        status = "初回(比較なし)" if not has_prev else "継続して届かない" if c in prev_bad and c in new_bad else "新たに届かない" if c in new_bad else "届くようになった"
        row = {"区分": status, "都道府県": pref, "自治体コード": c, "自治体名": info["name"]}
        stale_any = False
        side = []
        for k, lab in kind_label.items():
            if k not in new_sv:
                continue
            stale = keyword == "grandgolf" and freshness(stage_status, pref, stale_ds[k]) == "古い"
            stale_any = stale_any or stale
            row[f"前回({lab})"] = state(prev_sv, k, c) if has_prev else ""
            row[f"今回({lab})"] = state(new_sv, k, c, stale)
            pb_ = prev_sv.get(k, {}).get(c, {}).get("failure_class") == "robots_unreachable"
            nb_ = new_sv.get(k, {}).get(c, {}).get("failure_class") == "robots_unreachable"
            if has_prev and not stale and pb_ != nb_:
                side.append(f"{lab}: " + ("届くようになった" if pb_ else "新たに届かない"))
            elif has_prev and stale and pb_:
                side.append(f"{lab}: 更新されず状態は不明(前回は届かない)")
        row["側ごとの変化"] = " / ".join(side)
        row["最後のやり直しの回で試した"] = "はい" if any(new_sv[k].get(c, {}).get("late_retried") for k in new_sv) else ""
        row["データの鮮度"] = "一部古い(更新されなかった側は前回の状態のまま)" if stale_any else "更新"
        row["備考"] = ("グラウンドゴルフの調査(12/18)でも届かない" if c in gg_new else "グラウンドゴルフの調査(12/18)では届いた=この回だけの不通の可能性") if keyword != "grandgolf" and grandgolf_sv else ""
        rows.append(row)
    order = {"新たに届かない": 0, "届くようになった": 1, "継続して届かない": 2, "初回(比較なし)": 3}
    rows.sort(key=lambda r: (order[r["区分"]], r["自治体コード"]))
    return rows, len(prev_bad), len(new_bad)


# ---------- 県ごとの状況 ----------

def prefecture_rows(stage_status, page_rows_, muni_rows_, prev_files, new_files, keyword):
    prefs = sorted({r["prefecture"] for fs in (prev_files, new_files) for rs in fs.values() for r in rs} | set(stage_status.get("stages", {})), key=lambda p: p)
    pt, nt = towns_of(prev_files, keyword), towns_of(new_files, keyword)
    cnt = lambda rs, key, val: sum(1 for r in rs if r["都道府県"] == key and r["区分"] == val)  # noqa: E731
    out = []
    for p in prefs:
        s = stage_status.get("stages", {}).get(p, {})
        stale_stages = [STAGE_LABEL[x] for x in STAGES if s.get(x) == "ng"]
        out.append({
            "都道府県": p, **{STAGE_LABEL[x]: ("×(更新されず)" if s.get(x) == "ng" else "○") for x in STAGES},
            "ワードのあった自治体(前回)": sum(1 for d in pt.values() if d["prefecture"] == p), "ワードのあった自治体(今回)": sum(1 for d in nt.values() if d["prefecture"] == p),
            "新しいページ": cnt(page_rows_, p, "新しい"), "無くなったページ": cnt(page_rows_, p, "無くなった"),
            "新しく見つかった自治体": cnt(muni_rows_, p, "新しく見つかった"), "無くなった自治体": cnt(muni_rows_, p, "無くなった"),
            "扱い": ("別扱い(古い可能性): " + "・".join(stale_stages) + "が更新されず、前回(12/12)のデータが残る") if stale_stages else "",
        })
    return out


# ---------- 出力 ----------

def write_csv(path: Path, rows: list[dict], cols: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = cols or (list(rows[0].keys()) if rows else ["(該当なし)"])
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def write_xlsx(path: Path, sheets: list[tuple[str, list[dict]]]) -> None:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError:  # openpyxl はプロジェクトの依存ではない。無ければExcelは作らない(CSVは出ている)
        print("openpyxl が無いので Excel は作らない(pip install openpyxl で作れる)", file=sys.stderr)
        return
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets:
        ws = wb.create_sheet(name[:31])
        cols = list(rows[0].keys()) if rows else ["(該当なし)"]
        ws.append(cols)
        for r in rows:
            ws.append([r.get(c, "") for c in cols])
        for c in ws[1]:
            c.font = Font(bold=True)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for i, c in enumerate(cols, 1):
            width = max([len(str(c))] + [len(str(r.get(c, ""))) for r in rows[:300]])
            ws.column_dimensions[ws.cell(1, i).column_letter].width = min(max(8, width * 1.6), 60)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def run(a) -> dict:
    prev_root, new_root, out = Path(a.prev_root), Path(a.new_root), Path(a.out)
    stage_status = json.loads(Path(a.stage_status).read_text(encoding="utf-8")) if a.stage_status else {"stages": {}}
    result: dict[str, dict] = {}
    sheets: list[tuple[str, list[dict]]] = []
    for keyword in a.keywords:
        has_prev = bool(list(base_dir(prev_root, keyword).glob("*.csv")))  # 前回のCSVが無い(追加のワードの初回)ときは、今回を全件『初回(比較なし)』として出す
        spec = load_spec(new_root, keyword)
        prows, psum, prev_files, new_files = page_rows(prev_root, new_root, keyword, stage_status, spec, has_prev)
        prev_sv, new_sv = (load_surveys(prev_root, keyword) if has_prev else {k: {} for k, _ in SURVEY_ROUTES[keyword]}), load_surveys(new_root, keyword)
        mrows, n_prev, n_new = municipality_rows(prev_files, new_files, keyword, prev_sv, new_sv, stage_status, has_prev)
        wrows, wtown = word_rows(prev_files, new_files, keyword, spec, has_prev)
        gg_new = load_surveys(new_root, "grandgolf") if keyword != "grandgolf" else None
        rrows, rp, rn = robots_rows(prev_sv, new_sv, keyword, stage_status, has_prev, gg_new)
        d = out
        write_csv(d / f"{keyword}_pages.csv", prows, ["区分", "項目", "都道府県", "自治体コード", "自治体名", "名称", "URL", "日付・住所", "根拠・抜粋", "ワードの表記", "年度の目安", "データの鮮度"])
        write_csv(d / f"{keyword}_municipalities.csv", mrows, ["区分", "都道府県", "自治体コード", "自治体名", "前回のページ数", "今回のページ数", "前回の調査(施設側)", "今回の調査(施設側)", "前回の調査(イベント探索側)", "今回の調査(イベント探索側)", "理由の推定", "ページの例(前回にあった/今回あった)", "データの鮮度"])
        write_csv(d / f"{keyword}_words.csv", wrows)
        write_csv(d / f"{keyword}_words_by_municipality.csv", wtown, ["都道府県", "自治体コード", "自治体名", "新しく出た表記", "前回の表記", "今回の表記"])
        write_csv(d / f"{keyword}_robots.csv", rrows)
        write_csv(d / f"{keyword}_summary_by_item.csv", psum)
        sheets += [(f"{keyword}_ページ", prows), (f"{keyword}_自治体", mrows), (f"{keyword}_ワード表記", wrows), (f"{keyword}_ワード自治体別", wtown), (f"{keyword}_ロボット", rrows)]
        item = {"has_prev": has_prev, "page_summary": psum, "municipalities": {"prev": n_prev, "new": n_new, "gained": sum(1 for r in mrows if r["区分"] == "新しく見つかった"), "lost": sum(1 for r in mrows if r["区分"] == "無くなった")},
                "robots": {"prev": rp, "new": rn, "new_unreachable": sum(1 for r in rrows if r["区分"] == "新たに届かない"), "recovered": sum(1 for r in rrows if r["区分"] == "届くようになった"), "continuing": sum(1 for r in rrows if r["区分"] == "継続して届かない")},
                "words": [r for r in wrows if r["今回のページ数"] or r["前回のページ数"]][:12], "pages_by_kind": {f"{k[0]}|{k[1]}": v for k, v in Counter((r["区分"], r["データの鮮度"]) for r in prows).items()}}
        if keyword == "grandgolf":
            prefs = prefecture_rows(stage_status, prows, mrows, prev_files, new_files, keyword)
            write_csv(d / "grandgolf_prefectures.csv", prefs)
            sheets.insert(0, ("県ごとの状況", prefs))
            item["prefectures"] = prefs
        result[keyword] = item
    write_xlsx(out / f"weekly_compare_{a.new_label}.xlsx", sheets)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prev-root")
    ap.add_argument("--new-root", default=".")
    ap.add_argument("--out")
    ap.add_argument("--stage-status", default="", help="--fetch-jobs で作った段階の成否のJSON")
    ap.add_argument("--keywords", nargs="+", default=["grandgolf", "ultimate"])
    ap.add_argument("--prev-label", default="前回")
    ap.add_argument("--new-label", default="今回")
    ap.add_argument("--fetch-jobs", default="", metavar="RUN_ID", help="Actionsの実行のジョブから、県×段階の成否を取り出す(gh が要る)")
    ap.add_argument("--repo", default="kumechang/local-gov-clawler")
    ap.add_argument("--stage-out", default="")
    ap.add_argument("--json", default="", help="集計の結果をJSONで書く")
    a = ap.parse_args()
    if a.fetch_jobs:
        data = fetch_jobs(a.fetch_jobs, a.repo)
        text = json.dumps(data, ensure_ascii=False, indent=1)
        if a.stage_out:
            Path(a.stage_out).parent.mkdir(parents=True, exist_ok=True)
            Path(a.stage_out).write_text(text + "\n", encoding="utf-8")
        print(text if not a.stage_out else f"{len(data['stages'])}県の段階の成否を {a.stage_out} に書いた(ngの県: {sorted(p for p, s in data['stages'].items() if 'ng' in s.values())})")
        return 0
    if not (a.prev_root and a.out):
        ap.error("--prev-root と --out が要る")
    res = run(a)
    if a.json:
        Path(a.json).write_text(json.dumps(res, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    for k, v in res.items():
        print(k, v["municipalities"], v["robots"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
