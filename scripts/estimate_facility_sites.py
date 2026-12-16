"""保存済みの週次調査(外部サイトにたどったページ)から、体育施設らしい外部サイトの数を見積もる(D-186)。

追加のアクセスは無い。`data/survey/<keyword>/weekly_pdf_*/<県>/<自治体>.json` の role=external のページだけを読む。
出力: ホストごとのCSV(`--out`)と、標準出力の要約。分類は題名・ホスト名の正規表現による目安(精度は人が確認していない)。
使い方: python3 scripts/estimate_facility_sites.py [--keyword grandgolf] [--out data/summary/facility_sites/external_hosts.csv]
"""
from __future__ import annotations

import argparse
import collections
import csv
import glob
import json
import re

FACILITY_TITLE = re.compile(r"体育館|スポーツセンター|アリーナ|運動公園|体育施設|スポーツ施設|プール|総合運動|武道館|陸上競技場|球場|スポーツ公園|スポーツ広場|テニスコート|グラウンド|グランド|スポーツ会館|総合体育|スポーツプラザ|スポーツホール|トレーニング")
# 全国組織・保険・電子申請・例規集など、体育施設のサイトではないことが保存データで分かったホスト
NATIONAL_HOST = re.compile(r"toto|jspo|japan-sports|sportsanzen|zentaishi|kokuhoren|kyoukaikenpo|jfa\.jp|bgf\.or|health-net|lsf\.or|jpfa|jcqhc|qqzaidan|molkky|parkgolf|logoform|e-tumo|g-reiki|wagmap|wmg2027|gkren|sjc\.ne|d1-law|tenki\.jp")


def collect(keyword: str) -> tuple[dict, dict]:
    hosts: dict[str, dict] = {}
    per_muni: dict[str, dict] = {}
    for f in sorted(glob.glob(f"data/survey/{keyword}/weekly_pdf_*/*/*.json")):
        d = json.load(open(f, encoding="utf-8"))
        m = d["municipality"]
        ext = [p for p in d.get("pages", []) if p.get("role") == "external"]
        if not ext:
            continue
        per_muni[m["code"]] = {"hosts": len({p["external_host"] for p in ext}), "pages": sum(1 for p in ext if p.get("status") == 200)}
        for p in ext:
            h = hosts.setdefault(p["external_host"], {"munis": {}, "pages": 0, "facility_pages": 0, "titles": collections.Counter(), "link_texts": collections.Counter()})
            h["munis"][m["code"]] = m["name"]
            h["pages"] += 1
            h["facility_pages"] += bool(FACILITY_TITLE.search(p.get("title", "")))
            h["titles"][p.get("title", "")[:60]] += 1
            if p.get("depth") == 0:
                h["link_texts"][p.get("link_text", "")[:40]] += 1
    return hosts, per_muni


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keyword", default="grandgolf")
    ap.add_argument("--out", default="data/summary/facility_sites/external_hosts.csv")
    a = ap.parse_args()
    hosts, per_muni = collect(a.keyword)
    rows = []
    for host, h in sorted(hosts.items(), key=lambda kv: (-len(kv[1]["munis"]), kv[0])):
        national = bool(NATIONAL_HOST.search(host))
        rows.append({"host": host, "municipalities": len(h["munis"]), "pages": h["pages"], "facility_title_pages": h["facility_pages"],
                     "class": "national_or_other" if national else ("facility_like" if h["facility_pages"] >= 1 else "other"),
                     "link_text_example": (h["link_texts"].most_common(1) or [("", 0)])[0][0],
                     "title_example": (h["titles"].most_common(1) or [("", 0)])[0][0],
                     "municipality_examples": " / ".join(f"{c}:{n}" for c, n in list(h["munis"].items())[:3])})
    with open(a.out, "w", encoding="utf-8", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    fac = [r for r in rows if r["class"] == "facility_like"]
    fac_codes = {c for host, h in hosts.items() if any(r["host"] == host for r in fac) for c in h["munis"]}
    print(f"外部ページのある自治体 {len(per_muni)}、外部ホスト {len(rows)}、外部ページ {sum(r['pages'] for r in rows)}")
    print(f"体育施設らしいホスト(題名に施設語が1ページ以上・全国組織を除く) {len(fac)}、その自治体 {len(fac_codes)}。2ページ以上: {sum(1 for r in fac if r['facility_title_pages'] >= 2)}")
    print(f"全国組織・保険・申請系: ホスト {sum(1 for r in rows if r['class']=='national_or_other')}、ページ {sum(r['pages'] for r in rows if r['class']=='national_or_other')}")
    print(f"ホスト4件の上限に達した自治体 {sum(1 for v in per_muni.values() if v['hosts']>=4)}、ページ12件の上限に達した自治体 {sum(1 for v in per_muni.values() if v['pages']>=12)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
