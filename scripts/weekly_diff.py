"""毎週の自動実行の、前週との差分(D-158)。前週のCSVと今週のCSVを比べて、新しく見つかったもの・無くなったものを出す。

  python3 scripts/weekly_diff.py --prev prev --new data/export/weekly --out data/export/weekly/diff --md data/summary/weekly/diff.md
  python3 scripts/weekly_diff.py --keyword ultimate --prev prev/ultimate --new data/export/weekly/ultimate --out data/export/weekly/ultimate/diff --md data/summary/weekly/diff_ultimate.md   # 追加のワード(D-189)
"""
import argparse
import csv
import datetime
import re
import sys
from pathlib import Path

# (ファイル, 表示名, 同じものとみなす列)
TARGETS = [
    ("grandgolf_places.csv", "ワードのあったページ(場所)", ("municipality_code", "page_url")),
    ("grandgolf_events.csv", "ワードのあったページ(イベント)", ("municipality_code", "page_url")),
    ("grandgolf_others.csv", "ワードのあったページ(団体・その他)", ("municipality_code", "page_url")),
    ("event_focus/grandgolf_places.csv", "イベント探索:ワードのあったページ(場所)", ("municipality_code", "page_url")),
    ("event_focus/grandgolf_events.csv", "イベント探索:ワードのあったページ(イベント)", ("municipality_code", "page_url")),
    ("event_focus/grandgolf_others.csv", "イベント探索:ワードのあったページ(団体・その他)", ("municipality_code", "page_url")),
    ("grandgolf_places_detail.csv", "施設の詳細", ("municipality_code", "facility_name", "page_url")),
    ("grandgolf_events_detail.csv", "イベントの詳細", ("municipality_code", "event_name", "date_start")),
    ("grandgolf_pdfs.csv", "ワードのあったPDF", ("municipality_code", "pdf_url")),
]


def survey_targets(keyword: str) -> list[tuple[str, str, tuple[str, ...]]]:
    """追加のワード(D-189)の比べる対象。ワード調査だけのワードは、詳細(施設・イベント)のCSVが無い。"""
    return [
        (f"{keyword}_places.csv", "ワードのあったページ(場所)", ("municipality_code", "page_url")),
        (f"{keyword}_events.csv", "ワードのあったページ(イベント)", ("municipality_code", "page_url")),
        (f"{keyword}_others.csv", "ワードのあったページ(団体・その他)", ("municipality_code", "page_url")),
        (f"{keyword}_pdfs.csv", "ワードのあったPDF", ("municipality_code", "pdf_url")),
    ]


# ページの年度の目安(D-180)。題名・URL・抜粋・開催日から読み取る。終わった年度のページが下げられて『無くなった』のか、今年度のページが消えたのかを区別するため
_WAREKI = re.compile(r"令和\s*(元|\d{1,2})\s*年度?|[RＲ]\s*(\d{1,2})\s*年度")
_SEIREKI = re.compile(r"(20[12]\d)\s*年度?")
HINT_KEYS = ("page_title", "title", "event_name", "page_url", "pdf_url", "matched_text", "date_text", "date_start", "evidence")


def year_hint(row: dict) -> int | None:
    """行から読み取れる年度(西暦の4桁)。書いてあるうち一番新しいもの。無ければ None。月が分かる開催日(YYYY-MM-DD)は年度に直す。"""
    cands: list[int] = []
    for k in HINT_KEYS:
        v = row.get(k, "") or ""
        m = re.fullmatch(r"(20[12]\d)-(\d\d)-\d\d", v)
        if m:
            cands.append(int(m.group(1)) if int(m.group(2)) >= 4 else int(m.group(1)) - 1)
            continue
        for g in _WAREKI.finditer(v):
            n = g.group(1) or g.group(2)
            cands.append(2018 + (1 if n == "元" else int(n)))
        cands += [int(g.group(1)) for g in _SEIREKI.finditer(v)]
    return max(cands) if cands else None


def current_fiscal_year(today: datetime.date | None = None) -> int:
    t = today or datetime.date.today()
    return t.year if t.month >= 4 else t.year - 1


def hint_counts(rows: list[dict], fy: int) -> tuple[int, int, int]:
    """(今年度以降, 前年度以前, 不明)の行数。"""
    now = old = unk = 0
    for r in rows:
        h = year_hint(r)
        if h is None:
            unk += 1
        elif h >= fy:
            now += 1
        else:
            old += 1
    return now, old, unk


def read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def diff(prev: list[dict], new: list[dict], key: tuple[str, ...]) -> tuple[list[dict], list[dict]]:
    k = lambda r: tuple(r.get(c, "") for c in key)
    pk, nk = {k(r) for r in prev}, {k(r) for r in new}
    seen: set = set()
    added = [r for r in new if k(r) not in pk and not (k(r) in seen or seen.add(k(r)))]
    seen = set()
    removed = [r for r in prev if k(r) not in nk and not (k(r) in seen or seen.add(k(r)))]
    return added, removed


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = list(rows[0].keys()) if rows else ["municipality_code"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


# まとめた1枚のCSV(consolidated)に出す列。ファイルごとの列の名前の違いを、共通の列にそろえる
NAME_KEYS = ("facility_name", "event_name", "page_title", "title")
URL_KEYS = ("page_url", "pdf_url")
NOTE_KEYS = ("matched_text", "date_text", "address", "evidence")


def consolidate(rows_by_target: list[tuple[str, str, list[dict], list[dict]]], out_dir: Path, keyword: str = "grandgolf", unreachable: set[str] | None = None) -> int:
    """前週との差分(新しい・無くなった)を、全部まとめた1枚のCSVにする。"""
    rows = []
    for _, label, added, removed in rows_by_target:
        for kind, rs in (("新しい", added), ("無くなった", removed)):
            for r in rs:
                if kind == "無くなった" and r.get("municipality_code") in (unreachable or ()):
                    kind_r = "届かず確認できない"  # 自治体のサイトに届かなかった週(D-212)。ページが消えたとは言えない
                else:
                    kind_r = kind
                first = lambda keys: next((r[k] for k in keys if r.get(k)), "")
                rows.append({"区分": kind_r, "項目": label, "都道府県": r.get("prefecture", ""), "自治体コード": r.get("municipality_code", ""), "自治体名": r.get("municipality_name", ""),
                             "名称": first(NAME_KEYS), "URL": first(URL_KEYS), "日付・住所": r.get("date_start", "") or r.get("address", ""), "根拠・抜粋": first(NOTE_KEYS)[:150], "年度の目安": year_hint(r) or ""})
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / f"{keyword}_diff_all.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["区分", "項目", "都道府県", "自治体コード", "自治体名", "名称", "URL", "日付・住所", "根拠・抜粋", "年度の目安"])
        w.writeheader()
        w.writerows(rows)
    return len(rows)


def load_unreachable(path: str) -> set[str]:
    """別扱いの台帳(data/summary/weekly/unreachable.json、D-212)から、今届かない自治体のコードを読む。無ければ空。"""
    if not path or not Path(path).exists():
        return set()
    import json
    return set(json.loads(Path(path).read_text(encoding="utf-8")).get("items", {}))


def build(prev_dir: Path, new_dir: Path, out_dir: Path, keyword: str = "grandgolf", unreachable: set[str] | None = None) -> str:
    """unreachable: 今週届かなかった自治体(D-212)。その行が『無くなった』のは、ページが消えたのではなく調べられなかったため。『無くなった』の数から分ける。"""
    unreachable = unreachable or set()
    targets = TARGETS if keyword == "grandgolf" else survey_targets(keyword)
    lines = ["## 前週との差分" + ("" if keyword == "grandgolf" else f"({keyword})"), ""]
    if not prev_dir.exists() or not any(prev_dir.glob("*.csv")):
        return "\n".join(lines + ["- 前週のCSVが無いため、差分なし(今週が最初)", ""])
    lines += ["| 項目 | 前週 | 今週 | 新しい | 無くなった |", "|---|---|---|---|---|"]
    towns_prev: set[str] = set()
    towns_new: set[str] = set()
    collected = []
    for fname, label, key in targets:
        prev, new = read(prev_dir / fname), read(new_dir / fname)
        added, removed = diff(prev, new, key)
        stem = fname.removesuffix(".csv").replace("/", "_")
        write_csv(out_dir / f"{stem}_new.csv", added)
        write_csv(out_dir / f"{stem}_removed.csv", removed)
        n_unreach = sum(1 for r in removed if r.get("municipality_code") in unreachable)
        lines.append(f"| {label} | {len(prev)} | {len(new)} | {len(added)} | {len(removed)}" + (f"(うち届かない自治体 {n_unreach})" if n_unreach else "") + " |")
        collected.append((fname, label, added, removed))
        if "_detail" not in fname and "pdfs" not in fname:
            towns_prev |= {r["municipality_code"] for r in prev}
            towns_new |= {r["municipality_code"] for r in new}
    gained, lost_all = sorted(towns_new - towns_prev), sorted(towns_prev - towns_new)
    lost = [c for c in lost_all if c not in unreachable]
    lost_unreach = [c for c in lost_all if c in unreachable]
    names = {r["municipality_code"]: f"{r['prefecture']}{r['municipality_name']}" for fname, _, _ in targets if "_detail" not in fname and "pdfs" not in fname for r in read(new_dir / fname) + read(prev_dir / fname)}
    n_all = consolidate(collected, out_dir, keyword, unreachable)
    names2 = dict(names)
    with open(out_dir / f"{keyword}_diff_municipalities.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["区分", "自治体コード", "自治体名"])
        w.writeheader()
        w.writerows([{"区分": "新しく見つかった", "自治体コード": c, "自治体名": names2.get(c, "")} for c in gained] + [{"区分": "無くなった", "自治体コード": c, "自治体名": names2.get(c, "")} for c in lost]
                    + [{"区分": "届かず確認できない(別扱い)", "自治体コード": c, "自治体名": names2.get(c, "")} for c in lost_unreach])
    lines += ["", f"- ワードのあった自治体: 前週 {len(towns_prev)} → 今週 {len(towns_new)}(新しく {len(gained)}、無くなった {len(lost)}" + (f"、届かず確認できない {len(lost_unreach)}" if lost_unreach else "") + ")"]
    if gained:
        lines.append("  - 新しく: " + "、".join(names.get(c, c) for c in gained[:30]) + (" ほか" if len(gained) > 30 else ""))
    if lost:
        lines.append("  - 無くなった: " + "、".join(names.get(c, c) for c in lost[:30]) + (" ほか" if len(lost) > 30 else ""))
    if lost_unreach:
        lines.append("  - 届かず確認できない(ページが消えたとは言えない。別扱い): " + "、".join(names.get(c, c) for c in lost_unreach))
    fy = current_fiscal_year()
    ev_added = [r for _, label, a, _ in collected if "イベント" in label for r in a]
    ev_removed = [r for _, label, _, rm in collected if "イベント" in label for r in rm if r.get("municipality_code") not in unreachable]
    na, oa, ua = hint_counts(ev_added, fy)
    nr, orr, ur = hint_counts(ev_removed, fy)
    lines += ["", f"- イベントのページ・詳細の年度の目安(今年度={fy}年度。題名・URL・抜粋・開催日から読み取り): 新しい {len(ev_added)}件(今年度以降 {na}・前年度以前 {oa}・不明 {ua})、無くなった {len(ev_removed)}件(今年度以降 {nr}・前年度以前 {orr}・不明 {ur})",
              "  - 『無くなった』が前年度以前に偏っていれば、終わった大会のページが下げられた季節的な変化。今年度以降が多ければ、サイト側の変化や取り損ないを疑う"]
    lines += ["", f"新しい行・無くなった行のCSVは `{out_dir}/` にある。", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prev", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--md", default="")
    ap.add_argument("--unreachable", default="", help="別扱いの台帳(data/summary/weekly/unreachable.json)。届かなかった自治体の行は『無くなった』から分ける(D-212)")
    ap.add_argument("--keyword", default="grandgolf", help="grandgolf 以外は、ワード調査だけの追加のワード(D-189)")
    a = ap.parse_args()
    text = build(Path(a.prev), Path(a.new), Path(a.out), a.keyword, load_unreachable(a.unreachable))
    if a.md:
        Path(a.md).parent.mkdir(parents=True, exist_ok=True)
        Path(a.md).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
