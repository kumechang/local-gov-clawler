"""config/weekly_batch.json から、毎週の自動実行の対象(県ごと)を決めて、GitHub Actionsの出力に書く(D-154)。"""
import datetime
import json
import os
import sys
from pathlib import Path

JST = datetime.timezone(datetime.timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent

# 追加のワードが無い県に入れる、中身のない1件(GitHub Actionsの matrix は空にできないため。使われない。weekly-prefecture.yml の has_extras が空のとき飛ばす)
DUMMY_EXTRA = {"keyword": "none", "route": "none", "max_pages": "1", "read_pdf": "", "ocr_pdf": "", "follow_external": "", "save_text": "", "max_pdfs": "1"}


def extra_slugs(cfg: dict, ex: dict) -> list[str]:
    """追加のワードを回す県のslug。\"all\" なら config の全県(D-190)。configに無い県のslugは含めない。"""
    all_slugs = [p["slug"] for p in cfg["prefectures"]]
    want = ex.get("prefectures", "all")
    return all_slugs if want == "all" else [s for s in all_slugs if s in want]


def active_extras(cfg: dict) -> tuple[list[dict], list[str]]:
    """動かす追加のワード(有効で、ワード設定ファイルがあるもの)と、飛ばした理由。"""
    out, notes = [], []
    for ex in cfg.get("extra_keywords", []):
        kw = ex["keyword"]
        if not ex.get("enabled", True):
            notes.append(f"追加のワード {kw} は enabled が false のため、実行しない")
        elif not (ROOT / "config/keywords" / f"{kw}.json").exists():
            notes.append(f"config/keywords/{kw}.json が無いため、追加のワード {kw} は実行しない")
        elif kw == cfg["keyword"]:
            notes.append(f"追加のワード {kw} は主のワードと同じため、実行しない")
        else:
            out.append(ex)
    return out, notes


def extra_run(ex: dict, slug: str) -> dict:
    """追加のワードの、1県ぶんの調査の設定(survey.yml への入力。値はすべて文字列)。"""
    return {"keyword": ex["keyword"], "route": ex["route_prefix"] + slug, "max_pages": str(ex.get("max_pages", 200)), "read_pdf": "1" if ex.get("read_pdf") else "", "ocr_pdf": "1" if ex.get("ocr_pdf") else "",
            "follow_external": "1" if ex.get("follow_external") else "", "save_text": "1" if ex.get("save_text") else "", "max_pdfs": str(ex.get("max_pdfs", 20))}


def plan(config_path: str, only_prefecture: str = "") -> tuple[list[dict], list[str]]:
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    if not cfg.get("enabled", False):
        return [], ["config/weekly_batch.json の enabled が false のため、実行しない"]
    keyword = cfg["keyword"]
    if not Path(f"config/keywords/{keyword}.json").exists():
        return [], [f"config/keywords/{keyword}.json が無いため、実行しない"]
    targets, notes = [], []
    extras, extra_notes = active_extras(cfg)
    notes += extra_notes
    for p in cfg["prefectures"]:
        if only_prefecture and only_prefecture not in (p["name"], p["slug"]):
            continue
        runs = [extra_run(ex, p["slug"]) for ex in extras if p["slug"] in extra_slugs(cfg, ex)]
        targets.append({
            "prefecture": p["name"], "slug": p["slug"], "shards": str(p.get("shards", 1)), "keyword": keyword, "from_route": cfg.get("from_route", "redecide_v12_1"),
            "facility_route": cfg["facility_route_prefix"] + p["slug"], "event_route": cfg["event_route_prefix"] + p["slug"], "detail_route": cfg["detail_route_prefix"] + p["slug"],
            "facility_max_pages": str(cfg.get("facility_max_pages", 200)), "facility_max_pdfs": str(cfg.get("facility_max_pdfs", 20)), "follow_external": "1" if cfg.get("follow_external") else "", "event_max_pages": str(cfg.get("event_max_pages", 300)),
            "extras": json.dumps({"include": runs or [DUMMY_EXTRA]}, ensure_ascii=False), "has_extras": "1" if runs else "",
        })
    if only_prefecture and not targets:
        notes.append(f"県 {only_prefecture} が config/weekly_batch.json に無い")
    return targets, notes


def facility_sites_plan(cfg: dict) -> dict:
    """体育施設サイトの段(D-186〜)の設定。workflow_call への入力(値はすべて文字列)。enabled でないとき enabled は空。"""
    fs = cfg.get("facility_sites") or {}
    keywords = [k for k in fs.get("keywords", [cfg["keyword"]]) if (ROOT / "config/keywords" / f"{k}.json").exists()]
    on = bool(cfg.get("enabled")) and bool(fs.get("enabled")) and bool(keywords)
    return {"fs_enabled": "1" if on else "", "fs_route": fs.get("route", "weekly_facility_sites"), "fs_keywords": " ".join(keywords), "fs_classes": fs.get("classes", "facility operator"), "fs_shards": str(fs.get("shards", 12))}


def main() -> int:
    targets, notes = plan("config/weekly_batch.json", os.environ.get("PREFECTURE", ""))
    week = datetime.datetime.now(JST).strftime("%Y-%m-%d")
    dummy = {"prefecture": "none", "slug": "none", "shards": "1", "keyword": "none", "from_route": "none", "facility_route": "none", "event_route": "none", "detail_route": "none", "facility_max_pages": "1", "facility_max_pdfs": "1", "follow_external": "", "event_max_pages": "1", "extras": json.dumps({"include": [DUMMY_EXTRA]}), "has_extras": ""}
    fsp = facility_sites_plan(json.loads((ROOT / "config/weekly_batch.json").read_text(encoding="utf-8")))
    lines = [f"count={len(targets)}", f"week={week}", "matrix=" + json.dumps({"include": targets or [dummy]}, ensure_ascii=False)] + [f"{k}={v}" for k, v in fsp.items()]
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    else:
        print("\n".join(lines))
    extra_kw = sorted({r["keyword"] for t in targets if t["has_extras"] for r in json.loads(t["extras"])["include"]})
    n_extra = sum(1 for t in targets if t["has_extras"])
    text = f"## 毎週の自動実行の計画({week}、日本時間)\n\n" + (f"- 対象: {len(targets)}県(シャード合計 {sum(int(t['shards']) for t in targets)})\n" if targets else "- 実行する対象なし\n") \
        + (f"- 追加のワードの調査: {n_extra}県({'、'.join(extra_kw)})\n" if n_extra else "") + (f"- 体育施設サイトの巡回: 実行する({fsp['fs_keywords']}、{fsp['fs_shards']}シャード)\n" if fsp["fs_enabled"] else "- 体育施設サイトの巡回: enabled が false のため実行しない\n") + "".join(f"- {n}\n" for n in notes)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        Path(summary).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
