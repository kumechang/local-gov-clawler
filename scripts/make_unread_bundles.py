"""選んだ未読HTMLページ(select_unread_pages.py の出力CSV)を、サブエージェントに読ませる入力の束にする(D-207)。

  python3 scripts/make_unread_bundles.py --selected sel.csv --out-dir /tmp/work/in3 [--per-bundle 25]

自治体ごとにページを並べ(順位順)、自治体を分けずに約25ページずつの束(bundle_NN.txt)にする。
各ページは `===== 都道府県 自治体名 (コード) [種類] 題名` の見出し、次の行がURL、その次から本文。
本文が2,500文字を超えるときは、ワードの前後約600文字の抜粋(`…`でつなぐ)にする。
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from select_unread_pages import GG, stored_pages  # noqa: E402

LIMIT = 2500
WINDOW = 600


def excerpt(text: str) -> str:
    if len(text) <= LIMIT:
        return text
    spans: list[list[int]] = []
    for m in GG.finditer(text):
        a, b = max(0, m.start() - WINDOW), min(len(text), m.end() + WINDOW)
        if spans and a <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], b)
        else:
            spans.append([a, b])
    if not spans:
        return text[:LIMIT]
    return "\n…\n".join(text[a:b] for a, b in spans)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selected", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--per-bundle", type=int, default=25)
    ap.add_argument("--surveys", default="data/survey/grandgolf")
    a = ap.parse_args()
    pages = stored_pages(Path(a.surveys))
    sel = list(csv.DictReader(open(a.selected, encoding="utf-8-sig")))
    by: dict[str, list[dict]] = defaultdict(list)
    for r in sel:
        by[r["municipality_code"]].append(r)
    munis = sorted(by.values(), key=lambda rs: min(int(r["rank"]) for r in rs))
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    bundles: list[list[list[dict]]] = [[]]
    n = 0
    for rs in munis:
        if n and n + len(rs) > a.per_bundle * 1.3:
            bundles.append([])
            n = 0
        bundles[-1].append(rs)
        n += len(rs)
        if n >= a.per_bundle:
            bundles.append([])
            n = 0
    bundles = [b for b in bundles if b]
    for i, b in enumerate(bundles, 1):
        parts = []
        for rs in b:
            for r in sorted(rs, key=lambda r: int(r["rank"])):
                p = pages[r["url"]]
                t = p["text"]
                parts.append(f"===== {r['prefecture']} {r['municipality_name']} ({r['municipality_code']}) [{r['kind']}] {r['title']}\n{r['url']}  文字数={len(t)}\n{excerpt(t)}\n")
        (out / f"bundle_{i:02d}.txt").write_text("\n".join(parts), encoding="utf-8")
    print(f"{len(sel)}ページ・{len(by)}自治体 → {len(bundles)}束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
