"""毎週の自動実行(weekly-batch)の結果を集計して、Markdownのレポートにする(D-154)。

  python3 scripts/weekly_report.py --week 2026-11-07 --out data/summary/weekly/latest.md
  python3 scripts/weekly_report.py --list detail     # 施設・イベントの詳細のroute名を空白区切りで出す
  python3 scripts/weekly_report.py --list extra-keywords                  # 追加のワード(D-189)の名前を空白区切りで出す
  python3 scripts/weekly_report.py --list extra-routes --keyword ultimate # その追加のワードの調査のroute名
"""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).parent.parent
LEDGER = "data/summary/weekly/unreachable.json"  # 届かない自治体の台帳(D-212)。週次バッチが更新してコミットする
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))


def routes(cfg: dict, kind: str) -> list[str]:
    prefix = {"facility": cfg["facility_route_prefix"], "event": cfg["event_route_prefix"], "detail": cfg["detail_route_prefix"]}[kind]
    return [prefix + p["slug"] for p in cfg["prefectures"]]


def extra_keywords(cfg: dict) -> list[dict]:
    """動かす追加のワード(D-189)。計画(plan_weekly_batch)と同じ条件で選ぶ。"""
    from plan_weekly_batch import active_extras
    return active_extras(cfg)[0]


def extra_routes(cfg: dict, ex: dict) -> list[str]:
    from plan_weekly_batch import extra_slugs
    return [ex["route_prefix"] + slug for slug in extra_slugs(cfg, ex)]


# 別扱いにする自治体(D-212): ロボットファイルに届かず、調べた全部のroute(施設側・イベント探索側)で1ページも調べられなかった自治体。除外はせず、毎週また試す
UNREACHABLE_CLASS = "robots_unreachable"
UNREACHABLE_HINTS = {
    "dns": "名前が引けない。自治体マスターの official_url が古い(ドメイン変更)可能性。ネットワークに出られる環境で確認して直す",
    "tls": "TLSの接続に失敗。古い設定・証明書の不備、または実行環境のIPからの接続を遮断している可能性。証明書の検証は外さない",
    "timeout": "応答なし。実行環境のIPが遮断されている可能性",
    "http_5xx": "サイト側の過負荷か停止",
}


def unreachable_of(surveys: list[dict]) -> dict[str, dict]:
    """別扱いにする自治体 {自治体コード: {name, prefecture, cause}}。その自治体の結果がすべて robots_unreachable のもの。
    片方のrouteだけ届かなかった自治体は含めない(もう片方で調べられている=一時的な不通)。"""
    by: dict[str, list[dict]] = {}
    for s_ in surveys:
        by.setdefault(s_["municipality"]["code"], []).append(s_)
    out = {}
    for code, rs in by.items():
        if all(r.get("failure_class") == UNREACHABLE_CLASS for r in rs):
            m = rs[0]["municipality"]
            causes = Counter(r.get("robots_error") or "不明" for r in rs)
            out[code] = {"name": m.get("name", ""), "prefecture": m.get("prefecture", ""), "cause": causes.most_common(1)[0][0]}
    return out


def partly_unreachable_of(surveys: list[dict], unreachable: dict) -> dict[str, str]:
    """片方のrouteだけ届かなかった自治体(別扱いにはしない。参考)。{コード: 名前}"""
    return {s_["municipality"]["code"]: s_["municipality"].get("name", "") for s_ in surveys if s_.get("failure_class") == UNREACHABLE_CLASS and s_["municipality"]["code"] not in unreachable}


def update_ledger(prev: dict, current: dict[str, dict], week: str, seen_codes: set[str]) -> dict:
    """別扱いの台帳(data/summary/weekly/unreachable.json)を更新する。
    items: 今届かない自治体(first_week=最初に届かなかった週、consecutive=連続の週数)。recovered: 届くようになった自治体。
    今週の結果が無い自治体(段階の失敗など)は、届いたとも届かないとも言えないので、前回のまま持ち越す。同じ週を2回実行しても数えが増えない。"""
    prev_items = prev.get("items", {})
    same_week = prev.get("week") == week
    items, recovered = {}, dict(prev.get("recovered", {}))
    for code, info in current.items():
        old = prev_items.get(code)
        if old and same_week:
            consecutive = old.get("consecutive", 1)
        else:
            consecutive = (old.get("consecutive", 1) if old else 0) + 1
        items[code] = {**info, "first_week": old.get("first_week", week) if old else week, "last_week": week, "consecutive": consecutive}
        recovered.pop(code, None)
    for code, old in prev_items.items():
        if code in current:
            continue
        if code not in seen_codes:
            items[code] = {**old, "carried_over": True}  # 今週は結果なし=持ち越し
        else:
            recovered[code] = {**old, "recovered_week": week}
    return {"week": week, "items": dict(sorted(items.items())), "recovered": dict(sorted(recovered.items()))}


def unreachable_section(current: dict[str, dict], ledger: dict, partly: dict[str, str], n_target: int) -> list[str]:
    lines = ["## 届かない自治体(別扱い)", "",
             "ロボットファイルに届かず、施設側・イベント探索側のどちらでも1ページも調べられなかった自治体。**除外はせず、毎週また試す**(届けば通常の自治体に戻る)。調査率などは、含める数と除く数を並べて出す。", "",
             f"- 届かない自治体: **{len(current)}** / 対象 {n_target}(片方のrouteだけ届かなかった自治体は別扱いにせず、参考として {len(partly)} 件)"]
    if current:
        cause = Counter(v["cause"] for v in current.values())
        lines.append("- 原因の内訳: " + "、".join(f"{k} {n}" for k, n in cause.most_common()))
        lines += ["", "| 自治体コード | 自治体 | 原因 | 連続 | 最初の週 |", "|---|---|---|---|---|"]
        for code, v in sorted(current.items()):
            it = ledger["items"].get(code, {})
            lines.append(f"| {code} | {v['prefecture']}{v['name']} | {v['cause']} | {it.get('consecutive', 1)}週 | {it.get('first_week', '')} |")
        lines += [""] + [f"- {k}: {h}" for k, h in UNREACHABLE_HINTS.items() if k in cause]
    if ledger.get("recovered"):
        lines += ["", "- 届くようになった自治体(前回までは届かなかった): " + "、".join(f"{v['prefecture']}{v['name']}" for v in ledger["recovered"].values() if v.get("recovered_week") == ledger["week"]) or "なし"]
    carried = [v for v in ledger["items"].values() if v.get("carried_over")]
    if carried:
        lines.append(f"- 今週は結果が無く、前回のまま持ち越した自治体: {len(carried)}")
    if partly:
        lines.append("- 参考(片方のrouteだけ届かなかった): " + "、".join(f"{c} {n}" for c, n in sorted(partly.items())))
    return lines + [""]


def survey_section(title: str, surveys: list[dict], keyword: str, n_target: int, unreachable: dict | None = None) -> list[str]:
    from localgov_crawler import survey as sv
    rows = sv.survey_rows(surveys)
    surveyed = [r for r in rows if r["outcome"] == "surveyed"]
    found = [r for r in rows if r["found"]]
    capped = [r for r in surveyed if r["stopped"] == "max_pages"]
    capped_all = [r for r in surveyed if r["stopped"] in ("max_pages", "max_requests")]
    outcomes = Counter(r["outcome"] for r in rows if r["outcome"] != "surveyed")
    stopped = Counter(r["stopped"] for r in surveyed)
    stats = [sv.stats_of(s_) for s_ in surveys]  # 新しい形式は要約(page_stats)、古い形式は数え直す(D-182)
    pdf_pages = sum(x["pdf_pages"] for x in stats)
    ocr_pages = sum(x["ocr_pages"] for x in stats)
    ext_n = sum(x["external_pages"] for x in stats)
    ext_hosts = {h for x in stats for h in x["external_hosts"]}
    ext_munis = {s_["municipality"]["code"] for s_ in surveys if s_.get("external_found")}
    retried = sum(1 for s_ in surveys if s_.get("robots_retried"))
    late_tried = [s_ for s_ in surveys if s_.get("late_retried")]  # 実行の最後のやり直しの回(D-177)
    late_ok = sum(1 for s_ in late_tried if s_.get("outcome") == "surveyed")
    robots_failed = sum(1 for s_ in surveys if s_.get("failure_class") == "robots_unreachable")
    seed_modes = Counter(s_.get("seed_mode", "") for s_ in surveys if s_.get("seed_mode") not in ("normal", "", None))
    present = {s_["municipality"]["code"] for s_ in surveys}
    n_unreach = len(present & set(unreachable or {}))
    lines = [f"### {title}", "", f"- 結果がある自治体: {len(rows)} / 対象 {n_target}", f"- 調査できた: {len(surveyed)} ({(len(surveyed) / n_target if n_target else 0):.1%})"
             + (f"、**届かない自治体 {n_unreach} を除くと {len(surveyed)} / {n_target - n_unreach} ({(len(surveyed) / (n_target - n_unreach) if n_target > n_unreach else 0):.1%})**" if n_unreach else ""),
             f"- ワードがあった自治体: {len(found)}", f"- 上限で止まった: {len(capped_all)} ({(len(capped_all) / len(surveyed) if surveyed else 0):.2%})(うち max_pages {len(capped)}、max_requests {stopped.get('max_requests', 0)})", f"- PDFのページ: {pdf_pages}(うちOCRで読んだ {ocr_pages})"]
    if ext_n:
        lines.append(f"- 外部サイトのページ: {ext_n}({len(ext_hosts)}ホスト)、外部サイトにワードがあった自治体: {len(ext_munis)}")
    if retried:
        lines.append(f"- ロボットファイルをやり直して届いた自治体: {retried}")
    if late_tried:
        lines.append(f"- 最後のやり直しの回(ロボットファイルに届かなかった自治体): 試した {len(late_tried)}、届いて調べられた {late_ok}、それでも届かない {len(late_tried) - late_ok}")
    elif robots_failed:
        lines.append(f"- ロボットファイルに届かず調べられなかった自治体: {robots_failed}")
    rerr = Counter(s_.get("robots_error") or "不明" for s_ in surveys if s_.get("failure_class") == "robots_unreachable")
    if rerr:
        lines.append("- ロボットファイルに届かなかった原因の内訳: " + "、".join(f"{k} {v}" for k, v in rerr.most_common()))
    if seed_modes:
        lines.append("- 入口の作り直し: " + "、".join(f"{k} {v}" for k, v in seed_modes.most_common()))
    if outcomes:
        lines.append("- 調査できなかった内訳: " + "、".join(f"{k} {v}" for k, v in outcomes.most_common()))
    return lines + [""]


def load_compliance(root: Path, keyword: str, route_names: list[str], surveys: list[dict]) -> tuple[dict, str]:
    """取得ルールの遵守の集計。routeごとの集計(data/summary/compliance/<keyword>/<route>.json、D-179)を足し合わせる。
    集計が無いrouteは、調査の結果にリクエストの記録が残っていればそこから数える(古い形式)。(集計, 計測日の範囲)を返す。"""
    from localgov_crawler import survey as sv
    parts, days, rest = [], [], []
    for r in route_names:
        f = root / "data/summary/compliance" / keyword / f"{r}.json"
        if f.exists():
            d = json.loads(f.read_text(encoding="utf-8"))
            parts.append(d)
            days.append(d.get("surveyed_on", ""))
        else:
            rest.append(r)
    if rest:
        parts.append(sv.compliance([s for s in surveys if s["run"]["route"] in set(rest)]))
    days = sorted(x for x in days if x)
    return sv.merge_compliance(parts), (f"{days[0]}〜{days[-1]}" if days and days[0] != days[-1] else (days[0] if days else ""))


def compliance_section(c: dict, days: str = "") -> list[str]:
    timed = c["requests"] - c["untimed_requests"]
    lines = ["### 取得ルールの遵守", ""] + ([f"- 計測日: {days}"] if days else []) + [f"- リクエスト {c['requests']}(うち送信時刻を記録 {timed})", f"- 同じホストへの連続リクエストの間隔が1秒未満(0.95秒未満): **{c['interval_violations']}** / {c['timed_pairs']}組"
             + (f"(最小 {c['worst_gap'][0]}秒 自治体{c['worst_gap'][1]} {c['worst_gap'][2]})" if c["worst_gap"] else ""),
             f"- 予約・ログインらしいURLの取得: **{c['reservation_fetched']}**", f"- robots.txt の不許可で飛ばした回数: {c['robots_skipped']}"]
    if c["untimed_requests"]:
        lines.append(f"- 送信時刻なし(ヘッドレスブラウザの取得、または古い形式): {c['untimed_requests']}(計測外)")
    return lines + [""]


def extra_section(cfg: dict, ex: dict, items: list, root: Path, unreachable: dict | None = None) -> list[str]:
    """追加のワード(D-189)のレポート。調査だけ(施設・イベントの詳細は出さない)。対象の自治体数は、そのワードを回す県のぶんだけ。"""
    from localgov_crawler import survey as sv
    kw = ex["keyword"]
    slugs = extra_slugs_of(cfg, ex)
    names = {p["name"] for p in cfg["prefectures"] if p["slug"] in slugs}
    n_target = sum(1 for m in items if m.prefecture_name in names)
    rts = extra_routes(cfg, ex)
    surveys = [s for r in rts for s in sv.load_surveys(root / "data/survey", kw, r)]
    label = ex.get("label") or kw
    lines = [f"## 追加のワード: {label} (keyword: {kw})", "", f"- 対象の県: {len(slugs)}県({'、'.join(sorted(names))})。対象の自治体 {n_target}", f"- 調査の内容: ワード調査だけ(PDFを読む={'あり' if ex.get('read_pdf') else 'なし'}、OCR={'あり' if ex.get('ocr_pdf') else 'なし'}、外部サイト={'あり' if ex.get('follow_external') else 'なし'})", ""]
    lines += survey_section("ワード調査", surveys, kw, n_target, unreachable)
    rows = sv.survey_rows(surveys)
    by_pref = Counter(r["prefecture"] for r in rows if r["found"])
    lines += [f"- ワードがあった自治体の県別: " + ("、".join(f"{k} {v}" for k, v in sorted(by_pref.items())) if by_pref else "なし")]
    cats = load_categories(kw)  # 区分(D-199)。区分のあるワードだけ
    if cats:
        per = {name: {s_["municipality"]["code"] for s_ in surveys for p in s_["pages"] if name in (p.get("categories") or [])} for name, _ in cats}
        pages_n = {name: sum(1 for s_ in surveys for p in s_["pages"] if name in (p.get("categories") or [])) for name, _ in cats}
        both = set.intersection(*per.values()) if per else set()
        lines += ["- 区分ごとの自治体(ページ・PDF数): " + "、".join(f"{label} {len(per[name])}自治体({pages_n[name]})" for name, label in cats) + f"。両方 {len(both)}自治体"]
        lines.append("- 区分ごとの県別(上位): " + " / ".join(f"{label}: " + ("、".join(f"{k} {v}" for k, v in Counter(m["prefecture"] for m in (x["municipality"] for x in surveys) if m["code"] in per[name]).most_common(8)) or "なし") for name, label in cats))
    lines.append("")
    lines += compliance_section(*load_compliance(root, kw, rts, surveys))
    return lines


def load_categories(keyword: str) -> list[tuple[str, str]]:
    """ワード設定の区分(名前, 表示名)。区分が無いワードは空。"""
    d = json.loads((ROOT / "config/keywords" / f"{keyword}.json").read_text(encoding="utf-8"))
    return [(c["name"], c.get("label", c["name"])) for c in d.get("categories", [])]


def extra_slugs_of(cfg: dict, ex: dict) -> list[str]:
    from plan_weekly_batch import extra_slugs
    return extra_slugs(cfg, ex)


def build(cfg: dict, week: str, root: Path = ROOT, ledger_out: dict | None = None) -> str:
    """レポート本文を返す。ledger_out に dict を渡すと、別扱いの台帳(update_ledger)の更新結果を入れる(書き出しは呼び出し側)。"""
    from localgov_crawler import events as evm
    from localgov_crawler import extract as ex
    from localgov_crawler import municipalities as mun
    from localgov_crawler import survey as sv
    keyword = cfg["keyword"]
    items = mun.select(mun.load(mun.DEFAULT_MASTER), None, None, None, "municipality")
    n_target = len(items)
    fac = [s for r in routes(cfg, "facility") for s in sv.load_surveys(root / "data/survey", keyword, r)]
    evs = [s for r in routes(cfg, "event") for s in sv.load_surveys(root / "data/survey", keyword, r)]
    unreach = unreachable_of(fac + evs)
    ledger_file = root / LEDGER
    prev_ledger = json.loads(ledger_file.read_text(encoding="utf-8")) if ledger_file.exists() else {}
    ledger = update_ledger(prev_ledger, unreach, week, {s_["municipality"]["code"] for s_ in fac + evs})
    if ledger_out is not None:
        ledger_out.update(ledger)
    lines = [f"# 毎週の自動実行のレポート (keyword: {keyword}, 実行: {week})", ""]
    lines += unreachable_section(unreach, ledger, partly_unreachable_of(fac + evs, unreach), n_target)
    lines += ["## ワード調査", ""]
    lines += survey_section("PDF+OCRつき(施設・PDF)", fac, keyword, n_target, unreach)
    lines += survey_section("イベント専用の探索", evs, keyword, n_target, unreach)
    both = {s["municipality"]["code"] for s in fac + evs if s["found"]}
    ext_only = {s_["municipality"]["code"] for s_ in fac if s_.get("external_found")} - both
    pdf_hit = {s_["municipality"]["code"] for s_ in fac if any(p.get("role") == "pdf" and p.get("hit") for p in s_["pages"])}
    non_pdf = {s_["municipality"]["code"] for s_ in fac + evs if s_.get("nav_hits") or any(p.get("hit") and p.get("role") != "pdf" for p in s_["pages"])}
    lines += [f"- どちらかでワードがあった自治体(重複なし): {len(both)}", f"- 外部サイトだけで見つかった自治体(上の数に含まない): {len(ext_only)}", f"- PDFだけで見つかった自治体(上の数に含む): {len(pdf_hit - non_pdf)}", ""]
    lines += compliance_section(*load_compliance(root, keyword, routes(cfg, "facility") + routes(cfg, "event"), fac + evs))
    extra_lines = []
    for xk in extra_keywords(cfg):
        try:
            extra_lines += extra_section(cfg, xk, items, root, unreach)
        except Exception as e:  # 追加のワードの集計の失敗で、主のワードのレポートを止めない
            extra_lines += [f"## 追加のワード: {xk['keyword']}", "", f"- 集計に失敗した: {type(e).__name__}: {e}", ""]
    drows = [row for r in routes(cfg, "detail") for rec in ex.load_extracts(root / "data/extract", keyword, r) for row in ex.detail_rows(rec)]
    erows = [row for r in routes(cfg, "detail") for rec in evm.load_events(root / "data/events", keyword, r) for row in evm.event_rows(rec)]
    lines += ["## 施設の詳細", "", f"- 行数: {len(drows)}({len({r['municipality_code'] for r in drows})}自治体)", f"- 住所あり: {sum(1 for r in drows if r['address'])}、電話あり: {sum(1 for r in drows if r['phone'])}", "",
              "## イベントの詳細", "", f"- 行数: {len(erows)}({len({r['municipality_code'] for r in erows})}自治体)", f"- 開催日あり: {sum(1 for r in erows if r['date_start'])}、会場あり: {sum(1 for r in erows if r['venue'])}、期間内(令和7年度〜): {sum(1 for r in erows if r['period'] == '期間内')}", ""]
    return "\n".join(lines + extra_lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config/weekly_batch.json"))
    ap.add_argument("--week", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--list", choices=["facility", "event", "detail", "extra-keywords", "extra-routes"])
    ap.add_argument("--keyword", default="", help="--list extra-routes のとき、追加のワードの名前")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if args.list == "extra-keywords":
        print(" ".join(ex["keyword"] for ex in extra_keywords(cfg)))
        return 0
    if args.list == "extra-routes":
        ex = next((e for e in extra_keywords(cfg) if e["keyword"] == args.keyword), None)
        if ex is None:
            print(f"追加のワード {args.keyword!r} は動かさない設定", file=sys.stderr)
            return 1
        print(" ".join(extra_routes(cfg, ex)))
        return 0
    if args.list:
        print(" ".join(routes(cfg, args.list)))
        return 0
    ledger: dict = {}
    text = build(cfg, args.week, ledger_out=ledger)
    if args.out:
        lf = ROOT / LEDGER
        lf.parent.mkdir(parents=True, exist_ok=True)
        lf.write_text(json.dumps(ledger, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
