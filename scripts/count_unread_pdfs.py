"""まだClaudeが読んでいないPDF(保存した本文にあって、data/extract_ai/<keyword>/*.json の documents に無いもの)を数える(D-204)。

  python3 scripts/count_unread_pdfs.py --keyword grandgolf [--out unread.csv]

保存した本文は全routeから集める(同じURLは1件)。HTMLページは対象外。
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter
from pathlib import Path

GG = re.compile(r"グラウ?ンド[・･\s]?ゴルフ")


def read_urls(extract_dir: Path) -> set[str]:
    urls: set[str] = set()
    for f in extract_dir.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        urls.update(x["pdf_url"] for x in d.get("documents", []))
    return urls


def stored_pdfs(survey_dir: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for f in sorted(survey_dir.glob("*/_pdftext/*/*.json")):
        r = json.loads(f.read_text(encoding="utf-8"))
        for p in r["pdfs"]:
            out.setdefault(p["url"], {"route": f.parts[-4], "code": r["municipality"]["code"], "name": r["municipality"]["name"], "prefecture": r["municipality"]["prefecture"], **p})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keyword", default="grandgolf")
    ap.add_argument("--surveys", default="data/survey")
    ap.add_argument("--extract", default="data/extract_ai")
    ap.add_argument("--out")
    a = ap.parse_args()
    read = read_urls(Path(a.extract) / a.keyword)
    pdfs = stored_pdfs(Path(a.surveys) / a.keyword)
    rows = []
    for u, p in pdfs.items():
        if u in read:
            continue
        n = len(GG.findall(p["text"]))
        rows.append({"municipality_code": p["code"], "municipality_name": p["name"], "pdf_url": u, "title": p["title"], "gg_count": n, "title_has_gg": "1" if GG.search(p["title"] + u) else "", "text_len": p["text_len"], "route": p["route"]})
    rows.sort(key=lambda r: (r["municipality_code"], r["pdf_url"]))
    c = Counter("A(題名に語/本文3回以上)" if r["title_has_gg"] or r["gg_count"] >= 3 else "B(1〜2回)" if r["gg_count"] else "語なし" for r in rows)
    print(f"保存したPDF {len(pdfs)}件 / 読み済み(記録あり) {len(read)}件 / 未読 {len(rows)}件({len({r['municipality_code'] for r in rows})}自治体) {dict(c)}")
    if a.out:
        with open(a.out, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["municipality_code"])
            w.writeheader()
            w.writerows(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
