"""AI抽出の表(data/extract_ai/<keyword>/*.json)の根拠の周辺の本文を、スナップショットとして残す(D-178)。

保存した本文(`_pdftext`・`_pagetext`)は週次の実行で上書きされ、ワードが無くなった自治体の本文は消える。
そうなると、表の根拠(evidence)が本文にあるかを後から検査できなくなる。そこで、行が使った資料ごとに
**根拠の前後だけ**(既定は前後300文字。原本・全文は残さない。D-005)を `data/extract_ai/<keyword>_evidence/<自治体コード>.json` に残す。
既にあるスナップショットは消さず、本文が今は無い資料は前回の分をそのまま残す。

  python3 scripts/snapshot_ai_evidence.py --keyword grandgolf
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

EVIDENCE_FIELDS = {"facilities": "gg_evidence", "events": "evidence", "organizations": "evidence"}
WINDOW = 300


def norm_with_map(text: str) -> tuple[str, list[int]]:
    """空白を除いてNFKCにしたもの(検査と同じ正規化)と、各文字が元の本文の何文字目かの対応。"""
    chars: list[str] = []
    idx: list[int] = []
    for i, ch in enumerate(text):
        for c in unicodedata.normalize("NFKC", ch):
            if not c.isspace():
                chars.append(c)
                idx.append(i)
    return "".join(chars), idx


def excerpt(text: str, evidence: str, window: int = WINDOW) -> str | None:
    """本文のうち、根拠の前後 window 文字を返す(根拠が本文に無ければ None)。"""
    ntext, idx = norm_with_map(text)
    nev, _ = norm_with_map(evidence)
    if not nev:
        return None
    pos = ntext.find(nev)
    if pos < 0:
        return None
    start = idx[pos]
    end = idx[pos + len(nev) - 1] + 1
    return text[max(0, start - window): min(len(text), end + window)]


def merge_excerpts(old: list[str], new: str) -> list[str]:
    """同じ範囲を含む抜粋は重ねて持たない(新しい抜粋が古い抜粋を含めば置き換える)。"""
    out = [x for x in old if x not in new]
    if not any(new in x for x in out):
        out.append(new)
    return out


def snapshot_one(doc: dict, texts: dict[str, list[str]], prev: dict | None, today: str, window: int = WINDOW) -> dict:
    docs: dict[str, dict] = dict((prev or {}).get("documents", {}))
    titles = {d["pdf_url"]: d.get("title", "") for d in doc.get("documents", []) if d.get("pdf_url")}
    for kind, field in EVIDENCE_FIELDS.items():
        for row in doc.get(kind, []):
            url, ev = row.get("pdf_url", ""), row.get(field, "")
            if not url or not ev:
                continue
            # 新しい本文から順に探す(週次で上書きされる前の本文は、過去のコミットから取り出して渡す)
            ex = next((e for e in (excerpt(t, ev, window) for t in texts.get(url, [])) if e is not None), None)
            if ex is None:
                continue
            ent = docs.setdefault(url, {"title": titles.get(url, ""), "captured_at": today, "excerpts": []})
            ent["excerpts"] = merge_excerpts(ent["excerpts"], ex)
    return {"municipality_code": doc.get("municipality_code", ""), "municipality_name": doc.get("municipality_name", ""), "documents": docs}


def load_raw_texts(roots: list[Path], keyword: str, routes: list[str]) -> dict[str, dict[str, list[str]]]:
    """自治体コード → URL → 本文(元のまま。roots の順に新しい方から並べる)。保存した本文(PDFとHTMLページ)。"""
    from localgov_crawler import survey as sv
    out: dict[str, dict[str, list[str]]] = {}
    for root in roots:
        for route in routes:
            for r in sv.load_pdf_texts(root, keyword, route):
                for p in r["pdfs"]:
                    out.setdefault(r["municipality"]["code"], {}).setdefault(p["url"], []).append(p["text"])
            for r in sv.load_page_texts(root, keyword, route):
                for p in r["pages"]:
                    out.setdefault(r["municipality"]["code"], {}).setdefault(p["url"], []).append(p["text"])
    return out


def all_routes() -> list[str]:
    routes: list[str] = []
    for f in ("weekly_facility.json", "weekly_events.json"):
        routes += json.loads((ROOT / "config" / "survey_sets" / f).read_text(encoding="utf-8"))["routes"]
    cfg = json.loads((ROOT / "config" / "weekly_batch.json").read_text(encoding="utf-8"))
    for p in cfg["prefectures"]:
        routes += [f"weekly_pdf_{p['slug']}", f"weekly_ev_{p['slug']}", f"weekly_{p['slug']}"]
    routes += ["pdf5_aichi", "pdf5_fukui", "pdf5_saitama"]
    return list(dict.fromkeys(routes))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keyword", required=True)
    ap.add_argument("--extract-dir")
    ap.add_argument("--out")
    ap.add_argument("--surveys", nargs="+", default=[str(ROOT / "data/survey")], help="保存した本文のある場所。新しい順に複数(過去のコミットから取り出した分も渡せる)")
    ap.add_argument("--window", type=int, default=WINDOW)
    a = ap.parse_args()
    ex_dir = Path(a.extract_dir) if a.extract_dir else ROOT / "data" / "extract_ai" / a.keyword
    out_dir = Path(a.out) if a.out else ROOT / "data" / "extract_ai" / f"{a.keyword}_evidence"
    out_dir.mkdir(parents=True, exist_ok=True)
    raw = load_raw_texts([Path(x) for x in a.surveys], a.keyword, all_routes())
    today = datetime.date.today().isoformat()
    n_docs = n_chars = 0
    for f in sorted(ex_dir.glob("*.json")):
        doc = json.loads(f.read_text(encoding="utf-8"))
        code = doc.get("municipality_code", f.stem)
        target = out_dir / f"{code}.json"
        prev = json.loads(target.read_text(encoding="utf-8")) if target.exists() else None
        snap = snapshot_one(doc, raw.get(code, {}), prev, today, a.window)
        if not snap["documents"]:
            continue
        target.write_text(json.dumps(snap, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        n_docs += len(snap["documents"])
        n_chars += sum(len(x) for d in snap["documents"].values() for x in d["excerpts"])
    print(f"スナップショット: {n_docs}資料・{n_chars}文字 → {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
