"""毎週の自動実行(weekly-batch)の結果を集計して、Markdownのレポートにする(D-154)。

  python3 scripts/weekly_report.py --week 2026-11-07 --out data/summary/weekly/latest.md
  python3 scripts/weekly_report.py --list detail     # 施設・イベントの詳細のroute名を空白区切りで出す
"""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))


def routes(cfg: dict, kind: str) -> list[str]:
    prefix = {"facility": cfg["facility_route_prefix"], "event": cfg["event_route_prefix"], "detail": cfg["detail_route_prefix"]}[kind]
    return [prefix + p["slug"] for p in cfg["prefectures"]]


def survey_section(title: str, surveys: list[dict], keyword: str, n_target: int) -> list[str]:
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
    lines = [f"### {title}", "", f"- 結果がある自治体: {len(rows)} / 対象 {n_target}", f"- 調査できた: {len(surveyed)} ({(len(surveyed) / n_target if n_target else 0):.1%})",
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


def build(cfg: dict, week: str, root: Path = ROOT) -> str:
    from localgov_crawler import events as evm
    from localgov_crawler import extract as ex
    from localgov_crawler import municipalities as mun
    from localgov_crawler import survey as sv
    keyword = cfg["keyword"]
    items = mun.select(mun.load(mun.DEFAULT_MASTER), None, None, None, "municipality")
    n_target = len(items)
    fac = [s for r in routes(cfg, "facility") for s in sv.load_surveys(root / "data/survey", keyword, r)]
    evs = [s for r in routes(cfg, "event") for s in sv.load_surveys(root / "data/survey", keyword, r)]
    lines = [f"# 毎週の自動実行のレポート (keyword: {keyword}, 実行: {week})", "", "## ワード調査", ""]
    lines += survey_section("PDF+OCRつき(施設・PDF)", fac, keyword, n_target)
    lines += survey_section("イベント専用の探索", evs, keyword, n_target)
    both = {s["municipality"]["code"] for s in fac + evs if s["found"]}
    ext_only = {s_["municipality"]["code"] for s_ in fac if s_.get("external_found")} - both
    pdf_hit = {s_["municipality"]["code"] for s_ in fac if any(p.get("role") == "pdf" and p.get("hit") for p in s_["pages"])}
    non_pdf = {s_["municipality"]["code"] for s_ in fac + evs if s_.get("nav_hits") or any(p.get("hit") and p.get("role") != "pdf" for p in s_["pages"])}
    lines += [f"- どちらかでワードがあった自治体(重複なし): {len(both)}", f"- 外部サイトだけで見つかった自治体(上の数に含まない): {len(ext_only)}", f"- PDFだけで見つかった自治体(上の数に含む): {len(pdf_hit - non_pdf)}", ""]
    lines += compliance_section(*load_compliance(root, keyword, routes(cfg, "facility") + routes(cfg, "event"), fac + evs))
    drows = [row for r in routes(cfg, "detail") for rec in ex.load_extracts(root / "data/extract", keyword, r) for row in ex.detail_rows(rec)]
    erows = [row for r in routes(cfg, "detail") for rec in evm.load_events(root / "data/events", keyword, r) for row in evm.event_rows(rec)]
    lines += ["## 施設の詳細", "", f"- 行数: {len(drows)}({len({r['municipality_code'] for r in drows})}自治体)", f"- 住所あり: {sum(1 for r in drows if r['address'])}、電話あり: {sum(1 for r in drows if r['phone'])}", "",
              "## イベントの詳細", "", f"- 行数: {len(erows)}({len({r['municipality_code'] for r in erows})}自治体)", f"- 開催日あり: {sum(1 for r in erows if r['date_start'])}、会場あり: {sum(1 for r in erows if r['venue'])}、期間内(令和7年度〜): {sum(1 for r in erows if r['period'] == '期間内')}", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config/weekly_batch.json"))
    ap.add_argument("--week", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--list", choices=["facility", "event", "detail"])
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if args.list:
        print(" ".join(routes(cfg, args.list)))
        return 0
    text = build(cfg, args.week)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
