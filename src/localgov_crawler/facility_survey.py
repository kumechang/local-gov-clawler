"""体育施設の公式サイト(台帳 `facility_sites.py`)の巡回(D-186)。キーワードの情報を増やすための段。

役所のサイトの巡回(`survey.py`)と取得ルールは同じ: ロボットファイルのDisallowは取得しない(届かなければ見ない)、
1ホスト1リクエスト/秒以下、UAに連絡先、CAPTCHA/WAFは突破しない、予約システム・ログインが要るページには入らない、HTMLの原本は保存しない。
違いは単位: **1ホスト=1つの処理**。同じホストを複数の自治体(県)の巡回が別々に取りに行かないので、1ホスト1秒1リクエストが全体で守れる。
入口は台帳のエントリ(役所のページがリンクしていたURL)。そこから同じホストの、施設・教室・イベント・お知らせ・料金・利用案内などのページを浅くたどる。
キーワードは複数同時に当てられる(追加のアクセスは増えない)。"""
from __future__ import annotations

import json
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urldefrag

from . import survey as sv
from .fetcher import Fetcher
from .html import decode_bytes, parse_html
from .nav import base_host, extract_links, is_same_site, norm_text
from .pipeline import Config, _Ctx, _now

FACILITY_SITE_SCHEMA = 1
FOLLOW_FACILITY = re.compile(
    r"施設|案内|教室|スクール|講座|イベント|大会|行事|催し|お知らせ|ニュース|新着|トピックス|料金|利用|団体|サークル|体育館|アリーナ|プール|トレーニング|グラウンド|グランド|コート|競技場|運動場|武道|スポーツ|ご利用|開放|個人利用|種目|スケジュール|カレンダー|年間"
)
NEWS_LISTING = re.compile(r"お知らせ|ニュース|新着|トピックス|情報一覧")
BLOCKED_LIMIT = 3  # 続けて403・429が返ったら、そのホストは止める
DEAD_LIMIT = 6  # 続けて応答が無い(タイムアウト・接続失敗)ときも止める。1ページ約20秒×100ページで30分以上かかったホストがあった(D-196)
SITE_DIR = "sites"
TEXT_DIR = "_pagetext"
REQUESTS_DIR = "_requests"


@dataclass
class SiteConfig:
    route: str = "pilot"
    max_entries: int = 10  # 1ホストで入口にするエントリの数
    max_pages_per_entry: int = 25
    max_pages_per_host: int = 100
    max_seconds_per_host: float = 600.0  # 1ホストにかける時間の上限(秒)。遅いサイトで1つのシャードが止まらなくなるのを防ぐ(D-196)
    depth: int = 2  # 入口から何階層たどるか
    snippet_chars: int = 30
    retry_wait: float = 2.0
    save_text: bool = True

    def survey_config(self) -> sv.SurveyConfig:
        return sv.SurveyConfig(route=self.route, snippet_chars=self.snippet_chars, retry_wait=self.retry_wait)


def _follow_priority(text: str, specs: list[sv.KeywordSpec]) -> int:
    if any(s.in_text(text) for s in specs):
        return 0
    if sv.EVENT_LINK.search(text):
        return 1
    return 2


def survey_site(site: dict, fetcher: Fetcher, specs: list[sv.KeywordSpec], cfg: SiteConfig) -> dict:
    """台帳の1ホストを巡回する。(site は `facility_sites.select_sites` の1件)"""
    started = _now()
    host = site["host"]
    out: dict = {
        "schema_version": FACILITY_SITE_SCHEMA, "host": host, "class": site.get("class", ""), "municipalities": site.get("municipalities", []),
        "keywords": [s.name for s in specs],
        "run": {"route": cfg.route, "started_at": started, "finished_at": "", "max_pages_per_entry": cfg.max_pages_per_entry, "max_pages_per_host": cfg.max_pages_per_host, "depth": cfg.depth},
        "outcome": "", "failure_class": "", "entries": [], "pages": [], "pdf_link_hits": [], "stopped": "exhausted", "requests": [], "page_texts": [],
    }
    ctx = _Ctx(fetcher, Config(route=cfg.route, max_requests=int(cfg.max_pages_per_host * 1.3) + cfg.max_entries + 5, retry_wait=cfg.retry_wait))
    scfg = cfg.survey_config()
    per_spec: dict[str, list[dict]] = {s.name: [] for s in specs}
    try:
        _survey_site(site, ctx, specs, cfg, scfg, out, per_spec)
    finally:
        out["requests"] = ctx.log
        out["robots_skipped"] = ctx.robots_skipped
        out["run"]["finished_at"] = _now()
        out["run"]["request_count"] = len(ctx.log)
        fetched = len([p for p in out["pages"] if p.get("fetched")])
        for name, pages in per_spec.items():
            sv._drop_boilerplate(pages, fetched)  # 多くのページに同じ文脈で出る語(共通のバナー)は数えない
            by_url = {p["url"]: p for p in pages}
            for page in out["pages"]:
                src = by_url.get(page["url"])
                if src is not None:
                    page.setdefault("hits", {})[name] = {k: src.get(k) for k in ("hit", "boilerplate", "count", "in_title", "snippets", "negated", "link_hits") if src.get(k) not in (None, [], 0, False)}
        for page in out["pages"]:
            page["hit_keywords"] = sorted(n for n, h in page.get("hits", {}).items() if h.get("hit"))
        out["hit_keywords"] = sorted({n for p in out["pages"] for n in p["hit_keywords"]})
        out["found"] = bool(out["hit_keywords"])
        keep = {p["url"]: p["hit_keywords"] for p in out["pages"] if p["hit_keywords"]}
        out["page_texts"] = [dict(t, keywords=keep[t["url"]]) for t in out["page_texts"] if t["url"] in keep]
    return out


def failed_site(site: dict, specs: list[sv.KeywordSpec], cfg: SiteConfig, exc: Exception) -> dict:
    """巡回の途中で予期しない例外が出たホストの記録。結果は空で、原因を残して先へ進む。"""
    now = _now()
    return {
        "schema_version": FACILITY_SITE_SCHEMA, "host": site["host"], "class": site.get("class", ""), "municipalities": site.get("municipalities", []), "keywords": [s.name for s in specs],
        "run": {"route": cfg.route, "started_at": now, "finished_at": now, "max_pages_per_entry": cfg.max_pages_per_entry, "max_pages_per_host": cfg.max_pages_per_host, "depth": cfg.depth, "request_count": 0},
        "outcome": "error", "failure_class": "exception", "error": f"{type(exc).__name__}: {exc}"[:300], "entries": [], "pages": [], "pdf_link_hits": [], "stopped": "exception", "requests": [], "page_texts": [],
        "hit_keywords": [], "found": False,
    }


def _robots_error(ctx: _Ctx) -> str:
    return next((q.get("error_class") or f"http_{q.get('status')}" for q in reversed(ctx.log) if q.get("url", "").endswith("/robots.txt")), "")


def _survey_site(site: dict, ctx: _Ctx, specs: list[sv.KeywordSpec], cfg: SiteConfig, scfg: sv.SurveyConfig, out: dict, per_spec: dict) -> None:
    entries = site["entries"][: cfg.max_entries]
    if not entries:
        out["outcome"] = "no_entry"
        return
    site_host = base_host(entries[0]["url"])
    info = ctx.load_robots(entries[0]["url"])
    if info.unreachable:
        out["outcome"], out["failure_class"] = "fetch_failed", "robots_unreachable"
        out["robots_error"] = _robots_error(ctx)  # 届かなかった原因(tls・dns・timeout・http_5xxなど。D-183と同じ)
        return
    seen: set[str] = set()
    t0 = time.monotonic()
    dead = 0  # 続けて応答が無かった回数
    blocked = 0  # 続けて403・429が返った回数。WAF・遮断は突破しないので、続くホストはそこで止める(D-192)
    for entry in entries:
        out["entries"].append({"url": entry["url"], "link_text": entry.get("link_text", ""), "municipality_code": entry.get("municipality_code", "")})
        if len([p for p in out["pages"] if p.get("fetched")]) >= cfg.max_pages_per_host:
            out["stopped"] = "max_pages_per_host"
            break
        count = 0
        todo: deque[tuple[str, int, str]] = deque([(urldefrag(entry["url"])[0], 0, entry.get("link_text", ""))])
        while todo:
            url, depth, link_text = todo.popleft()
            if url in seen or sv.RESERVATION_URL.search(url):
                continue
            if count >= cfg.max_pages_per_entry or len([p for p in out["pages"] if p.get("fetched")]) >= cfg.max_pages_per_host:
                out["stopped"] = "max_pages"
                break
            if time.monotonic() - t0 > cfg.max_seconds_per_host:
                out["stopped"] = "max_seconds"
                return
            seen.add(url)
            if ctx.load_robots(url).unreachable:  # www の有無などでホストが変わっても、そのホストのロボットファイルを確認してから取る
                out["pages"].append({"url": url, "depth": depth, "link_text": link_text[:60], "status": 0, "error_class": "robots_unreachable", "fetched": False})
                continue
            res = ctx.get(url)
            if res.error_class == "budget_exceeded":
                out["stopped"], out["outcome"] = "max_requests", "surveyed"
                return
            page = {"url": url, "depth": depth, "link_text": link_text[:60], "status": res.status, "error_class": res.error_class, "fetched": False}
            dead = dead + 1 if res.status is None else 0
            if dead >= DEAD_LIMIT:
                out["pages"].append(page)
                out["stopped"], out["outcome"], out["failure_class"] = "unresponsive", "fetch_failed", res.error_class or "no_response"
                return
            blocked = blocked + 1 if res.status in (403, 429) else 0
            if blocked >= BLOCKED_LIMIT:
                out["pages"].append(page)
                out["stopped"], out["outcome"], out["failure_class"] = "blocked", "blocked", f"http_{res.status}"
                return
            if not res.ok or (res.content_type and "html" not in res.content_type.lower()) or not is_same_site(res.final_url, site_host):
                out["pages"].append(page)
                continue
            count += 1
            page["fetched"] = True
            soup = parse_html(decode_bytes(res.body, res.content_type))
            links = extract_links(soup, res.final_url, site_host)
            title, body = sv.page_text(parse_html(decode_bytes(res.body, res.content_type)))
            page.update(title=title[:80], kind=sv.classify_page(title, res.final_url))
            hit_any = False
            for spec in specs:
                f = sv._hit_fields(spec, scfg, res.final_url, title, body, links)
                f["url"] = url
                per_spec[spec.name].append(f)
                hit_any = hit_any or f["hit"]
            out["pages"].append(page)
            if cfg.save_text and hit_any:
                out["page_texts"].append(sv.page_text_record({**page, "role": "facility_site", "via": "facility_site", "parent": entry["url"]}, res, scfg.text_rows(res)))
            for l in links:
                if l.is_pdf and any(s.in_text(l.text) for s in specs) and len(out["pdf_link_hits"]) < 20:
                    out["pdf_link_hits"].append({"text": l.text[:80], "url": l.url, "page": url})
            if depth >= cfg.depth:
                continue
            cands = []
            for l in links:
                t = norm_text(l.text)
                if not l.same_site or l.is_pdf or l.region == "footer" or not t or len(t) > 40 or l.url in seen:
                    continue
                if sv.RESERVATION_URL.search(l.url) or sv.RESERVATION_TEXT.search(t):
                    continue
                if FOLLOW_FACILITY.search(t) or any(s.in_text(t) for s in specs) or sv.EVENT_LINK.search(t):
                    cands.append((_follow_priority(t, specs), len(cands), urldefrag(l.url)[0], t))
            for _, _, u, t in sorted(cands):
                todo.append((u, depth + 1, t))
    if not out["outcome"]:
        out["outcome"] = "surveyed"


def write_site(root: Path, res: dict) -> Path:
    """<root>/<route>/sites/<host>.json(ページの一覧・キーワードの有無)、<route>/_pagetext/<host>.json(キーワードがあったページの本文)、
    <route>/_requests/<host>.json(リクエストの記録。時刻つきで毎回変わるので .gitignore。実行のartifactにだけ残す)。"""
    base = Path(root) / res["run"]["route"]
    host = res["host"]
    body = {k: v for k, v in res.items() if k not in ("requests", "page_texts")}
    path = base / SITE_DIR / f"{host}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    if res.get("page_texts"):
        tp = base / TEXT_DIR / f"{host}.json"
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(json.dumps({"host": host, "route": res["run"]["route"], "keywords": res["keywords"], "municipalities": res["municipalities"], "pages": res["page_texts"]}, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    rp = base / REQUESTS_DIR / f"{host}.json"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps({"municipality": {"code": host, "name": host}, "robots_skipped": res.get("robots_skipped", 0), "run": res["run"], "requests": res["requests"]}, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    return path


def load_sites(root: Path, route: str) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((Path(root) / route / SITE_DIR).glob("*.json"))]


def page_rows(sites: list[dict]) -> list[dict]:
    """ページの一覧(1ページ=1行)。取得できたページだけ。キーワードの有無を `hit_keywords` に出す。"""
    rows = []
    for s in sites:
        munis = "|".join(m["code"] for m in s.get("municipalities", []))
        for p in s["pages"]:
            if p.get("fetched"):
                rows.append({"host": s["host"], "site_class": s.get("class", ""), "municipality_codes": munis, "page_url": p["url"], "title": p.get("title", ""), "kind": p.get("kind", ""), "depth": p["depth"], "hit_keywords": "|".join(p.get("hit_keywords", [])),
                             "snippet": next((h["snippets"][0] for h in p.get("hits", {}).values() if h.get("hit") and h.get("snippets")), "")})
    return rows


def site_rows(sites: list[dict]) -> list[dict]:
    """ホストの一覧(1ホスト=1行)。人が体育施設サイトかどうかを確かめるための表(精度の確認用)。"""
    rows = []
    for s in sites:
        fetched = [p for p in s["pages"] if p.get("fetched")]
        rows.append({"host": s["host"], "site_class": s.get("class", ""), "municipalities": "|".join(m["name"] for m in s.get("municipalities", [])), "outcome": s["outcome"], "failure_class": s.get("failure_class", ""),
                     "pages_fetched": len(fetched), "stopped": s.get("stopped", ""), "hit_keywords": "|".join(s.get("hit_keywords", [])), "top_title": (fetched[0].get("title", "") if fetched else ""),
                     "is_gym_site(人が記入: 1=体育施設・指定管理者のサイト 0=違う)": ""})
    return rows


# 実行のたびに必ず変わる項目(時刻など)。変わったかどうかの比べからは除く(D-179と同じ考え方)
_VOLATILE_RUN = ("started_at", "finished_at", "request_count")


def _stable(obj):
    if isinstance(obj, dict):
        o = {k: _stable(v) for k, v in obj.items() if k != "fetched_at"}
        if isinstance(o.get("run"), dict):
            o["run"] = {k: v for k, v in o["run"].items() if k not in _VOLATILE_RUN}
        return o
    if isinstance(obj, list):
        return [_stable(x) for x in obj]
    return obj


def merge_tree(src: Path, dst: Path) -> dict:
    """実行結果の木(src)を data/facility_sites(dst)に重ねる。内容が(時刻などを除いて)変わっていないファイルは上書きしない。リクエストの記録(_requests)は入れない。"""
    import shutil
    n = {"new": 0, "copied": 0, "unchanged": 0, "skipped_requests": 0}
    for f in sorted(p for p in Path(src).rglob("*") if p.is_file()):
        rel = f.relative_to(src)
        if REQUESTS_DIR in rel.parts:
            n["skipped_requests"] += 1
            continue
        target = Path(dst) / rel
        if target.exists() and f.suffix == ".json":
            try:
                if _stable(json.loads(f.read_text(encoding="utf-8"))) == _stable(json.loads(target.read_text(encoding="utf-8"))):
                    n["unchanged"] += 1
                    continue
            except (OSError, ValueError):
                pass
        n["new" if not target.exists() else "copied"] += 1
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, target)
    return n


def compliance(root: Path, route: str) -> dict:
    """取得ルールの遵守の計測。**ホスト単位**で、同じホストへの連続するリクエストの間隔(1秒未満)・予約/ログインらしいURLの取得を数える。
    1ホストは1つの処理だけが取る(シャードはホスト名のハッシュ)ので、全体での間隔になる。"""
    recs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((Path(root) / route / REQUESTS_DIR).glob("*.json"))]
    c = sv.compliance(recs)
    c["hosts"] = len(recs)
    return c
