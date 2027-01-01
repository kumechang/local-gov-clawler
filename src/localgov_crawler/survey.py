"""ワード調査(D-106/D-107): 一覧・施設詳細・スポーツイベントのページに、特定のワードがあるかを調べる。
ハブの特定(pipeline)の結果を入口にして、そこから同じサイト内の関連ページを浅くたどり、ページごとにワードの有無を記録する。
保存するのは、ワードの有無・出たページのURL・前後の短い文だけ(本文の転載はしない)。"""
from __future__ import annotations

import hashlib
import heapq
import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from . import __version__, hub
from .facility_sites import NATIONAL_HOST
from .fetcher import Fetcher
from .html import decode_bytes, parse_html
from .municipalities import Municipality
from .nav import base_host, extract_links, is_same_site, norm_text
from .pipeline import Config, _Ctx, _now

SURVEY_SCHEMA = 9

# 予約システム・ログインが必要なページには入らない(handoff §3、CLAUDE.md)
RESERVATION_URL = re.compile(r"yoyaku|reserve|rsv|login|logon|signin|/sp/reserve|shisetsu-?yoyaku|k-?system|eshisetsu|e-?shisetsu", re.I)
RESERVATION_TEXT = re.compile(r"予約|ログイン|申込システム|利用者登録|マイページ")
# スポーツのページとしてたどってよいリンク文言(施設・種目・場所)
FOLLOW_SPORTS = re.compile(
    rf"スポーツ|体育|運動|{hub.GROUND}|公園|広場|コート|プール|体育館|競技場|野球場|テニス|ゴルフ|ゲートボール|武道|柔道|剣道|弓道|アリーナ|センター|施設|レクリエーション|健康|ウォーキング|サッカー|バスケ|バレー|卓球|ソフトボール|マラソン|ランニング"
)
# イベントの入口・イベントのページの文言
EVENT_ENTRANCE = re.compile(r"スポーツ.{0,6}(大会|イベント|教室|行事|スケジュール|カレンダー)|大会|イベント|行事|教室|講座")
EVENT_LINK = re.compile(r"大会|イベント|行事|教室|講座|体験|交流|カップ|選手権|フェスタ|フェスティバル|祭|レクリエーション|ウォーキング|マラソン")
# 個別のお知らせ記事(入口にしない)
SITEMAP_LABEL = re.compile(r"サイトマップ|サイト内の?案内")
NEWS_LABEL = re.compile(r"お知らせ|に関する|令和|第\d+回|募集|結果|開催のお|について")
# ナビ・サイドバー等を表すクラス名・ID(トークンが完全に一致するときだけ。部分一致だと、ページ全体を囲む要素まで消してしまう、D-111)
_CHROME_TOKEN = re.compile(r"(?:g|global|local|main|side|sub|foot|head|top|page)?-?(?:nav|navi|navigation|gnav|menu|sidebar|sidenav|breadcrumbs?|pankuzu|topicpath|footer|header)", re.I)
_MAIN_SELECTORS = ("main", "[role=main]", "#main", "#main_body", "#mainContents", "#contents", "#content", "#maincontent", "article", ".main")
_DROP_TAGS = ("script", "style", "noscript")
_BLOCK_TAGS = ("p", "li", "tr", "td", "th", "dt", "dd", "div", "section", "article", "table", "ul", "ol", "dl", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "figure", "figcaption", "main")
_SEMANTIC_CHROME = ("nav", "header", "footer", "aside")
WRAPPER_RATIO = 0.6  # 本文の6割を超える要素は、ナビでなく全体を囲む要素とみなして消さない


# ページの内容による分類(題名・URLから)。たどった経路で付く role とは別に付ける
ORG_TITLE = re.compile(r"協会|連盟|連合|委員|クラブ|団体|サークル|審議会|表彰|受賞|課の仕事|会長|役員|スポーツ少年団|同好会")
EVENT_STRONG = re.compile(r"大会|イベント|教室|講座|開催|募集|日程|カレンダー|スケジュール|フェスタ|フェスティバル|選手権|カップ|結果")
EVENT_WEAK = re.compile(r"体験|交流|記録|行事")  # 『山村体験宿泊施設』のように施設名にも入る語。施設を表す語があれば施設とみなす(D-116)
FACILITY_TITLE = re.compile(r"施設|公園|運動場|運動広場|広場|体育館|グラウンド|グランド|コート|プール|競技場|野球場|センター|ゴルフ場|ひろば|宿泊")


def classify_page(title: str, url: str = "") -> str:
    """organization(協会・課の紹介など)/ event(大会・教室など)/ facility(施設・場所)/ other。題名で判断する。"""
    t = norm_text(title)
    if ORG_TITLE.search(t):
        return "organization"
    if EVENT_STRONG.search(t):
        return "event"
    facility = bool(FACILITY_TITLE.search(t) or hub.facility_head(t) or re.search(r"shisetsu|sisetu|facility|koen|park|ground", url, re.I))
    if EVENT_WEAK.search(t) and not facility:
        return "event"
    return "facility" if facility else "other"


@dataclass
class KeywordSpec:
    name: str
    label: str
    patterns: list[re.Pattern]
    ocr_patterns: list[re.Pattern] = field(default_factory=list)  # OCRの文字の崩れ(1字の誤り)を許す、ゆるいパターン(D-149)
    external_deny_hosts: list[str] = field(default_factory=list)  # 外部サイトをたどるとき、除くホスト(全国組織のサイトなど。D-161)
    exclude_patterns: list[re.Pattern] = field(default_factory=list)  # 別の意味で使われる語を除く(D-189)。一致の前後 exclude_window 文字の範囲で、この正規表現が一致と重なったら、その一致は捨てる
    exclude_window: int = 12
    categories: list[tuple[str, str, list[re.Pattern]]] = field(default_factory=list)  # 区分(D-199)。(名前, 表示名, 正規表現)。前の区分が優先。無指定(グラウンドゴルフ)なら区分なしで、出力は変わらない

    @classmethod
    def load(cls, path: str | Path) -> "KeywordSpec":
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        cats = [(c["name"], c.get("label", c["name"]), [re.compile(p) for p in c["patterns"]]) for c in d.get("categories", [])]
        patterns = [re.compile(p) for p in d.get("patterns", [])] + [p for _, _, ps in cats for p in ps]  # 区分の語は、そのまま探す語にもなる
        return cls(d["name"], d.get("label", d["name"]), patterns, [re.compile(p) for p in d.get("ocr_patterns", [])], list(d.get("external_deny_hosts", [])),
                   [re.compile(p) for p in d.get("exclude_patterns", [])], int(d.get("exclude_window", 12)), cats)

    def category_of(self, matched: str) -> str:
        """一致した語の区分の名前。どの区分にも当たらない(OCRのゆるいパターンなど)ときは最初の区分。区分が無ければ空。"""
        if not self.categories:
            return ""
        t = norm_text(matched)
        return next((name for name, _, ps in self.categories if any(p.search(t) for p in ps)), self.categories[0][0])

    def categories_in(self, matches) -> list[str]:
        """一致(re.Match)の並びの区分の名前(重複なし。区分の定義順)。"""
        if not self.categories:
            return []
        got = {self.category_of(m.group(0)) for m in matches}
        return [name for name, _, _ in self.categories if name in got]

    def _excluded(self, t: str, m: re.Match) -> bool:
        """一致の前後(exclude_window文字)の範囲で除外の正規表現を探し、**一致と重なる**ものがあれば捨てる。
        除外側は一致の文字を含めて書く(『アルティメット(?:ファイト)』『UFC・アルティメット』)。近くに別の語があるだけでは捨てない(競技の一覧を守るため)。"""
        if not self.exclude_patterns:
            return False
        lo = max(0, m.start() - self.exclude_window)
        ctx = t[lo: m.end() + self.exclude_window]
        a, b = m.start() - lo, m.end() - lo
        return any(em.start() < b and em.end() > a for x in self.exclude_patterns for em in x.finditer(ctx))

    def _finditer(self, patterns: list[re.Pattern], t: str) -> list[re.Match]:
        return [m for p in patterns for m in p.finditer(t) if not self._excluded(t, m)]

    def find_ocr(self, text: str) -> list[re.Match]:
        """OCRの文字に当てる。通常のパターンに加えて、ゆるいパターン(ocr_patterns)でも探す。"""
        t = norm_text(text)
        out = self.find(t) + self._finditer(self.ocr_patterns, t)
        return sorted(out, key=lambda m: m.start())

    def find(self, text: str) -> list[re.Match]:
        t = norm_text(text)
        out = sorted(self._finditer(self.patterns, t), key=lambda m: m.start())
        if self.categories:  # 区分ごとの語が重なる(『ultimate frisbee』と『frisbee』など)ときは、長い方だけ残す
            out = [m for m in out if not any(o is not m and o.start() <= m.start() and m.end() <= o.end() and (o.end() - o.start()) > (m.end() - m.start()) for o in out)]
        return out

    def in_text(self, text: str) -> bool:
        return bool(self.find(text))

    def find_lines(self, text: str) -> list[tuple[str, re.Match]]:
        """行(改行区切り)ごとの一致。(その行の文, 一致) の組。"""
        out = []
        for raw in text.split("\n"):
            line = norm_text(raw)
            if line:
                out += [(line, m) for m in self.find(line)]
        return out

    def find_affirmative(self, text: str) -> list[tuple[str, re.Match]]:
        """否定の文を除いた一致。ワードと**同じ行**で、直後(同じ文の中)に『いただけません・禁止』などがあるときだけ否定とみなす。
        別の行・別の項目(他のスポーツの禁止など)は無関係(D-116)。"""
        return [(l, m) for l, m in self.find_lines(text) if not is_negated(l, m.end(), m.start())]


# ワードにかかる否定(D-113、D-119)。『グラウンド・ゴルフではご利用いただけません』のように、ワードの直後に区切りなしで続く否定だけを数える。
# 同じ行でも、読点・中点・空白・括弧などで区切られた先の否定(他のスポーツの『使用禁止』など)や、『グラウンド・ゴルフ以外は…』は、ワードの否定ではない。
# 『できない』は、直後が名詞(『体験できないスポーツ』)のときは説明の修飾なので、文を終える形のときだけ数える
NEGATION = re.compile(r"いただけません|できません|できない(?=$|[。、，,)）\s]|ため|ので|です|ように|場合)|使えません|ご遠慮|不可|禁止|対象外|行えません|なれません|お断り")
NEGATION_WINDOW = 40
NEGATION_MAX_GAP = 20
CLAUSE_BREAK = re.compile(r"[、，,;；/／・･()（）「」『』\[\]【】\s]")
EXCEPT_PREFIX = re.compile(r"^(?:以外|を除|除く|のほか|の他|以外の|のみ)")


# ワードと否定の間(gap)が、この語だけでできているときだけ、ワードそのものの利用の否定とみなす(D-122)。
# 例: 『ではご利用』『は利用』『での使用は』。『管理棟では受付』(受付の話)や『なかなか体験』(説明)は、含まれない語があるので否定でない。
GAP_TOKENS = sorted(["利用", "使用", "コース", "など", "場", "で", "は", "も", "に", "を", "の", "と", "ご", "等"], key=len, reverse=True)
# ワードの前に、曜日・時期・時間などの条件がある否定は、一部の制限(『土日祝は利用できません』)なので、ワードの否定としない
CONDITION_PREFIX = re.compile(r"土曜|日曜|祝日|平日|休み|休日|夜間|雨天|期間|時間|曜日|冬|夏|以外|日は|時は|の間")


def is_negated(text: str, end: int, start: int | None = None) -> bool:
    tail = text[end: end + NEGATION_WINDOW].split("。", 1)[0]
    if EXCEPT_PREFIX.match(tail):
        return False
    m = NEGATION.search(tail)
    if not m:
        return False
    gap = tail[: m.start()]
    if len(gap) > NEGATION_MAX_GAP or CLAUSE_BREAK.search(gap):
        return False
    rest = gap
    for tok in GAP_TOKENS:
        rest = rest.replace(tok, "")
    if rest:
        return False
    if start is not None and CONDITION_PREFIX.search(text[:start].rsplit("。", 1)[-1]):
        return False
    return True


@dataclass
class SurveyConfig:
    route: str = "local"
    max_pages: int = 200  # 1自治体あたり取得するページ数の上限(サイト全体をたどらないための安全弁。時間ではなく範囲の限定)
    seed_depth: int = 2  # 入口から何階層たどるか(施設詳細・イベントとも)
    max_seeds: int = 12
    max_event_pages: int = 80  # イベントのページ(月次の一覧など)で上限を使い切らないための枠
    event_focus: bool = False  # イベント専用の探索(D-141): イベント・お知らせ・カレンダーを入口にし、イベントのページを優先してたどる
    read_pdf: bool = False  # スポーツ関連のページから出るPDFを読む(D-144)
    ocr_pdf: bool = False  # 画像だけのPDFをOCRで読む(D-149。read_pdf が前提)
    robots_retry_wait: float = 20.0  # robots.txt に届かなかったときの、やり直しまでの待ち(秒)
    late_retry: bool = False  # 実行の最後の『やり直しの回』(robots.txt に届かなかった自治体だけ、しばらく待ってもう一度。D-177)
    save_text: bool = False  # ワードがあったHTMLページの本文(文字に起こしたもの)を保存する(D-164)
    follow_external: bool = False  # スポーツ関連のページからリンクされた外部サイト(協会・指定管理者など)を少しだけ見る(D-161)
    max_external_pages: int = 12  # 1自治体あたり、外部サイトで取得するページ数の上限
    max_external_hosts: int = 4  # 1自治体あたり、見る外部ホスト数の上限
    max_pdfs: int = 20  # 1自治体で読むPDFの数
    pdf_max_pages: int = 30  # 1つのPDFで読むページ数
    snippet_chars: int = 30
    retry_wait: float = 2.0
    max_requests: int = field(default=0)  # 0なら max_pages + 8 にする

    def text_rows(self, res) -> tuple[str, str]:
        """保存用の本文(表を1行ずつにしたもの)。取得済みのHTMLをもう一度解析するだけで、追加のアクセスはしない。"""
        return page_text(parse_html(decode_bytes(res.body, res.content_type)), rows=True)

    def pipeline_config(self) -> Config:
        return Config(route=self.route, max_requests=self.max_requests or self.max_pages + 8 + (self.max_pdfs if self.read_pdf else 0) + ((self.max_external_pages + self.max_external_hosts) if self.follow_external else 0), retry_wait=self.retry_wait)


def _text_len(tag) -> int:
    return len(norm_text(tag.get_text(" ")))


def page_text(soup: BeautifulSoup, rows: bool = False) -> tuple[str, str]:
    """(題名, 本文)。ナビ・ヘッダー・フッター・サイドバーは本文から外す(全ページ共通のワードを拾わないため)。
    本文の枠(main など)があればその中だけを見る。ページ全体を囲む要素(本文の6割超)は消さない。"""
    title = norm_text(soup.title.get_text(" ")) if soup.title else ""
    h1 = soup.find("h1")
    if h1 and norm_text(h1.get_text(" ")) not in title:
        title = f"{title} {norm_text(h1.get_text(' '))}".strip()
    for tag in soup.find_all(_DROP_TAGS):
        tag.decompose()
    base = soup.body or soup
    for sel in _MAIN_SELECTORS:
        found = base.select_one(sel)
        if found is not None and _text_len(found) >= 100:
            base = found
            break
    total = _text_len(base)
    limit = total * WRAPPER_RATIO
    for tag in list(base.find_all(True)):
        if getattr(tag, "decomposed", False) or tag.attrs is None or tag is base:
            continue
        if tag.name in _SEMANTIC_CHROME:
            if tag.find(["main", "article"]) is None:  # 本文を囲んでいるものは消さない
                tag.decompose()
            continue
        tokens = [t for t in (tag.get("class") or []) + [tag.get("id") or ""] if t]
        if any(_CHROME_TOKEN.fullmatch(t.replace("_", "-")) for t in tokens) and _text_len(tag) <= limit:
            tag.decompose()
    if rows:
        # 保存用: 表は1行(セルを ' | ' でつなぐ)にして、行の対応(施設名と住所など)が分かるようにする(D-164)
        for tr in reversed(base.find_all("tr")):
            cells = [norm_text(c.get_text(" ")) for c in tr.find_all(["th", "td"], recursive=False)]
            tr.clear()
            tr.append(" | ".join(c for c in cells if c))
    # ブロック要素の境目を改行にして、行ごとに見られるようにする(否定の文を同じ行だけで判断するため、D-116)
    for br in base.find_all("br"):
        br.replace_with("\n")
    for tag in base.find_all(_BLOCK_TAGS):
        tag.insert_before("\n")
        tag.insert_after("\n")
    lines = [norm_text(l) for l in base.get_text("").split("\n")]
    return title, "\n".join(l for l in lines if l)


def match_keys(spec: KeywordSpec, text: str, limit: int = 5, affirmative: bool = False) -> list[str]:
    """ワードと、その直後の15文字。全ページ共通の文(ナビ・バナー)を見分ける目印。"""
    pairs = spec.find_affirmative(text) if affirmative else spec.find_lines(text)
    return [line[m.start(): m.end() + 15] for line, m in pairs[:limit]]


def snippets(spec: KeywordSpec, text: str, chars: int = 30, limit: int = 3, affirmative: bool = False) -> list[str]:
    pairs = spec.find_affirmative(text) if affirmative else spec.find_lines(text)
    return [line[max(0, m.start() - chars): m.end() + chars] for line, m in pairs[:limit]]


def _ocr_snippets(spec: KeywordSpec, text: str, chars: int = 30, limit: int = 3) -> list[str]:
    t = norm_text(text)
    return [t[max(0, m.start() - chars): m.end() + chars] for m in spec.find_ocr(t)[:limit]]


def seeds_from_result(result: dict, max_seeds: int = 12) -> list[dict]:
    """ハブ判定の結果から、調べ始めるページ(入口)を集める。同点の候補も全部入れる。"""
    seeds: list[dict] = []
    seen: set[str] = set()

    def add(url: str, role: str, source: str, text: str = "") -> None:
        if url and url not in seen and not RESERVATION_URL.search(url):
            seen.add(url)
            seeds.append({"url": url, "role": role, "source": source, "text": text})

    for ge in result.get("genre_entrypoints", []):
        sel = ge.get("selected")
        if sel:
            add(sel["url"], "listing", "selected", sel.get("text", ""))
        for c in ge.get("candidates", []):
            if c.get("kind", "").startswith("sports") or (c.get("kind") == "generic" and c.get("score", 0) >= hub.MIN_SCORE):
                if c.get("score", 0) >= 5 and not hub.NOT_LISTING.search(norm_text(c.get("text", ""))):
                    add(c["url"], "listing", "candidate", c.get("text", ""))
    for u in (result.get("site_profile", {}).get("sitemap", {}).get("keyword_urls") or [])[:5]:
        add(u, "sports_nav", "sitemap", "")  # サイトマップのXMLにあった、スポーツ・施設らしいURL(D-161)
    nav = [l for l in result.get("nav_links", []) if l.get("same_site") and not l.get("is_pdf")]
    for l in nav:
        t = norm_text(l["text"])
        if len(t) <= 24 and hub.SPORTS_WORD.search(t) and not RESERVATION_TEXT.search(t) and not NEWS_LABEL.search(t):
            add(l["url"], "event" if EVENT_ENTRANCE.search(t) else "sports_nav", "nav", t)
    for l in nav:
        t = norm_text(l["text"])
        if len(t) <= 24 and EVENT_ENTRANCE.search(t) and not RESERVATION_TEXT.search(t) and not NEWS_LABEL.search(t):
            add(l["url"], "event", "nav", t)
    order = {"listing": 0, "sports_nav": 1, "event": 2}
    return sorted(seeds, key=lambda s: order[s["role"]])[:max_seeds]


# イベント専用の探索の入口(D-141): イベント・行事・カレンダー・催し、スポーツ関連のお知らせ・新着
EVENT_FOCUS_ENTRANCE = re.compile(r"イベント|行事|カレンダー|催し|大会|スケジュール|新着|お知らせ|ニュース|広報|スポーツ")
PAGER = re.compile(r"^(?:次|前|翌|先|前の|次の)(?:へ|ページ|月|の月|週|のページ)|^(?:次|前)$|^\d{1,2}$|^[<>＜＞«»‹›]+$|^(?:次へ|前へ)")


def event_focus_seeds(result: dict, max_seeds: int = 12) -> list[dict]:
    """イベント専用の探索の入口: ナビのイベント・行事・カレンダー・お知らせ。スポーツの入口(一覧)も、その先のイベントのために加える。"""
    seeds: list[dict] = []
    seen: set[str] = set()

    def add(url: str, role: str, source: str, text: str = "") -> None:
        if url and url not in seen and not RESERVATION_URL.search(url):
            seen.add(url)
            seeds.append({"url": url, "role": role, "source": source, "text": text})

    nav = [l for l in result.get("nav_links", []) if l.get("same_site") and not l.get("is_pdf")]
    for l in nav:
        t = norm_text(l["text"])
        if 0 < len(t) <= 24 and EVENT_FOCUS_ENTRANCE.search(t) and not RESERVATION_TEXT.search(t):
            add(l["url"], "event", "nav", t)
    for sd in seeds_from_result(result, max_seeds):
        add(sd["url"], "event" if sd["role"] == "event" else sd["role"], sd["source"], sd.get("text", ""))
    order = {"event": 0, "sports_nav": 1, "listing": 2}
    return sorted(seeds, key=lambda x: order.get(x["role"], 3))[:max_seeds]


BROAD_NAV = re.compile(r"サイトマップ|サイト内の?案内|文化|生涯学習|学習|教育|くらし|暮らし|生活|施設|市民|町民|村民|観光|イベント|行事|健康|レクリエーション|分野|目的|各課")


# トップが『入口だけのページ』(公式サイトへの案内など)の自治体の、本体への入口(D-163)
GATEWAY_LABEL = re.compile(r"オフィシャル|公式|行政|役場|市政|町政|村政|ホームページ|トップページ|ENTER|入口", re.I)


def fallback_seeds(links: list[dict], max_seeds: int = 12) -> list[dict]:
    """スポーツの入口が見つからない自治体の入口(D-117)。トップのナビにある『サイトマップ』『文化・生涯学習』『施設』『イベント』などの
    大分類を入口にし、その先でスポーツのリンクを探す(1階層深くたどる)。"""
    cand = []
    for l in links:
        t = norm_text(l.get("text", ""))
        if not l.get("same_site", True) or l.get("is_pdf") or len(t) > 24 or not t:
            continue
        if not (BROAD_NAV.search(t) or hub.SPORTS_WORD.search(t) or GATEWAY_LABEL.search(t)) or RESERVATION_TEXT.search(t) or NEWS_LABEL.search(t) or RESERVATION_URL.search(l["url"]):
            continue
        if SITEMAP_LABEL.search(t):
            rank = 0
        elif GATEWAY_LABEL.search(t) and not hub.SPORTS_WORD.search(t) and len(links) <= 15:
            rank = 0  # リンクが少ない入口だけのページでは、本体への入口を最優先にする
        elif hub.SPORTS_WORD.search(t):
            rank = 1
        elif re.search(r"文化|生涯学習|学習|教育", t):
            rank = 2
        elif re.search(r"施設|イベント|行事", t):
            rank = 3
        else:
            rank = 4
        cand.append((rank, t, l["url"]))
    seeds, seen = [], set()
    for rank, t, url in sorted(cand, key=lambda x: x[0]):
        if url in seen:
            continue
        seen.add(url)
        seeds.append({"url": url, "role": "sports_nav" if hub.SPORTS_WORD.search(t) else "broad", "source": "fallback", "text": t})
    return seeds[:max_seeds]


SITEMAP_PATH = re.compile(r"sitemap|site_map|site-map", re.I)


def sitemap_page_urls(result: dict, links: list[dict], base_url: str) -> list[str]:
    """サイトマップのページ(HTML)のURL。トップのリンクの『サイトマップ』と、ハブ判定で見えたURLの先頭の階層(例 /sitemap.html)から。根拠のある先だけ(当てずっぽうの取得はしない)。"""
    from urllib.parse import urljoin
    urls: list[str] = []
    for l in links:
        if SITEMAP_LABEL.search(norm_text(l.get("text", ""))) and not str(l.get("url", "")).lower().endswith(".xml"):
            urls.append(l["url"])
    for path in (result.get("site_profile", {}).get("sitemap", {}).get("top_level_paths") or {}):
        if SITEMAP_PATH.search(path) and not path.lower().endswith(".xml"):
            urls.append(urljoin(base_url, path))
    return list(dict.fromkeys(urls))


def _child_role(parent_role: str, text: str, spec: KeywordSpec, event_focus: bool = False) -> str | None:
    """リンクをたどるか・たどるならどの役割か。たどらないなら None。"""
    t = norm_text(text)
    if event_focus and parent_role == "event" and len(t) <= 60 and not RESERVATION_TEXT.search(t):
        if spec.in_text(t) or EVENT_LINK.search(t) or FOLLOW_SPORTS.search(t) or PAGER.search(t):
            return "event"  # イベント専用の探索: 一覧のページ送り(次へ・前月・番号)と、イベントらしいリンクをたどる
        return None
    if len(t) > 60 or RESERVATION_TEXT.search(t) or hub.STRONG_NEWS.search(t) and not EVENT_LINK.search(t):
        return None
    if parent_role == "broad" and hub.SPORTS_WORD.search(t) and not spec.in_text(t):
        return "sports_nav"  # 入口が見つからない自治体: 大分類のページの中の『スポーツ』への入口(D-117)
    if spec.in_text(t):
        return "facility" if parent_role != "event" else "event"
    if parent_role == "event":
        return "event" if (EVENT_LINK.search(t) or FOLLOW_SPORTS.search(t)) else None
    if EVENT_LINK.search(t) and FOLLOW_SPORTS.search(t):
        return "event"
    if hub.facility_head(t) or FOLLOW_SPORTS.search(t):
        return "facility"
    return None


def _priority(role: str, depth: int, text: str, spec: KeywordSpec, event_focus: bool = False) -> tuple[int, int]:
    """小さいほど先に取得する。0=ワードを含むリンク、1=一覧・スポーツの入口・施設名、2=その他のスポーツ関連、3=イベント。
    イベント専用の探索(event_focus)では、イベントを1にして、ページ送りより先に取る。"""
    if spec.in_text(text):
        return 0, depth
    if event_focus and role == "event":
        return 1, depth
    if role in ("listing", "sports_nav") or (role == "facility" and hub.facility_head(text)):
        return 1, depth
    if role == "event":
        return 3, depth
    return 2, depth


# PDFを読む(D-144)
PDF_WORTHY = re.compile(r"施設|一覧|案内|利用|大会|要項|スポーツ|体育|公園|パークゴルフ|ゴルフ|マップ|パンフ|ガイド|運動|広場|グラウンド|グランド|コート|イベント|教室|行事|日程|カレンダー", re.I)
PDF_OTHER_DOC = re.compile(r"議事録|会議録|議事概要|計画|報告書|答申|決算|予算|条例|規則|要綱|入札|公告|広報|通知|統計|アンケート|調査")
PDF_SPORTS_ROLES = ("listing", "sports_nav", "facility", "event")


# PDFium(pypdfium2)は複数のスレッドから同時に呼ぶとプロセスごと落ちる(愛知・埼玉の試しで『Trace/breakpoint trap』、D-152)ので、PDFiumを使う所は1つずつにする
_PDFIUM_LOCK = threading.RLock()


def _read_pdfium(body: bytes, max_pages: int) -> tuple[str, int]:
    with _PDFIUM_LOCK:
        return _read_pdfium_locked(body, max_pages)


def _read_pdfium_locked(body: bytes, max_pages: int) -> tuple[str, int]:
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(body)
    try:
        n = len(doc)
        parts = []
        for i in range(min(n, max_pages)):
            page = doc[i]
            tp = page.get_textpage()
            parts.append(tp.get_text_range())
            tp.close()
            page.close()
        return "\n".join(parts), n
    finally:
        doc.close()


def _read_pypdf(body: bytes, max_pages: int) -> tuple[str, int]:
    import io

    import pypdf
    reader = pypdf.PdfReader(io.BytesIO(body))
    if reader.is_encrypted:
        raise ValueError("encrypted")
    return "\n".join((pg.extract_text() or "") for pg in reader.pages[:max_pages]), len(reader.pages)


# PDFの読み取り器(D-147)。日本語の自治体PDF 53件で比べた結果、pypdfium2(PDFium)が最も速く、ワードの検出も最も多かった。
# pypdfium2 を先に使い、読めない・文字が取れないときだけ pypdf で読み直す(どちらも無ければ no_reader)。
PDF_READERS = (("pypdfium2", _read_pdfium), ("pypdf", _read_pypdf))


def pdf_text(body: bytes, max_pages: int = 30) -> tuple[str, int, str]:
    """PDFの本文(ページ内の改行は残す)・ページ数・状態(ok / no_text / error / no_reader)。画像だけのPDFは no_text。"""
    available = False
    pages = 0
    for _name, reader in PDF_READERS:
        try:
            raw, n = reader(body, max_pages)
        except ImportError:
            continue
        except Exception:
            available = True
            continue
        available = True
        pages = max(pages, n)
        text = "\n".join(norm_text(l) for l in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n") if norm_text(l))
        if len(text) >= 20:
            return text, pages, "ok"
    if not available:
        return "", 0, "no_reader"
    return "", pages, ("no_text" if pages else "error")


# 画像だけのPDFをOCRで読む(D-149)
OCR_MAX_PAGES = 6
OCR_DPI = 200
_RAPID = {"engine": None, "lock": None}


def _ocr_tesseract(img) -> str:
    import shutil
    import subprocess
    import tempfile
    exe = shutil.which("tesseract")
    if not exe:
        raise ImportError("tesseract")
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/p.png"
        img.save(path)
        out = subprocess.run([exe, path, "stdout", "-l", "jpn", "--psm", "3"], capture_output=True, timeout=180, env={"OMP_THREAD_LIMIT": "1", "PATH": "/usr/bin:/bin:/usr/local/bin"})
        return out.stdout.decode("utf-8", "replace")


def _ocr_rapidocr(img) -> str:
    import threading

    import numpy as np
    from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR
    if _RAPID["engine"] is None:
        _RAPID["lock"] = _RAPID["lock"] or threading.Lock()
        mt = ModelType.MOBILE
        _RAPID["engine"] = RapidOCR(params={"Det.ocr_version": OCRVersion.PPOCRV5, "Det.model_type": mt, "Rec.ocr_version": OCRVersion.PPOCRV5, "Rec.lang_type": LangRec.CH, "Rec.model_type": mt})
    with _RAPID["lock"]:
        r = _RAPID["engine"](np.asarray(img.convert("RGB")))
    return "\n".join(r.txts) if r is not None and r.txts else ""


# OCRエンジン。日本語の自治体PDFのページ画像20ページで比べた(D-149): Tesseract(標準=fast)は速く(約1秒/ページ)、低解像度でも頑健。
# RapidOCR(PP-OCRv5)はきれいな画像で最も正確。両方で読んで合わせる(どちらかが無くても動く)。
OCR_ENGINES = (("tesseract", _ocr_tesseract), ("rapidocr", _ocr_rapidocr))


def ocr_pdf_text(body: bytes, max_pages: int = OCR_MAX_PAGES, dpi: int = OCR_DPI) -> tuple[str, list[str], int]:
    """画像だけのPDFの先頭 max_pages ページを画像にしてOCRで読む。(本文, 使ったエンジン, ページ数)。エンジンが1つも無ければ本文は空、エンジンは空。"""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return "", [], 0
    with _PDFIUM_LOCK:
        doc = pdfium.PdfDocument(body)
        try:
            n = len(doc)
            images = [doc[i].render(scale=dpi / 72).to_pil().convert("L") for i in range(min(n, max_pages))]
        finally:
            doc.close()
    texts: list[str] = []
    used: list[str] = []
    for name, fn in OCR_ENGINES:
        parts, ok = [], False
        for img in images:
            try:
                parts.append(fn(img))
                ok = True
            except Exception:  # エンジンが無い(ImportError)・読み取りに失敗: そのエンジンは飛ばす
                continue
        if ok:
            used.append(name)
            texts.append("\n".join(parts))
    merged = "\n".join(norm_text(l) for t in texts for l in t.replace("\r", "\n").split("\n") if norm_text(l))
    return merged, used, n


def classify_pdf(title: str, link_text: str, url: str) -> str:
    """PDFの種類。計画・議事録・条例などは『その他』にする(施設・イベントの記述ではないため)。それ以外は題名・リンクの文字・URLで分ける。"""
    t = norm_text(f"{title} {link_text}")
    if PDF_OTHER_DOC.search(t) and not EVENT_STRONG.search(t):
        return "other"
    return classify_page(t, url)


PDF_RELATED = re.compile(r"ゴルフ|ゲートボール|ペタンク|マレット|グラウンド|グランド")


def _pdf_priority(text: str, url: str, spec: KeywordSpec) -> int:
    """0=ワード・関連競技(ゴルフなど)を含む、1=施設・一覧・案内など、2=その他、3=計画・議事録・条例・表彰など(読んでも施設・イベントの記述は少ない)。"""
    t = f"{norm_text(text)} {url}"
    if spec.in_text(t) or PDF_RELATED.search(t):
        return 0
    if PDF_OTHER_DOC.search(t) or re.search(r"表彰|受賞|懇話会|名簿|規則|条例", t):
        return 3
    return 1 if PDF_WORTHY.search(t) else 2


def needs_late_retry(res: dict) -> bool:
    """実行の最後にもう一度試す対象か。robots.txt に届かなかった自治体だけ(D-177)。ページを1つも取得していないので、規則(1ホスト1秒・不許可は取得しない)は何も変わらない。"""
    return res.get("outcome") == "fetch_failed" and res.get("failure_class") == "robots_unreachable" and not res.get("late_retried")


def survey_municipality(m: Municipality, result: dict | None, fetcher: Fetcher, spec: KeywordSpec, cfg: SurveyConfig) -> dict:
    started = _now()
    out: dict = {
        "schema_version": SURVEY_SCHEMA,
        "keyword": spec.name,
        "municipality": {"code": m.code, "name": m.name, "prefecture": m.prefecture_name, "scope": m.scope, "official_url": m.url},
        "run": {"route": cfg.route, "crawler_version": __version__, "started_at": started, "finished_at": "", "max_pages": cfg.max_pages, "max_event_pages": cfg.max_event_pages, "seed_depth": cfg.seed_depth, "compact": True},
        "outcome": "", "failure_class": "", "late_retried": cfg.late_retry, "found": False, "pdf_link_found": False, "hit_roles": [], "hit_kinds": [], "seeds": [], "pages": [], "nav_hits": [], "pdf_link_hits": [], "requests": [],
    }
    ctx = _Ctx(fetcher, cfg.pipeline_config())
    try:
        _survey(m, result, ctx, spec, cfg, out)
    finally:
        out["requests"] = ctx.log
        out["robots_skipped"] = ctx.robots_skipped
        out["run"]["finished_at"] = _now()
        out["run"]["request_count"] = len(ctx.log)
        out["found"] = any(p["hit"] for p in out["pages"]) or bool(out["nav_hits"])
        out["pdf_link_found"] = bool(out["pdf_link_hits"])
        out["external_found"] = any(p.get("ext_hit") for p in out["pages"])
        out["hit_roles"] = sorted({p["role"] for p in out["pages"] if p["hit"]})
        out["hit_kinds"] = sorted({p.get("kind", "other") for p in out["pages"] if p["hit"]})
        if cfg.save_text:
            rawp = out.pop("_page_texts", {})
            keep = {p["url"] for p in out["pages"] if p.get("hit") or p.get("ext_hit")}
            out["page_texts"] = [rawp[u] for u in rawp if u in keep]
        if cfg.read_pdf:
            # ワードのあったPDFの本文(文字に起こしたもの)。調査の結果とは別のファイルに保存する(write_survey。D-156)
            raw = out.pop("_pdf_texts", {})
            hit_urls = {p["url"] for p in out["pages"] if p["role"] == "pdf" and p["hit"]}
            out["pdf_texts"] = [raw[u] for u in raw if u in hit_urls]
    return out


# 外部サイトをたどる(D-161)。スポーツ関連のページからリンクされた、協会・指定管理者・団体などのサイトを少しだけ見る。
EXTERNAL_DENY = re.compile(r"google\.|goo\.gl|youtube\.|youtu\.be|facebook\.|twitter\.|x\.com|instagram\.|line\.me|lin\.ee|tiktok\.|amazon\.|rakuten\.|yahoo\.|wikipedia\.|note\.com|ameblo\.|apple\.com|play\.google|adobe\.|microsoft\.|"
                           r"\.go\.jp|\.lg\.jp|pref\.[a-z]+\.jp|city\.[a-z.\-]+\.jp|town\.[a-z.\-]+\.jp|vill\.[a-z.\-]+\.jp|e-gov|mext\.|mlit\.|jpn\.org|reserve|yoyaku|login|rsv", re.I)
EXTERNAL_ORG_TEXT = re.compile(r"協会|連盟|連合|体育|スポーツ|指定管理|財団|公社|クラブ|同好会|サークル|組合|振興|レク|公式サイト|ホームページ|HP")


def external_ok(url: str, text: str, spec: KeywordSpec) -> bool:
    """外部サイトのリンクのうち、たどってよいもの。ワードを含むリンク文言か、協会・指定管理者などを表す文言のもの。SNS・地図・動画・他の自治体や官公庁・予約システムは除く。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    t = norm_text(text)
    if parts.scheme not in ("http", "https") or not host or EXTERNAL_DENY.search(host) or RESERVATION_URL.search(url) or RESERVATION_TEXT.search(t):
        return False
    if NATIONAL_HOST.search(host) or any(d and (host == d or host.endswith("." + d)) for d in spec.external_deny_hosts):
        return False  # 全国組織・保険・電子申請などは、自治体や体育施設の情報ではないので、枠を使わない(D-186)
    return spec.in_text(t) or bool(EXTERNAL_ORG_TEXT.search(t))


EXTERNAL_LINKS_MAX = 80  # 1自治体で記録する外部リンクの数(追加のアクセスは無い)


def record_external_link(out: dict, link, parent: str, role: str, spec: KeywordSpec) -> None:
    """スポーツ関連のページにある外部サイトへのリンクを、取りに行かずに記録する(体育施設サイトの台帳の材料。D-186)。
    たどる条件(external_ok)に当たらないものも残す(取り逃がしの大きさを測るため)。SNS・官公庁・全国組織・予約システムは記録しない。"""
    links = out.setdefault("external_links", [])
    host = (urlsplit(link.url).hostname or "").lower()
    if len(links) >= EXTERNAL_LINKS_MAX or not host or urlsplit(link.url).scheme not in ("http", "https"):
        return
    if EXTERNAL_DENY.search(host) or NATIONAL_HOST.search(host) or RESERVATION_URL.search(link.url) or any(x["url"] == link.url for x in links):
        return
    links.append({"url": link.url, "text": norm_text(link.text)[:60], "parent": parent, "role": role, "followed": external_ok(link.url, link.text, spec)})


def _survey_external(ext_queue: dict, ctx: _Ctx, spec: KeywordSpec, cfg: SurveyConfig, out: dict) -> None:
    """外部サイトのページを、ホストごとにロボットファイルを確認してから、最大 max_external_hosts ホスト・合計 max_external_pages ページ見る。
    各ホストは、リンクされたページと、そこからのワード・施設・イベントらしいリンク1階層まで。結果は role=external のページとして記録し、`hit` は付けず `ext_hit` を付ける
    (従来の『ワードがあった自治体』の数え方を変えないため。一覧には found_via=external として出す)。"""
    fetched = 0
    hosts: dict[str, int] = {}
    for url, (_, _, link_text, parent) in sorted(ext_queue.items(), key=lambda kv: kv[1][:2]):
        host = (urlsplit(url).hostname or "").lower()
        if fetched >= cfg.max_external_pages:
            break
        if host not in hosts and len(hosts) >= cfg.max_external_hosts:
            continue
        if hosts.get(host, 0) >= 6:
            continue
        if host not in hosts:
            hosts[host] = 0
            info = ctx.load_robots(url)
            if info.unreachable:
                continue
        todo = [(url, 0)]
        seen = {url}
        while todo and fetched < cfg.max_external_pages and hosts[host] < 6:
            cur, depth = todo.pop(0)
            res = ctx.get(cur)
            if res.error_class == "budget_exceeded":
                return
            page = {"url": cur, "role": "external", "depth": depth, "via": "external", "status": res.status, "error_class": res.error_class, "hit": False, "parent": parent, "link_text": link_text, "external_host": host}
            if not res.ok or (res.content_type and "html" not in res.content_type.lower()):
                out["pages"].append(page)
                continue
            fetched += 1
            hosts[host] += 1
            links = extract_links(parse_html(decode_bytes(res.body, res.content_type)), res.final_url, base_host(res.final_url))
            title, body = page_text(parse_html(decode_bytes(res.body, res.content_type)))
            fields = _hit_fields(spec, cfg, res.final_url, title, body, links)
            fields["ext_hit"], fields["hit"] = fields["hit"], False
            fields.pop("keys", None)
            page.update(fields)
            out["pages"].append(page)
            if cfg.save_text and page["ext_hit"]:
                out.setdefault("_page_texts", {})[cur] = page_text_record(page, res, cfg.text_rows(res))
            if depth >= 1:
                continue
            for l in links:
                if l.is_pdf or not l.same_site or l.url in seen or RESERVATION_URL.search(l.url):
                    continue
                t = norm_text(l.text)
                if len(t) <= 40 and (spec.in_text(t) or EVENT_LINK.search(t) or FOLLOW_SPORTS.search(t)) and not RESERVATION_TEXT.search(t):
                    seen.add(l.url)
                    todo.append((l.url, depth + 1))


def _hit_fields(spec: KeywordSpec, cfg: SurveyConfig, final_url: str, title: str, body: str, links: list) -> dict:
    """取得したHTMLページのワード判定(ヒットの有無・件数・否定文・抜粋・種類)。"""
    hits_t, hits_b = spec.find(title), spec.find_affirmative(body)
    all_pairs = spec.find_lines(body)
    negated = len(all_pairs) - len(hits_b)
    affirmed = {(l, m.start()) for l, m in hits_b}
    negated_samples = [l[max(0, m.start() - 20): m.end() + 60] for l, m in all_pairs if (l, m.start()) not in affirmed][:2]
    link_hits = [l for l in links if spec.in_text(l.text) and not l.is_pdf and l.region not in ("nav", "header", "footer")]
    fields = dict(title=title[:80], kind=classify_page(title, final_url), text_len=len(body), hit=bool(hits_t or hits_b or link_hits), count=len(hits_b) + len(hits_t), negated=negated, negated_samples=negated_samples,
                  in_title=bool(hits_t), snippets=snippets(spec, body, cfg.snippet_chars, affirmative=True), keys=match_keys(spec, body, affirmative=True), link_hits=[{"text": l.text[:60], "url": l.url} for l in link_hits[:5]])
    if spec.categories and fields["hit"]:  # 区分(D-199)。区分の無いワード(グラウンドゴルフ)には項目を足さない
        fields["categories"] = spec.categories_in([m for _, m in hits_b] + hits_t + [m for l in link_hits for m in spec.find(l.text)])
    return fields


def _fallback_entrances(m: Municipality, result: dict, ctx: _Ctx, cfg: SurveyConfig, out: dict, site_host: str, fresh: bool = False) -> list[dict] | None:
    """入口が見つからない自治体(D-117)の入口: ナビが取れていない・JS描画なら、トップを取得し直し(JS描画はヘッドレス)、大分類を入口にする。
    保存したナビがお知らせばかりで大分類が無い自治体(D-158)は、トップを取り直し、それでも無ければ、サイトマップのページから探す。
    fresh=True は、保存した入口が全部消えていた(404)自治体で、保存したナビを使わずトップから作り直す。取得できないときは None(outcome を設定済み)。"""
    links = [] if fresh else [l for l in result.get("nav_links", []) if l.get("same_site") and not l.get("is_pdf")]
    needs_headless = bool(result.get("site_profile", {}).get("rendering", {}).get("needs_headless"))
    refetched = False
    if fresh or needs_headless or len(links) < 5:
        top = ctx.get(m.url)
        refetched = True
        if top.ok and is_same_site(top.final_url, site_host):
            links = [l.to_dict() for l in extract_links(parse_html(decode_bytes(top.body, top.content_type)), top.final_url, site_host) if l.same_site and not l.is_pdf]
        elif not links:
            out["outcome"], out["failure_class"] = "fetch_failed", f"top_fetch_{top.error_class or 'other'}"
            return None
    seeds = fallback_seeds(links, cfg.max_seeds)
    out["seed_mode"] = "fallback_stale" if fresh else "fallback"
    if not seeds:
        if not refetched:
            top = ctx.get(m.url)
            if top.ok and is_same_site(top.final_url, site_host):
                links = [l.to_dict() for l in extract_links(parse_html(decode_bytes(top.body, top.content_type)), top.final_url, site_host) if l.same_site and not l.is_pdf]
                seeds = fallback_seeds(links, cfg.max_seeds)
                out["seed_mode"] = "fallback_top"
        if not seeds:
            for smap in sitemap_page_urls(result, links, m.url)[:2]:
                sres = ctx.get(smap)
                if sres.ok and is_same_site(sres.final_url, site_host):
                    slinks = [l.to_dict() for l in extract_links(parse_html(decode_bytes(sres.body, sres.content_type)), sres.final_url, site_host) if l.same_site and not l.is_pdf]
                    seeds = fallback_seeds(slinks, cfg.max_seeds)
                    if seeds:
                        out["seed_mode"] = "fallback_sitemap"
                        break
    return seeds


def _survey(m: Municipality, result: dict | None, ctx: _Ctx, spec: KeywordSpec, cfg: SurveyConfig, out: dict) -> None:
    if not m.url or result is None:
        out["outcome"] = "no_url" if not m.url else "no_seed"
        return
    out["nav_hits"] = [{"text": l["text"], "url": l["url"]} for l in result.get("nav_links", []) if spec.in_text(l["text"]) and l.get("same_site")][:20]
    seeds = event_focus_seeds(result, cfg.max_seeds) if cfg.event_focus else seeds_from_result(result, cfg.max_seeds)
    out["seed_mode"] = "normal"
    robots = ctx.load_robots(m.url)
    if robots.unreachable:
        # robots.txt に届かなかった(一時的な不通かもしれない)ので、少し待って1回だけやり直す(D-161)。それでも届かなければ取得しない
        time.sleep(cfg.robots_retry_wait)
        ctx.robots.pop((urlsplit(m.url).hostname or "").lower(), None)
        robots = ctx.load_robots(m.url)
        if robots.unreachable:
            out["outcome"], out["failure_class"] = "fetch_failed", "robots_unreachable"
            # 届かなかった原因(tls・dns・timeout・http_5xx など)。週次レポートで内訳を出す(D-183)
            out["robots_error"] = next((q.get("error_class") or f"http_{q.get('status')}" for q in reversed(ctx.log) if q.get("url", "").endswith("/robots.txt")), "")
            return
        out["robots_retried"] = True
    site_host = base_host(m.url)
    if not seeds:
        seeds = _fallback_entrances(m, result, ctx, cfg, out, site_host)
        if seeds is None:
            return
    out["seeds"] = seeds
    if not seeds:
        out["outcome"] = "no_seed"
        return
    seq = 0
    fetched = 0
    event_pages = 0
    pdf_queue: dict[str, tuple] = {}
    ext_queue: dict[str, tuple] = {}
    stopped = "exhausted"
    queued: set[str] = set()
    for attempt in (0, 1):
        heap: list = []

        def push(url: str, role: str, depth: int, via: str, text: str, maxd: int) -> None:
            nonlocal seq
            seq += 1
            cls, d = _priority(role, depth, text or via, spec, cfg.event_focus)
            heapq.heappush(heap, (cls, d, seq, url, role, depth, via, maxd))

        queued |= {s["url"] for s in seeds}
        for sd in seeds:
            push(sd["url"], sd["role"], 0, "seed", sd.get("text", ""), cfg.seed_depth + (1 if sd["role"] == "broad" or sd.get("source") == "fallback" else 0))
        while heap:
            if fetched >= cfg.max_pages:
                stopped = "max_pages"
                break
            _, _, _, url, role, depth, via, maxd = heapq.heappop(heap)
            if role == "event" and event_pages >= cfg.max_event_pages:
                continue
            res = ctx.get(url)
            if res.error_class == "budget_exceeded":
                stopped = "max_requests"
                break
            page = {"url": url, "role": role, "depth": depth, "via": via, "status": res.status, "error_class": res.error_class, "hit": False}
            if not res.ok or (res.content_type and "html" not in res.content_type.lower()):
                out["pages"].append(page)
                continue
            if not is_same_site(res.final_url, site_host):
                page["error_class"] = "offsite_redirect"
                out["pages"].append(page)
                continue
            fetched += 1
            event_pages += role == "event"
            soup = parse_html(decode_bytes(res.body, res.content_type))
            links = extract_links(soup, res.final_url, site_host)
            title, body = page_text(parse_html(decode_bytes(res.body, res.content_type)))
            page.update(_hit_fields(spec, cfg, res.final_url, title, body, links))
            if cfg.save_text and page["hit"]:
                out.setdefault("_page_texts", {})[url] = page_text_record(page, res, cfg.text_rows(res))
            out["pages"].append(page)
            for l in links:
                if l.is_pdf and spec.in_text(l.text) and len(out["pdf_link_hits"]) < 20:
                    out["pdf_link_hits"].append({"text": l.text[:80], "url": l.url, "page": url})
                if cfg.follow_external and not l.same_site and not l.is_pdf and role in PDF_SPORTS_ROLES and l.region not in ("nav", "header", "footer"):
                    record_external_link(out, l, url, role, spec)
                if cfg.follow_external and not l.same_site and not l.is_pdf and role in PDF_SPORTS_ROLES and l.region not in ("nav", "header", "footer") and l.url not in ext_queue and external_ok(l.url, l.text, spec):
                    ext_queue[l.url] = (0 if spec.in_text(l.text) else 1, len(ext_queue), norm_text(l.text)[:60], url)
                if cfg.read_pdf and l.is_pdf and l.same_site and role in PDF_SPORTS_ROLES and l.region not in ("nav", "header", "footer") and l.url not in pdf_queue and not RESERVATION_URL.search(l.url):
                    pdf_queue[l.url] = (_pdf_priority(l.text, l.url, spec), len(pdf_queue), norm_text(l.text)[:80], url)
            if depth >= maxd:
                continue
            for l in links:
                if not l.same_site or l.is_pdf or l.url in queued or RESERVATION_URL.search(l.url) or l.region in ("footer",):
                    continue
                child = _child_role(role, l.text, spec, cfg.event_focus)
                if child is None:
                    continue
                queued.add(l.url)
                push(l.url, child, depth + 1, norm_text(l.text)[:40], norm_text(l.text), maxd)
        # 保存した入口がすべて消えていた(404など)自治体(33件が該当。D-158): 保存したナビを使わず、トップから入口を作り直して、もう一度たどる
        if attempt == 0 and fetched == 0 and out["seed_mode"] == "normal" and stopped == "exhausted":
            fresh = _fallback_entrances(m, result, ctx, cfg, out, site_host, fresh=True)
            if fresh:
                out["stale_seeds"] = seeds
                seeds = out["seeds"] = fresh
                continue
            if fresh is None:
                return
        break
    _drop_boilerplate(out["pages"], fetched)
    if cfg.follow_external and ext_queue and stopped != "max_requests":
        _survey_external(ext_queue, ctx, spec, cfg, out)
    if cfg.read_pdf and pdf_queue and stopped != "max_requests":
        _read_pdfs(pdf_queue, ctx, spec, cfg, out, site_host)
    # 1ページも読めなかったのに『調査できた』と数えない(33件が該当。D-158)
    out["outcome"] = "surveyed" if fetched else "fetch_failed"
    if not fetched:
        out["failure_class"] = "seeds_unreachable"
    out["stopped"] = stopped
    out["pages_fetched"] = fetched


def _read_pdfs(pdf_queue: dict, ctx: _Ctx, spec: KeywordSpec, cfg: SurveyConfig, out: dict, site_host: str) -> None:
    """スポーツ関連のページから出ていたPDFを、優先順位の高い順に最大 max_pdfs 件読む(D-144)。PDFは保存せず、ワードの前後の短い文だけ記録する。"""
    from urllib.parse import unquote
    n = 0
    for url, (prio, _, link_text, parent) in sorted(pdf_queue.items(), key=lambda kv: kv[1][:2]):
        if n >= cfg.max_pdfs:
            break
        n += 1
        res = ctx.get(url)
        page = {"url": url, "role": "pdf", "depth": 0, "via": "pdf_text", "status": res.status, "error_class": res.error_class, "hit": False, "parent": parent, "link_text": link_text}
        if res.error_class == "budget_exceeded":
            break
        if not res.ok or not is_same_site(res.final_url, site_host):
            out["pages"].append(page)
            continue
        if res.truncated:
            page["error_class"] = "pdf_too_large"
            out["pages"].append(page)
            continue
        text, npages, state = pdf_text(res.body, cfg.pdf_max_pages)
        ocr = False
        if state == "no_text" and cfg.ocr_pdf:
            otext, used, _n = ocr_pdf_text(res.body)
            if used and otext:
                text, state, ocr = otext, "ok", True
                page["ocr_engines"] = used
        page["pdf_pages"], page["pdf_state"] = npages, ("ocr" if ocr else state)
        if state != "ok":
            page["error_class"] = f"pdf_{state}"
            out["pages"].append(page)
            continue
        fname = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        first = next((l for l in text.split("\n") if len(l) >= 4), "")[:60]
        title = link_text or first or fname
        hits_b = spec.find_affirmative(text) if not ocr else [(text[:0], m) for m in spec.find_ocr(text)]  # OCRの文は、否定の判定をしない(文字が崩れるため)
        all_pairs = spec.find_lines(text) if not ocr else hits_b
        affirmed = {(l, m.start()) for l, m in hits_b}
        page.update(title=title[:80], kind=classify_pdf(f"{title} {first}", link_text, url), text_len=len(text), hit=bool(hits_b), count=len(hits_b), negated=len(all_pairs) - len(hits_b),
                    negated_samples=[l[max(0, m.start() - 20): m.end() + 60] for l, m in all_pairs if (l, m.start()) not in affirmed][:2], in_title=bool(spec.in_text(title)),
                    snippets=(snippets(spec, text, cfg.snippet_chars, affirmative=True) if not ocr else _ocr_snippets(spec, text, cfg.snippet_chars)),
                    keys=(match_keys(spec, text, affirmative=True) if not ocr else sorted({m.group(0) for m in spec.find_ocr(text)})[:5]), link_hits=[], ocr=ocr)
        if spec.categories and page["hit"]:  # 区分(D-199)
            page["categories"] = spec.categories_in([m for _, m in hits_b])
        out["pages"].append(page)
        if page["hit"]:
            out.setdefault("_pdf_texts", {})[url] = pdf_text_record(page, text, res.body, link_text, parent, ocr)


PDF_TEXT_MAX_CHARS = 150_000
PAGE_TEXT_MAX_CHARS = 30_000


def page_text_record(page: dict, res, text_fn) -> dict:
    """ワードのあったHTMLページの本文を、後から読み返せる形にする(D-164)。原本のHTMLは保存しない。表は1行ずつ(セルを ' | ' でつなぐ)。"""
    title, text = text_fn
    return {
        "url": page["url"], "final_url": res.final_url, "title": title[:120], "kind": page.get("kind", "other"), "role": page.get("role", ""), "via": page.get("via", ""),
        "found_on": page.get("parent", ""), "external_host": page.get("external_host", ""), "text_len": len(text), "truncated": len(text) > PAGE_TEXT_MAX_CHARS,
        "sha256": hashlib.sha256(res.body).hexdigest(), "fetched_at": _now(), "text": text[:PAGE_TEXT_MAX_CHARS],
    }


def pdf_text_record(page: dict, text: str, body: bytes, link_text: str, parent: str, ocr: bool) -> dict:
    """ワードのあったPDFの本文を、後から読み返せる形にする(D-156)。PDFの原本は保存しない。文字に起こした本文だけ(長すぎるときは先頭から切る)。"""
    return {
        "url": page["url"], "title": page.get("title", ""), "kind": page.get("kind", "other"), "link_text": link_text, "found_on": parent,
        "pdf_pages": page.get("pdf_pages", 0), "ocr": ocr, "ocr_engines": page.get("ocr_engines", []), "text_len": len(text), "truncated": len(text) > PDF_TEXT_MAX_CHARS,
        "sha256": hashlib.sha256(body).hexdigest(), "fetched_at": _now(), "text": text[:PDF_TEXT_MAX_CHARS],
    }


def _drop_boilerplate(pages: list[dict], fetched: int) -> None:
    """多くのページに同じ文脈で出るワード(ナビの見落とし・全ページ共通のバナー)は、ページの内容ではないので数えない。"""
    from collections import Counter
    threshold = max(3, -(-fetched // 5))  # 取得ページの2割(最低3ページ)
    count: Counter = Counter()
    for p in pages:
        for key in set(p.get("keys", []) + [l["url"] for l in p.get("link_hits", [])]):
            count[key] += 1
    for p in pages:
        keys = p.pop("keys", None) or []
        if not p.get("hit") or p.get("in_title"):
            continue
        keys = keys + [l["url"] for l in p.get("link_hits", [])]
        if keys and all(count[k] >= threshold for k in keys):
            p["hit"], p["boilerplate"] = False, True


REQUESTS_DIR = "_requests"


def page_stats(pages: list[dict]) -> dict:
    """取得したページの数の要約(D-182)。レポートが、ワードが無かったページの記録なしで数えられるようにする。"""
    ext = [p for p in pages if p.get("role") == "external"]
    pdf = [p for p in pages if p.get("role") == "pdf"]
    return {"fetched": len(pages), "pdf_pages": len(pdf), "ocr_pages": sum(1 for p in pdf if p.get("ocr")), "external_pages": len(ext),
            "external_hosts": sorted({p.get("external_host", "") for p in ext if p.get("external_host")})}


def stats_of(s: dict) -> dict:
    """調査の結果から page_stats を得る。新しい形式なら書いてある要約、古い形式(全ページの記録つき)なら数え直す。"""
    return s["page_stats"] if "page_stats" in s else page_stats(s.get("pages", []))
# 実行のたびに必ず変わる項目(D-179)。リポジトリに入れるファイルからは外し、変わったかどうかの比べからも除く
VOLATILE_RUN_KEYS = ("started_at", "finished_at", "request_count", "crawler_version", "headless")


def write_survey(root: Path, survey: dict, prefecture_code: str) -> Path:
    base = Path(root) / survey["keyword"] / survey["run"]["route"]
    path = base / prefecture_code / f"{survey['municipality']['code']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {k: v for k, v in survey.items() if k not in ("pdf_texts", "page_texts", "requests")}
    all_pages = survey.get("pages", [])
    if "page_stats" not in survey:
        # ワードが無かったページの記録(取得したページの大半。内容が毎週のように変わる)は、リポジトリに入れない(D-182)。
        # 入れるのは、ワードがあったページと、数の要約(page_stats)だけ。全ページの記録は実行のartifactにだけ残す
        body["pages"] = [p for p in all_pages if p.get("hit") or p.get("ext_hit")]
        body["page_stats"] = page_stats(all_pages)
    path.write_text(json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    if "requests" in survey:
        # リクエストの記録(時刻・所要時間つき)は毎回変わり、結果の約4割を占める。リポジトリには入れず(.gitignore)、実行のartifactにだけ残す(D-179)。
        # 取得ルールの遵守の計測(compliance)は、この記録から実行ごとに集計して data/summary/compliance/ に残す
        rpath = base / REQUESTS_DIR / prefecture_code / f"{survey['municipality']['code']}.json"
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rec = {"municipality": survey["municipality"], "robots_skipped": survey.get("robots_skipped", 0), "run": survey["run"], "requests": survey["requests"],
               "pages_all": [p for p in all_pages if not (p.get("hit") or p.get("ext_hit"))]}
        rpath.write_text(json.dumps(rec, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    if "pdf_texts" in survey:
        # ワードのあったPDFの本文は、別のファイル(<route>/_pdftext/<県>/<自治体>.json)に保存する。毎回上書きするので、無くなったPDFは消える
        tpath = base / PDF_TEXT_DIR / prefecture_code / f"{survey['municipality']['code']}.json"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        rec = {"municipality": survey["municipality"], "keyword": survey["keyword"], "route": survey["run"]["route"], "surveyed_at": survey["run"]["finished_at"], "pdfs": survey["pdf_texts"]}
        tpath.write_text(json.dumps(rec, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    if "page_texts" in survey:
        # ワードがあったHTMLページの本文は、別のファイル(<route>/_pagetext/<県>/<自治体>.json)に保存する(D-164)。毎回上書きする
        tpath = base / PAGE_TEXT_DIR / prefecture_code / f"{survey['municipality']['code']}.json"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        rec = {"municipality": survey["municipality"], "keyword": survey["keyword"], "route": survey["run"]["route"], "surveyed_at": survey["run"]["finished_at"], "pages": survey["page_texts"]}
        tpath.write_text(json.dumps(rec, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    return path


PDF_TEXT_DIR = "_pdftext"
PAGE_TEXT_DIR = "_pagetext"


def stable_view(path: Path, obj):
    """実行のたびに必ず変わる項目(時刻・所要時間など)を除いた、比べるための見かけ(D-179)。"""
    if not isinstance(obj, dict):
        return obj
    kind = path.parent.parent.name  # <route>/<_pdftext|_pagetext|県コード>/<県>/<自治体>.json
    view = dict(obj)
    if kind in (PDF_TEXT_DIR, PAGE_TEXT_DIR):
        view.pop("surveyed_at", None)
        for key in ("pdfs", "pages"):
            if key in view:
                view[key] = [{k: v for k, v in p.items() if k != "fetched_at"} for p in view[key]]
        return view
    view.pop("requests", None)
    if isinstance(view.get("run"), dict):
        view["run"] = {k: v for k, v in view["run"].items() if k not in VOLATILE_RUN_KEYS}
    if "pages" in view:
        # 古い形式(全ページの記録つき)と新しい形式(ワードがあったページと要約だけ)を同じ見かけにそろえる。ページの本文の長さ(サイドバーの新着などで毎週変わる)は比べない(D-182)
        if "page_stats" not in view:
            view["page_stats"] = page_stats(view["pages"])
        view["pages"] = [{k: v for k, v in p.items() if k != "text_len"} for p in view["pages"] if p.get("hit") or p.get("ext_hit")]
    return view


def merge_survey_tree(src: Path, dst: Path) -> dict:
    """実行結果の木(src)を data/survey(dst)に重ねる。内容が(時刻などを除いて)変わっていないファイルは上書きしない。
    毎週すべてのファイルが書き換わってリポジトリが太るのを防ぐ(D-179)。リクエストの記録(_requests)は入れない。"""
    import shutil
    src, dst = Path(src), Path(dst)
    n = {"copied": 0, "unchanged": 0, "new": 0, "skipped_requests": 0}
    for f in sorted(p for p in src.rglob("*") if p.is_file()):
        rel = f.relative_to(src)
        if REQUESTS_DIR in rel.parts:
            n["skipped_requests"] += 1
            continue
        target = dst / rel
        if target.exists() and f.suffix == ".json":
            try:
                if stable_view(f, json.loads(f.read_text(encoding="utf-8"))) == stable_view(target, json.loads(target.read_text(encoding="utf-8"))):
                    n["unchanged"] += 1
                    continue
            except (OSError, ValueError):
                pass
        n["new" if not target.exists() else "copied"] += 1
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, target)
    return n


def merge_compliance(parts: list[dict]) -> dict:
    """compliance() の結果(route・シャードごと)を足し合わせる。"""
    out = {"requests": 0, "timed_pairs": 0, "interval_violations": 0, "worst_gap": None, "reservation_fetched": 0, "robots_skipped": 0, "untimed_requests": 0}
    for c in parts:
        for k in ("requests", "timed_pairs", "interval_violations", "reservation_fetched", "robots_skipped", "untimed_requests"):
            out[k] += c.get(k, 0)
        w = c.get("worst_gap")
        if w and (out["worst_gap"] is None or w[0] < out["worst_gap"][0]):
            out["worst_gap"] = w
    return out


def load_page_texts(root: Path, keyword: str, route: str) -> list[dict]:
    """ワードがあったHTMLページの本文(1自治体1件)を読む。"""
    base = Path(root) / keyword / route / PAGE_TEXT_DIR
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/*.json"))]


def page_text_index(recs: list[dict]) -> list[dict]:
    """HTMLページの本文の一覧(本文は含めない)。1ページ=1行。"""
    rows = []
    for r in recs:
        m = r["municipality"]
        for p in r["pages"]:
            rows.append({"prefecture": m["prefecture"], "municipality_code": m["code"], "municipality_name": m["name"], "page_url": p["url"], "title": p["title"], "kind": p["kind"], "found_via": p["role"], "external_host": p["external_host"],
                         "text_len": p["text_len"], "truncated": "1" if p["truncated"] else "", "sha256": p["sha256"], "fetched_at": p["fetched_at"],
                         "text_file": f"data/survey/{r['keyword']}/{r['route']}/{PAGE_TEXT_DIR}/{m['code'][:2]}/{m['code']}.json"})
    return rows


def load_pdf_texts(root: Path, keyword: str, route: str) -> list[dict]:
    """ワードのあったPDFの本文(1自治体1件)を読む。"""
    base = Path(root) / keyword / route / PDF_TEXT_DIR
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/*.json"))]


def pdf_text_index(recs: list[dict]) -> list[dict]:
    """PDFの本文の一覧(本文は含めない)。1PDF=1行。"""
    rows = []
    for r in recs:
        m = r["municipality"]
        for p in r["pdfs"]:
            rows.append({"prefecture": m["prefecture"], "municipality_code": m["code"], "municipality_name": m["name"], "pdf_url": p["url"], "title": p["title"], "kind": p["kind"], "found_on": p["found_on"],
                         "pdf_pages": p["pdf_pages"], "ocr": "1" if p["ocr"] else "", "text_len": p["text_len"], "truncated": "1" if p["truncated"] else "", "sha256": p["sha256"], "fetched_at": p["fetched_at"],
                         "text_file": f"data/survey/{r['keyword']}/{r['route']}/{PDF_TEXT_DIR}/{m['code'][:2]}/{m['code']}.json"})
    return rows


def load_surveys(root: Path, keyword: str, route: str) -> list[dict]:
    base = Path(root) / keyword / route
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/*.json"))]


EXPORT_COLUMNS = ["prefecture", "municipality_code", "municipality_name", "page_kind", "page_title", "page_url", "matched_text", "match_count", "in_title", "found_via", "via_link_text", "site_url", "survey_route", "surveyed_at"]
KIND_LABEL = {"facility": "場所(施設)", "event": "イベント", "organization": "団体・クラブ", "other": "その他"}


def export_rows(s: dict) -> list[dict]:
    """ワードのあったページ1件を1行にする(場所・イベント・その他への振り分けは page_kind)。ワードのあったページが無くても、PDFのリンク文言にあれば1行ずつ出す(page_kind=other)。"""
    m = s["municipality"]
    rows = []
    for p in s["pages"]:
        if not (p.get("hit") or p.get("ext_hit")):
            continue
        matched = " / ".join((p.get("snippets") or []) + [l["text"] for l in p.get("link_hits", [])][:2])
        rows.append({
            "prefecture": m["prefecture"], "municipality_code": m["code"], "municipality_name": m["name"], "page_kind": p.get("kind", "other"),
            "page_title": p.get("title", ""), "page_url": p["url"], "matched_text": matched, "match_count": p.get("count", 0), "in_title": "1" if p.get("in_title") else "",
            "found_via": p.get("role", ""), "via_link_text": p.get("via", ""), "site_url": m["official_url"], "survey_route": s["run"]["route"], "surveyed_at": s["run"]["finished_at"],
            **({"category": "|".join(p["categories"])} if p.get("categories") else {}),  # 区分のあるワードだけ(D-199)。グラウンドゴルフのCSVは変わらない
        })
    if not rows:
        for l in s.get("pdf_link_hits", []):
            rows.append({
                "prefecture": m["prefecture"], "municipality_code": m["code"], "municipality_name": m["name"], "page_kind": "other", "page_title": "(PDFのリンク)",
                "page_url": l["url"], "matched_text": l["text"], "match_count": 1, "in_title": "", "found_via": "pdf_link", "via_link_text": l.get("page", ""),
                "site_url": m["official_url"], "survey_route": s["run"]["route"], "surveyed_at": s["run"]["finished_at"],
            })
    return rows


def survey_rows(surveys: list[dict]) -> list[dict]:
    rows = []
    for s in surveys:
        hits = [p for p in s["pages"] if p["hit"]]
        first = hits[0] if hits else None
        rows.append({
            "municipality_code": s["municipality"]["code"], "municipality_name": s["municipality"]["name"], "prefecture": s["municipality"]["prefecture"],
            "outcome": s["outcome"], "found": s["found"], "pdf_link_found": s.get("pdf_link_found", bool(s["pdf_link_hits"])), "hit_pages": len(hits),
            "hit_kinds": "|".join(s.get("hit_kinds", [])), "hit_roles": "|".join(s["hit_roles"]),
            "pages_fetched": s.get("pages_fetched", 0), "stopped": s.get("stopped", ""), "nav_hits": len(s["nav_hits"]), "pdf_link_hits": len(s["pdf_link_hits"]),
            "first_hit_url": first["url"] if first else (s["nav_hits"][0]["url"] if s["nav_hits"] else ""),
            "first_hit_role": first["role"] if first else "", "first_hit_kind": first.get("kind", "") if first else "", "first_hit_title": first.get("title", "") if first else "",
            "first_hit_snippet": (first.get("snippets") or [""])[0] if first else "",
        })
    return rows


def compliance(surveys: list[dict], min_gap: float = 0.95) -> dict:
    """取得ルールの遵守の計測(D-158): 同じホストへの連続するリクエストの間隔が1秒未満(許容 min_gap 未満)の回数、予約・ログインらしいURLを取得した回数、
    robots.txt の不許可で取得せず飛ばした回数。ヘッドレスブラウザの取得は時刻が無いので計測外。"""
    from urllib.parse import urlsplit
    pairs = fast = reservation = skipped = untimed = total = 0
    worst = None
    for s in surveys:
        skipped += s.get("robots_skipped", 0)
        by_host: dict[str, list[float]] = {}
        for r in s.get("requests", []):
            total += 1
            if RESERVATION_URL.search(r.get("url", "")):
                reservation += 1
            t = r.get("t", 0)
            if not t:
                untimed += 1
                continue
            by_host.setdefault((urlsplit(r["url"]).hostname or "").lower(), []).append(t)
        for host, ts in by_host.items():
            ts.sort()
            for a, b in zip(ts, ts[1:]):
                pairs += 1
                if b - a < min_gap:
                    fast += 1
                    if worst is None or b - a < worst[0]:
                        worst = (round(b - a, 2), s["municipality"]["code"], host)
    return {"requests": total, "timed_pairs": pairs, "interval_violations": fast, "worst_gap": worst, "reservation_fetched": reservation, "robots_skipped": skipped, "untimed_requests": untimed}


def summary_markdown(rows: list[dict], keyword: str) -> str:
    n = len(rows)
    surveyed = [r for r in rows if r["outcome"] == "surveyed"]
    found = [r for r in rows if r["found"]]
    from collections import Counter
    kinds = Counter(k for r in found for k in r.get("hit_kinds", "").split("|") if k)
    pdf_only = [r for r in rows if r["pdf_link_found"] and not r["found"]]
    outcomes = Counter(r["outcome"] for r in rows)
    lines = [f"# ワード調査サマリ (keyword: {keyword})", "", f"- 対象: {n}自治体", f"- 調査できた: {len(surveyed)}", f"- ワードがあった: {len(found)} ({(len(found) / n if n else 0):.1%})",
             "- ワードのあったページの種類(自治体数、題名で判断): " + "、".join(f"{k} {v}" for k, v in sorted(kinds.items())),
             f"- 本文・題名・リンクには無く、PDFのリンク文言だけにあった: {len(pdf_only)}",
             "- 平均取得ページ数: " + (f"{sum(r['pages_fetched'] for r in surveyed) / len(surveyed):.1f}" if surveyed else "-"),
             "- 上限(max_pages)に達した: " + str(sum(1 for r in surveyed if r["stopped"] == "max_pages")), "", "## outcome別", ""]
    lines += [f"- {k}: {v}" for k, v in sorted(outcomes.items())]
    return "\n".join(lines) + "\n"
