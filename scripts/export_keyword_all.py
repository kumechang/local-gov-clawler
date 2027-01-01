"""ワード調査の結果を、区分つきの1枚のCSV(ページ・PDF単位)と、自治体ごとの要約のCSVに書き出す(D-199)。

  python3 scripts/export_keyword_all.py --keyword ultimate --routes manual_ult_nat1 --out data/export/manual/ultimate_nat1
  → <keyword>_all.csv(ワードがあったページ・PDF 1件が1行)、<keyword>_municipalities.csv(自治体ごと)

区分は、保存した本文(`_pagetext`・`_pdftext`)があれば本文全体に、無ければ抜粋に、今のワード設定(config/keywords/<keyword>.json)を当てて付ける。
調査のときの設定と今の設定が違っても、今の設定の区分で出せる(ただし調査で拾っていない語のページは出ない)。ネットワークには接続しない。
"""
import argparse
import csv
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))

from localgov_crawler import survey as sv  # noqa: E402

ALL_COLUMNS = ["category", "category_label", "prefecture", "municipality_code", "municipality_name", "page_kind", "found_via", "page_title", "page_url", "matched_text", "match_count", "text_file", "survey_route", "surveyed_at"]
MUNI_COLUMNS = ["prefecture", "municipality_code", "municipality_name", "categories", "ultimate_pages", "other_disc_pages", "pages", "page_kinds", "first_url"]


def saved_texts(root: Path, keyword: str, route: str) -> dict[tuple[str, str], tuple[str, str]]:
    """(自治体コード, URL) → (本文, 本文のファイル)。"""
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for rec in sv.load_page_texts(root, keyword, route):
        for p in rec["pages"]:
            out[(rec["municipality"]["code"], p["url"])] = (p["text"], f"data/survey/{keyword}/{route}/{sv.PAGE_TEXT_DIR}/{rec['municipality']['code'][:2]}/{rec['municipality']['code']}.json")
    for rec in sv.load_pdf_texts(root, keyword, route):
        for p in rec["pdfs"]:
            out[(rec["municipality"]["code"], p["url"])] = (p["text"], f"data/survey/{keyword}/{route}/{sv.PDF_TEXT_DIR}/{rec['municipality']['code'][:2]}/{rec['municipality']['code']}.json")
    return out


def build_rows(spec: "sv.KeywordSpec", surveys: list[dict], texts: dict) -> list[dict]:
    labels = {n: l for n, l, _ in spec.categories}
    rows = []
    for s in surveys:
        for r in sv.export_rows(s):
            text, tfile = texts.get((r["municipality_code"], r["page_url"]), ("", ""))
            ms = spec.find(text) if text else []
            if not ms:  # 本文が無い、または本文には無い(リンクの文言だけで当たったページ)ときは、抜粋と題名から
                ms = spec.find(r["matched_text"].replace(" / ", "\n") + "\n" + r["page_title"])
            cats = spec.categories_in(ms) or ([c for c in (r.get("category") or "").split("|") if c])
            rows.append({**{k: r[k] for k in ("prefecture", "municipality_code", "municipality_name", "page_kind", "found_via", "page_title", "page_url", "matched_text", "match_count", "survey_route", "surveyed_at")},
                         "category": "|".join(cats), "category_label": "|".join(labels.get(c, c) for c in cats), "text_file": tfile})
    return sorted(rows, key=lambda r: (r["municipality_code"], r["category"], r["page_url"]))


def municipality_rows(rows: list[dict]) -> list[dict]:
    by: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by[r["municipality_code"]].append(r)
    out = []
    for code, rs in sorted(by.items()):
        cats = sorted({c for r in rs for c in r["category"].split("|") if c}, key=lambda c: (c != "ultimate", c))
        out.append({"prefecture": rs[0]["prefecture"], "municipality_code": code, "municipality_name": rs[0]["municipality_name"], "categories": "|".join(cats),
                    "ultimate_pages": sum(1 for r in rs if "ultimate" in r["category"].split("|")), "other_disc_pages": sum(1 for r in rs if "other_disc" in r["category"].split("|")),
                    "pages": len(rs), "page_kinds": "|".join(sorted({r["page_kind"] for r in rs})), "first_url": rs[0]["page_url"]})
    return out


def write(path: Path, cols: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keyword", required=True)
    ap.add_argument("--routes", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--surveys", default=str(ROOT / "data/survey"))
    a = ap.parse_args()
    spec = sv.KeywordSpec.load(ROOT / "config/keywords" / f"{a.keyword}.json")
    surveys, texts = [], {}
    for r in a.routes:
        surveys += sv.load_surveys(Path(a.surveys), a.keyword, r)
        texts.update(saved_texts(Path(a.surveys), a.keyword, r))
    rows = build_rows(spec, surveys, texts)
    muni = municipality_rows(rows)
    out = Path(a.out)
    write(out / f"{a.keyword}_all.csv", ALL_COLUMNS, rows)
    write(out / f"{a.keyword}_municipalities.csv", MUNI_COLUMNS, muni)
    print(f"{a.keyword}_all.csv: {len(rows)}行({len(muni)}自治体)  区分なし {sum(1 for r in rows if not r['category'])}")
    for n, l, _ in spec.categories:
        print(f"  {l}: {sum(1 for m in muni if n in m['categories'].split('|'))}自治体・{sum(1 for r in rows if n in r['category'].split('|'))}行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
