"""体育施設の公式サイトの台帳(D-186)。

役所のサイトのスポーツ関連ページからリンクされた外部サイト(指定管理者のサイトを含む)を、ホスト単位でまとめる。
台帳の材料は、保存済みの調査(`data/survey/<keyword>/<route>/<県>/<自治体>.json`)だけ。ここではネットワークに接続しない。
- `external_links`: 外部リンクの記録(取りに行かずに残したもの。Step 0 以降の実行で出る)
- role=external のページ: 外部サイトをたどって取得したページ(それ以前の実行にも残っている)
台帳に入れた施設サイトを実際に巡回するのは `facility_survey.py`(キーワードに依存しない入口)。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable
from urllib.parse import urldefrag, urlsplit

REGISTRY_SCHEMA = 1

# 全国組織・保険・電子申請・例規集・天気・予約システムなど、体育施設のサイトではないことが保存データで分かったホスト。外部サイトの枠も使わない
NATIONAL_HOST = re.compile(
    r"toto-growing|toto-dream|totogoal|jspo|japan-sports|sportsanzen|zentaishi|kokuho|kyoukaikenpo|jfa\.jp|bgf\.or|health-net|lsf\.or|jpfa|jcqhc|qqzaidan|molkky|parkgolf\.or|logoform|e-tumo|g-reiki|wagmap|wmg2027|gkren|sjc\.ne|d1-law|tenki\.jp|spacepad|japanpost|post\.japanpost|jpnsport|mext\.|sports\.go\.jp",
    re.I,
)

FACILITY_WORDS = re.compile(r"体育館|スポーツセンター|アリーナ|運動公園|体育施設|スポーツ施設|プール|総合運動|武道館|陸上競技場|球場|スポーツ公園|スポーツ広場|テニスコート|グラウンド|グランド|スポーツ会館|総合体育|スポーツプラザ|スポーツホール|トレーニング|運動場|競技場|スポーツ広場|健康運動")
OPERATOR_WORDS = re.compile(r"指定管理|財団|公社|事業団|共同事業体|ミズノ|コナミ|セントラルスポーツ|東急|ルネサンス|ティップネス|オーエンス|日本管財|大和リース|シンコー|サンケイ|スポーツ振興|TAC|ＴＡＣ|スポーツコミッション", re.I)
ASSOCIATION_WORDS = re.compile(r"協会|連盟|連合|クラブ|同好会|サークル|スポーツ少年団|スポーツ推進")

MAX_ENTRIES_PER_HOST = 40
MAX_TEXTS = 3


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def is_denied_host(host: str) -> bool:
    return bool(NATIONAL_HOST.search(host))


def classify_site(texts: Iterable[str], host: str = "") -> str:
    """facility(体育館・プール等の施設)/ operator(指定管理者・財団など運営者)/ association(協会・クラブ)/ other。リンク文言・題名・ホスト名の語による目安。"""
    joined = re.sub(r"グラウ?ンド[\s・･\-ー]*ゴルフ", "", " ".join(texts))  # 『グラウンド・ゴルフ協会』を『グラウンド』(施設)と取り違えない
    if FACILITY_WORDS.search(joined) or re.search(r"gym|arena|sports?-?(center|park)|taiikukan|pool", host, re.I):
        return "facility"
    if OPERATOR_WORDS.search(joined):
        return "operator"
    if ASSOCIATION_WORDS.search(joined):
        return "association"
    return "other"


def _site(sites: dict, host: str) -> dict:
    return sites.setdefault(host, {"host": host, "municipalities": {}, "entries": {}, "titles": {}, "link_texts": {}, "visited": 0, "linked": 0, "ext_hit_pages": 0})


def _add_text(bucket: dict, text: str) -> None:
    text = (text or "").strip()
    if text:
        bucket[text] = bucket.get(text, 0) + 1


def collect(surveys: Iterable[dict]) -> dict[str, dict]:
    """調査の結果(1自治体1件)から、外部ホストごとの材料を集める。"""
    sites: dict[str, dict] = {}
    for s in surveys:
        m = s["municipality"]
        for p in s.get("pages", []):
            if p.get("role") != "external":
                continue
            host = (p.get("external_host") or host_of(p["url"])).lower()
            site = _site(sites, host)
            site["municipalities"][m["code"]] = m["name"]
            site["visited"] += 1
            site["ext_hit_pages"] += bool(p.get("ext_hit"))
            _add_text(site["titles"], p.get("title", "")[:60])
            if p.get("depth") == 0:
                url = urldefrag(p["url"])[0]
                site["entries"].setdefault(url, {"url": url, "link_text": p.get("link_text", ""), "municipality_code": m["code"], "parent": p.get("parent", "")})
                _add_text(site["link_texts"], p.get("link_text", "")[:40])
        for l in s.get("external_links", []):
            host = host_of(l["url"])
            if not host:
                continue
            site = _site(sites, host)
            site["municipalities"][m["code"]] = m["name"]
            site["linked"] += 1
            url = urldefrag(l["url"])[0]
            site["entries"].setdefault(url, {"url": url, "link_text": l.get("text", ""), "municipality_code": m["code"], "parent": l.get("parent", "")})
            _add_text(site["link_texts"], l.get("text", "")[:40])
    return sites


def build_registry(surveys: Iterable[dict]) -> dict:
    """台帳。1ホスト1件。全国組織などの除外ホストは入れず、数だけ `denied` に残す。
    実行のたびに変わる項目(時刻など)は入れない(変わらないファイルを書き換えないため。D-179)。"""
    sites = collect(surveys)
    out_sites, denied = [], 0
    for host in sorted(sites):
        v = sites[host]
        if is_denied_host(host):
            denied += 1
            continue
        titles = [t for t, _ in sorted(v["titles"].items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_TEXTS]]
        link_texts = [t for t, _ in sorted(v["link_texts"].items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_TEXTS]]
        cls = classify_site(titles + link_texts, host)
        entries = sorted(v["entries"].values(), key=lambda e: (e["municipality_code"], e["url"]))[:MAX_ENTRIES_PER_HOST]
        out_sites.append({
            "host": host, "class": cls, "crawl": cls in ("facility", "operator"),
            "municipalities": [{"code": c, "name": n} for c, n in sorted(v["municipalities"].items())],
            "entries": entries, "titles": titles, "link_texts": link_texts,
            "sources": {"visited_pages": v["visited"], "linked": v["linked"], "ext_hit_pages": v["ext_hit_pages"]},
        })
    by_class: dict[str, int] = {}
    for x in out_sites:
        by_class[x["class"]] = by_class.get(x["class"], 0) + 1
    return {"schema_version": REGISTRY_SCHEMA, "denied_hosts": denied, "by_class": dict(sorted(by_class.items())), "sites": out_sites}


def write_registry(path: Path, registry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(registry, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def load_registry(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


CRAWL_CLASSES = ("facility", "operator")


def select_sites(registry: dict, prefecture_code: str = "", shard: tuple[int, int] = (0, 1), classes: tuple[str, ...] = CRAWL_CLASSES) -> list[dict]:
    """巡回する施設サイト。県コード(2桁)を指定すると、その県の自治体がリンクしているエントリだけを入口にする(他県の自治体の入口は外す)。
    シャードは**ホスト名のハッシュ**で分ける(同じホストが複数のシャードに入らない = 1ホスト1リクエスト/秒を全体で守れる)。"""
    import hashlib
    idx, total = shard
    out = []
    for site in registry["sites"]:
        if site["class"] not in classes:  # 既定は施設と運営者。協会(association)は --classes で足す
            continue
        entries = [e for e in site["entries"] if not prefecture_code or e["municipality_code"][:2] == prefecture_code]
        if not entries:
            continue
        if int(hashlib.sha1(site["host"].encode()).hexdigest(), 16) % total != idx:
            continue
        out.append({**site, "entries": entries, "municipalities": [m for m in site["municipalities"] if not prefecture_code or m["code"][:2] == prefecture_code]})
    return out
