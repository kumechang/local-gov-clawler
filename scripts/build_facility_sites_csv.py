"""体育施設サイトの巡回(data/facility_sites/<route>/)で見つかった新しいページを、Claudeが読んで作った表(JSON)から、種類ごとのCSVを作る(D-196)。

  python3 scripts/build_facility_sites_csv.py --route national_trial \
      --existing /path/to/grandgolf_csv/A /path/to/grandgolf_csv/A_B /path/to/grandgolf_csv/new_A_B data/export/ai \
      --out data/export/ai_facility_sites

やること: (1) 根拠(evidence)が保存した本文にそのままあるかを D-165 の検査(scripts/validate_ai_extract.py)で確かめる
(本文が無くなっていれば、根拠の周辺のスナップショット data/extract_ai/grandgolf_facility_sites_evidence/ で確かめる)
(2) 既存のCSV(--existing)と同じ施設・イベント・団体は除く(除いた行は dedupe_log.csv に残す)
(3) 確信度が中・低の行は備考の先頭に【人の確認待ち】をつける。『今の週次で未発見の自治体』(--new-municipalities)の行には【新規の自治体】をつける。
"""
from __future__ import annotations

import argparse
import csv
import difflib
import importlib.util
import json
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

COLUMNS = {
    "facilities": ["facility_name", "address", "phone", "inquiry_dept", "inquiry_phone", "usage_note", "gg_evidence", "pdf_url", "confidence", "note"],
    "events": ["event_name", "event_kind", "date_text", "date_start", "date_end", "fiscal_year", "period", "venue", "organizer", "target", "fee", "entry", "deadline", "contact_dept", "contact_phone", "evidence", "pdf_url", "confidence", "note"],
    "organizations": ["org_name", "org_kind", "activity_place", "activity_schedule", "contact_dept", "contact_phone", "evidence", "pdf_url", "confidence", "note"],
}
NAME_FIELD = {"facilities": "facility_name", "events": "event_name", "organizations": "org_name"}
REVIEW = "【人の確認待ち】"
NEW_MUNI = "【新規の自治体】"


def _validator():
    spec = importlib.util.spec_from_file_location("validate_ai_extract", ROOT / "scripts" / "validate_ai_extract.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_texts(pagetext_dir: Path) -> dict[str, list[str]]:
    """URL → 本文(元のまま)。巡回で保存したHTMLページ(`_pagetext/<ホスト>.json`)。"""
    out: dict[str, list[str]] = defaultdict(list)
    for f in sorted(pagetext_dir.glob("*.json")):
        for p in json.loads(f.read_text(encoding="utf-8")).get("pages", []):
            for key in {p.get("url", ""), p.get("final_url", "")}:
                if key:
                    out[key].append(p["text"])
    return out


def nz(s: str) -> str:
    return re.sub(r"[\s・･\-ー‐−~〜、,.。()「」『』【】\[\]]", "", unicodedata.normalize("NFKC", s or ""))


def base_name(name: str, muni: str) -> str:
    """自治体名・かっこの中を除いた名前(同じ施設・団体かを比べる)。"""
    n = re.sub(r"\([^)]*\)", "", unicodedata.normalize("NFKC", name or ""))
    n = n.replace(muni, "").replace(muni.rstrip("市町村区"), "")
    return nz(n)


def find_duplicate(kind: str, code: str, muni: str, row: dict, existing: dict[str, dict[str, list[dict]]]):
    """既存のCSVにある同じ行(同じ自治体の同名・名前が包含・同じ日付で似た名前)を返す。無ければ None。"""
    for e in existing[kind].get(code, []):
        if kind == "events":
            b, eb = nz(row["event_name"]), nz(e["event_name"])
            if row.get("date_start") and e.get("date_start") == row["date_start"] and (difflib.SequenceMatcher(None, b, eb).ratio() >= 0.5 or b in eb or eb in b):
                return "同じ日付・似た名前", e
            if b == eb and (not row.get("date_start") or not e.get("date_start") or e["date_start"] == row["date_start"]):
                return "同名", e
            continue
        b, eb = base_name(row[NAME_FIELD[kind]], muni), base_name(e[NAME_FIELD[kind]], e["municipality_name"])
        if b == eb:
            return "同名", e
        if kind == "facilities" and len(b) >= 4 and len(eb) >= 4 and (b in eb or eb in b):
            return "名前が包含", e
        if kind == "organizations" and len(b) >= 6 and len(eb) >= 6 and (b in eb or eb in b):
            return "名前が包含", e
    return None


def load_existing(dirs: list[Path]) -> dict[str, dict[str, list[dict]]]:
    out: dict[str, dict[str, list[dict]]] = {k: defaultdict(list) for k in COLUMNS}
    for d in dirs:
        for kind in COLUMNS:
            f = d / f"grandgolf_ai_{kind}.csv"
            if not f.exists():
                continue
            with open(f, encoding="utf-8-sig", newline="") as fh:
                for r in csv.DictReader(fh):
                    r["_src"] = d.name
                    out[kind][r["municipality_code"]].append(r)
    return out


def tag_note(row: dict, new_munis: set[str], muni: str) -> str:
    parts = []
    if row.get("confidence") in ("medium", "low"):
        parts.append(REVIEW)
    if muni in new_munis:
        parts.append(NEW_MUNI)
    return "".join(parts) + (row.get("note") or "")


def build(extract_dir: Path, pagetext_dir: Path, snapshot_dir: Path, existing_dirs: list[Path], out: Path, new_munis: set[str]) -> dict:
    V = _validator()
    from snapshot_ai_evidence import snapshot_one
    docs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(extract_dir.glob("*.json"))]
    raw = load_texts(pagetext_dir)
    texts = {u: V.norm(" ".join(ts)) for u, ts in raw.items()}
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    for d in docs:
        code = d["municipality_code"]
        snap = V.load_snapshot(snapshot_dir, code)
        t = dict(texts)
        for u, s in snap.items():
            t[u] = (t.get(u, "") + " " + s) if u in t else s
        problems += [f"{code} {d['municipality_name']}: {p}" for p in V.validate(d, t)]
        prev = json.loads((snapshot_dir / f"{code}.json").read_text(encoding="utf-8")) if (snapshot_dir / f"{code}.json").exists() else None
        s = snapshot_one(d, {u: ts for u, ts in raw.items()}, prev, "2026-12-16")
        (snapshot_dir / f"{code}.json").write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding="utf-8")
    existing = load_existing(existing_dirs)
    out.mkdir(parents=True, exist_ok=True)
    kept = {k: [] for k in COLUMNS}
    log = []
    for d in docs:
        for kind in COLUMNS:
            for row in d.get(kind, []):
                dup = find_duplicate(kind, d["municipality_code"], d["municipality_name"], row, existing) if existing_dirs else None
                if dup:
                    e = dup[1]
                    log.append({"種類": kind, "自治体コード": d["municipality_code"], "自治体名": d["municipality_name"], "名称": row[NAME_FIELD[kind]], "除いた理由": dup[0], "既存の名称": e[NAME_FIELD[kind]], "既存のCSV": e["_src"]})
                else:
                    kept[kind].append((d, row))
    for kind, cols in COLUMNS.items():
        with open(out / f"grandgolf_ai_{kind}.csv", "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["municipality_code", "municipality_name"] + cols)
            w.writeheader()
            for d, row in sorted(kept[kind], key=lambda x: x[0]["municipality_code"]):
                w.writerow({"municipality_code": d["municipality_code"], "municipality_name": d["municipality_name"], **{c: row.get(c, "") for c in cols}, "note": tag_note(row, new_munis, d["municipality_name"])})
    uns = [{"municipality_code": d["municipality_code"], "municipality_name": d["municipality_name"], "pdf_url": u.get("pdf_url", ""), "note": REVIEW + u.get("note", "")} for d in docs for u in d.get("unsure", [])]
    with open(out / "grandgolf_ai_unsure.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["municipality_code", "municipality_name", "pdf_url", "note"])
        w.writeheader()
        w.writerows(uns)
    allrows = []
    for d, row in sorted([(d, r) for d, r in kept["facilities"]], key=lambda x: x[0]["municipality_code"]):
        allrows.append({"種類": "施設", "自治体コード": d["municipality_code"], "自治体名": d["municipality_name"], "名称": row["facility_name"], "場所": row.get("address", ""), "日付": "", "期間": "", "内容": row.get("usage_note", ""),
                        "連絡先": " ".join(x for x in (row.get("inquiry_dept", ""), row.get("inquiry_phone", "") or row.get("phone", "")) if x), "根拠": row["gg_evidence"], "資料のURL(PDFまたはHTMLページ)": row["pdf_url"], "信頼度": row["confidence"], "備考": tag_note(row, new_munis, d["municipality_name"])})
    for d, row in sorted(kept["events"], key=lambda x: x[0]["municipality_code"]):
        allrows.append({"種類": "イベント", "自治体コード": d["municipality_code"], "自治体名": d["municipality_name"], "名称": row["event_name"], "場所": row.get("venue", ""), "日付": row.get("date_text", "") or row.get("date_start", ""), "期間": row.get("period", ""),
                        "内容": " / ".join(x for x in (row.get("event_kind", ""), ("主催: " + row["organizer"]) if row.get("organizer") else "", ("対象: " + row["target"]) if row.get("target") else "", ("参加費: " + row["fee"]) if row.get("fee") else "") if x),
                        "連絡先": " ".join(x for x in (row.get("contact_dept", ""), row.get("contact_phone", "")) if x), "根拠": row["evidence"], "資料のURL(PDFまたはHTMLページ)": row["pdf_url"], "信頼度": row["confidence"], "備考": tag_note(row, new_munis, d["municipality_name"])})
    for d, row in sorted(kept["organizations"], key=lambda x: x[0]["municipality_code"]):
        allrows.append({"種類": "団体", "自治体コード": d["municipality_code"], "自治体名": d["municipality_name"], "名称": row["org_name"], "場所": row.get("activity_place", ""), "日付": "", "期間": "", "内容": " / ".join(x for x in (row.get("org_kind", ""), row.get("activity_schedule", "")) if x),
                        "連絡先": " ".join(x for x in (row.get("contact_dept", ""), row.get("contact_phone", "")) if x), "根拠": row["evidence"], "資料のURL(PDFまたはHTMLページ)": row["pdf_url"], "信頼度": row["confidence"], "備考": tag_note(row, new_munis, d["municipality_name"])})
    cols_all = ["種類", "自治体コード", "自治体名", "名称", "場所", "日付", "期間", "内容", "連絡先", "根拠", "資料のURL(PDFまたはHTMLページ)", "信頼度", "備考"]
    with open(out / "grandgolf_ai_all.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols_all)
        w.writeheader()
        w.writerows(allrows)
    docrows = [{"自治体コード": d["municipality_code"], "自治体名": d["municipality_name"], "資料のURL(PDFまたはHTMLページ)": x.get("pdf_url", ""), "題名": x.get("title", ""), "資料の種類": x.get("doc_kind", ""), "関係あり": "○" if x.get("relevant") else "×", "スキップの理由": x.get("skip_reason", "")} for d in docs for x in d.get("documents", [])]
    with open(out / "grandgolf_ai_documents.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["自治体コード", "自治体名", "資料のURL(PDFまたはHTMLページ)", "題名", "資料の種類", "関係あり", "スキップの理由"])
        w.writeheader()
        w.writerows(docrows)
    with open(out / "dedupe_log.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["種類", "自治体コード", "自治体名", "名称", "除いた理由", "既存の名称", "既存のCSV"])
        w.writeheader()
        w.writerows(log)
    return {"municipalities": len(docs), "problems": problems, "kept": {k: len(v) for k, v in kept.items()}, "unsure": len(uns), "all": len(allrows), "documents": len(docrows), "deduped": len(log)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--route", default="national_trial")
    ap.add_argument("--extract-dir", default=str(ROOT / "data/extract_ai/grandgolf_facility_sites"))
    ap.add_argument("--snapshot-dir", default=str(ROOT / "data/extract_ai/grandgolf_facility_sites_evidence"))
    ap.add_argument("--existing", nargs="*", default=[], help="同じ列の既存CSVのあるフォルダ(grandgolf_ai_*.csv)。ここにある行は除く")
    ap.add_argument("--new-municipalities", nargs="*", default=[], help="今の週次で未発見の自治体名(行に【新規の自治体】をつける)")
    ap.add_argument("--out", default=str(ROOT / "data/export/ai_facility_sites"))
    a = ap.parse_args()
    c = build(Path(a.extract_dir), ROOT / "data/facility_sites" / a.route / "_pagetext", Path(a.snapshot_dir), [Path(p) for p in a.existing], Path(a.out), set(a.new_municipalities))
    print(f"自治体 {c['municipalities']} / 施設 {c['kept']['facilities']}・イベント {c['kept']['events']}・団体 {c['kept']['organizations']}・要確認 {c['unsure']} / 既存と重複で除いた {c['deduped']} / 検査の問題 {len(c['problems'])}件")
    for p in c["problems"]:
        print("-", p)
    return 1 if c["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
