"""まだClaudeが読んでいないHTMLページ(C段)を数え、『行になりやすい順』に並べて上位N件を選ぶ(D-205)。

  python3 scripts/select_unread_pages.py --keyword grandgolf --top 500 --out selected.csv [--all-out all.csv]

『未読』= 保存したHTMLページの本文(`data/survey/<keyword>/*/_pagetext`、全route)のうち、
`data/extract_ai/<keyword>/*.json` の `documents[].pdf_url` に記録がないもの。
C段 = 題名・URLにワードが無く、本文にワードが1〜2回出るもの。
順位は題名・URL・ページの種類・本文の形だけで決める(読んだ結果は使わない)。重みは docs/reports/weekly-batch-plan.md に記載。
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

GG = re.compile(r"グラウ?ンド[・･\s]?ゴルフ")

# 題名・URLに出る語(行の種類ごと)。出る語があれば加点(種類ごとに最大1回)
FACILITY = ["公園", "運動場", "運動広場", "広場", "グラウンド", "グランド", "体育館", "体育施設", "スポーツセンター", "スポーツ広場", "スポーツ施設",
            "球場", "多目的", "コート", "競技場", "運動公園", "温水プール", "武道館", "屋内", "施設案内", "施設一覧", "施設の", "利用案内", "使用料", "利用料", "ゲートボール場"]
EVENT = ["大会", "教室", "体験", "交流会", "募集", "開催", "結果", "日程", "レクリエーション", "スポーツ祭", "スポーツフェスティバル", "フェスティバル",
         "ふれあい", "祭り", "まつり", "イベント", "講座", "親善", "球技", "年間予定", "行事予定", "スポーツ・レク", "ニュースポーツ", "健康づくり"]
ORG = ["協会", "クラブ", "連盟", "同好会", "愛好会", "団体", "総合型", "スポーツ少年団", "体育協会", "スポーツ協会", "サークル", "連合会", "レクリエーション協会", "老人クラブ", "シルバー"]
# 行になりにくい語(計画・会議・手続き・広報の記事など)
NEGATIVE = ["議事録", "会議", "審議会", "委員会", "計画", "条例", "規則", "要綱", "予算", "決算", "入札", "契約", "採用", "募集要項(職員)", "人事", "補助金", "交付金",
            "ごみ", "防災", "避難", "税", "国民健康保険", "介護", "年金", "パブリックコメント", "意見募集", "広報", "議会", "選挙", "個人情報", "プライバシー", "アクセス", "サイトマップ",
            "ホームページ", "お問い合わせ", "新着情報", "更新情報", "報道発表", "プレスリリース", "ニュース", "お知らせ一覧", "ふるさと納税", "給付", "助成", "認定", "指定管理"]
GOOD_KIND = {"facility", "event", "organization"}
GOOD_ROLE = {"facility", "event"}


def n(t: str) -> str:
    return unicodedata.normalize("NFKC", t or "")


def has_any(text: str, words: list[str]) -> bool:
    return any(w in text for w in words)


def gg_context(text: str) -> dict:
    """ワードの前後の形(短い項目・表の行・見出し)。項目や表の行にあるほど行になりやすい。"""
    lines = text.splitlines()
    hit_lines = [l for l in lines if GG.search(l)]
    short = any(len(l) <= 80 for l in hit_lines)
    table = any(" | " in l for l in hit_lines)
    return {"short_line": short, "table_line": table, "n_lines": len(hit_lines)}


def score(page: dict) -> tuple[float, dict]:
    title = n(page.get("title", ""))
    url = n(page.get("url", ""))
    tu = title + " " + url
    text = n(page.get("text", ""))
    f: dict = {}
    f["t_facility"] = has_any(title, FACILITY)
    f["t_event"] = has_any(title, EVENT)
    f["t_org"] = has_any(title, ORG)
    f["u_any"] = has_any(url, ["shisetsu", "sports", "sport", "event", "kouen", "park", "taiikukan", "gym", "club", "kyokai", "taikai"])
    f["negative"] = has_any(title, NEGATIVE)
    f["kind_ok"] = page.get("kind") in GOOD_KIND
    f["role_ok"] = page.get("role") in GOOD_ROLE
    f["external"] = page.get("role") == "external"
    ctx = gg_context(text)
    f.update(ctx)
    n_chars = len(text)
    f["len_ok"] = 300 <= n_chars <= 4000
    f["len_huge"] = n_chars > 12000
    s = 0.0
    s += 3 * f["t_facility"] + 3 * f["t_event"] + 3 * f["t_org"]
    s += 1 * f["u_any"] + 1 * f["kind_ok"] + 1 * f["role_ok"]
    s += 1 * f["short_line"] + 1 * f["table_line"]
    s += 1 * f["len_ok"]
    s -= 3 * f["negative"] + 2 * f["len_huge"] + 2 * f["external"]
    return s, f


def read_urls(extract_dir: Path) -> set[str]:
    urls: set[str] = set()
    for f in extract_dir.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        urls.update(x["pdf_url"] for x in d.get("documents", []))
    return urls


def stored_pages(survey_dir: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for f in sorted(survey_dir.glob("*/_pagetext/*/*.json")):
        r = json.loads(f.read_text(encoding="utf-8"))
        for p in r["pages"]:
            out.setdefault(p["url"], {"route": f.parts[-4], "code": r["municipality"]["code"], "name": r["municipality"]["name"], "prefecture": r["municipality"]["prefecture"], **p})
    return out


def stage(p: dict) -> str:
    c = len(GG.findall(p["text"]))
    if GG.search(p["title"] + p["url"]) or c >= 3:
        return "A"
    return "C" if c else "語なし"


def select(pages: dict[str, dict], read: set[str], top: int, per_municipality: int = 10) -> tuple[list[dict], list[dict]]:
    """未読のC段を点数順に並べ、同じ本文(sha256)は1件にし、1自治体 per_municipality 件までで上位 top 件を選ぶ。(選んだ分, C段の全件) を返す。"""
    rows = []
    seen_sha: set[str] = set()
    for u, p in sorted(pages.items()):
        if u in read or stage(p) != "C":
            continue
        s, f = score(p)
        rows.append({"municipality_code": p["code"], "municipality_name": p["name"], "prefecture": p["prefecture"], "url": u, "title": p["title"], "kind": p.get("kind", ""),
                     "role": p.get("role", ""), "text_len": p["text_len"], "gg_count": len(GG.findall(p["text"])), "score": s, "sha256": p.get("sha256", ""), "route": p["route"],
                     "features": ",".join(k for k, v in f.items() if v is True)})
    rows.sort(key=lambda r: (-r["score"], r["text_len"], r["url"]))
    chosen: list[dict] = []
    per: Counter = Counter()
    for r in rows:
        r["selected"] = ""
        if len(chosen) >= top:
            continue
        if r["sha256"] and r["sha256"] in seen_sha:
            r["selected"] = "dup"
            continue
        if per[r["municipality_code"]] >= per_municipality:
            r["selected"] = "cap"
            continue
        seen_sha.add(r["sha256"])
        per[r["municipality_code"]] += 1
        r["selected"] = "1"
        r["rank"] = len(chosen) + 1
        chosen.append(r)
    return chosen, rows


def write_csv(path: str, rows: list[dict]) -> None:
    cols = ["rank", "municipality_code", "municipality_name", "prefecture", "url", "title", "kind", "role", "text_len", "gg_count", "score", "features", "route", "selected"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keyword", default="grandgolf")
    ap.add_argument("--surveys", default="data/survey")
    ap.add_argument("--extract", default="data/extract_ai")
    ap.add_argument("--top", type=int, default=500)
    ap.add_argument("--per-municipality", type=int, default=10)
    ap.add_argument("--out")
    ap.add_argument("--all-out")
    a = ap.parse_args()
    read = read_urls(Path(a.extract) / a.keyword)
    pages = stored_pages(Path(a.surveys) / a.keyword)
    un = {u: p for u, p in pages.items() if u not in read}
    c = Counter(stage(p) for p in un.values())
    chosen, rows = select(pages, read, a.top, a.per_municipality)
    print(f"保存したHTMLページ {len(pages)}件 / 読み済み {len(pages) - len(un)}件 / 未読 {len(un)}件 {dict(c)}(C段 {len(rows)}件・{len({r['municipality_code'] for r in rows})}自治体)")
    print(f"選んだ {len(chosen)}件({len({r['municipality_code'] for r in chosen})}自治体)、点数 {chosen[-1]['score'] if chosen else '-'}以上")
    print("点数の分布(C段全体):", dict(sorted(Counter(r["score"] for r in rows).items(), reverse=True)))
    if a.out:
        write_csv(a.out, chosen)
    if a.all_out:
        write_csv(a.all_out, rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
