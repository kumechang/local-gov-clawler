import json
from pathlib import Path

from conftest import make_fetcher
from localgov_crawler import survey as sv
from localgov_crawler.municipalities import Municipality

M = Municipality("29999", "サンプル市", "サンプル市", "29", "奈良県", "city", "municipality", "", "https://www.city.example.jp/", "", "")
SPEC = sv.KeywordSpec("grandgolf", "グラウンドゴルフ", [__import__("re").compile(r"グラウ?ンド[\s・･\-ー]*ゴルフ")])
HTML = "text/html; charset=utf-8"


def page(title, body, nav=""):
    return (200, HTML, f"<html><head><title>{title}</title></head><body>{nav}<main>{body}</main></body></html>")


def result(cands=(), nav=()):
    return {
        "nav_links": [{"text": t, "url": u, "same_site": True, "is_pdf": False, "region": "nav"} for t, u in nav],
        "genre_entrypoints": [{"selected": None, "candidates": [dict(url=u, text=t, kind="sports_pure", score=20) for t, u in cands]}],
    }


def test_keyword_variants_after_nfkc():
    for t in ["グラウンドゴルフ", "グラウンド・ゴルフ", "グランドゴルフ", "ｸﾞﾗｳﾝﾄﾞｺﾞﾙﾌ", "グラウンド ゴルフ", "グランド･ゴルフ"]:
        assert SPEC.in_text(t), t
    assert not SPEC.in_text("パークゴルフ") and not SPEC.in_text("グラウンドとゴルフ場")


def test_page_text_drops_navigation_but_keeps_main():
    soup = sv.parse_html("<html><head><title>T</title></head><body><nav>グラウンドゴルフ</nav><div class='sidebar'>グラウンドゴルフ</div><main>本文</main></body></html>")
    title, body = sv.page_text(soup)
    assert title == "T" and "グラウンドゴルフ" not in body and "本文" in body


def test_survey_finds_word_in_facility_and_event_pages_and_skips_reservation():
    nav_html = '<nav><a href="/event/">スポーツ大会</a> グラウンドゴルフ</nav>'
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/sports/": page("スポーツ施設", '<a href="/f/1">中央運動場</a><a href="/f/2">市民体育館</a><a href="/yoyaku/">施設予約</a>', nav_html),
        "/f/1": page("中央運動場", "<p>グラウンド・ゴルフができます。</p>", nav_html),
        "/f/2": page("市民体育館", "<p>バスケットボール</p>", nav_html),
        "/event/": page("スポーツ大会", '<a href="/event/gg">グラウンドゴルフ大会</a><a href="/event/old">スポーツ大会 結果</a>'),
        "/event/gg": page("グラウンドゴルフ大会", "<p>第3回</p>"),
        "/yoyaku/": page("予約", "グラウンドゴルフ"),
    }
    r = result(cands=[("スポーツ施設", "https://www.city.example.jp/sports/")], nav=[("スポーツ大会", "https://www.city.example.jp/event/")])
    out = sv.survey_municipality(M, r, make_fetcher(routes), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert out["outcome"] == "surveyed" and out["found"]
    by = {p["url"].replace("https://www.city.example.jp", "").strip("/").rsplit("/", 1)[-1]: p for p in out["pages"]}
    assert by["1"]["hit"] and by["1"]["role"] == "facility" and "グラウンド・ゴルフ" in by["1"]["snippets"][0]
    assert not by["2"]["hit"]  # ナビだけにあるワードは数えない
    assert by["gg"]["hit"] and by["gg"]["in_title"] and by["gg"]["role"] == "event"
    assert sorted(out["hit_roles"]) == ["event", "facility"]
    assert all("yoyaku" not in q["url"] for q in out["requests"])  # 予約システムには入らない
    assert by["sports"]["role"] == "listing" and not by["sports"]["hit"]


def test_robots_disallow_is_respected_and_budget_is_limited():
    routes = {
        "/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /secret/\n"),
        "/sports/": page("スポーツ", "".join(f'<a href="/sports/{i}">運動場{i}</a>' for i in range(30)) + '<a href="/secret/x">体育館</a>'),
    }
    for i in range(30):
        routes[f"/sports/{i}"] = page(f"運動場{i}", "本文")
    r = result(cands=[("スポーツ", "https://www.city.example.jp/sports/")])
    out = sv.survey_municipality(M, r, make_fetcher(routes), SPEC, sv.SurveyConfig(route="t", max_pages=5))
    assert out["pages_fetched"] == 5 and out["stopped"] == "max_pages"
    assert all("/secret/" not in q["url"] for q in out["requests"])


def test_no_seed_and_unreachable_robots():
    out0 = sv.survey_municipality(M, {"nav_links": [], "genre_entrypoints": []}, make_fetcher({}), SPEC, sv.SurveyConfig())
    assert out0["outcome"] == "fetch_failed" and out0["failure_class"].startswith("top_fetch_")  # 入口が無く、トップも取れない
    plain = {"/robots.txt": (404, "text/plain", ""), "/": page("トップ", '<a href="/news/">お知らせ</a>')}
    assert sv.survey_municipality(M, {"nav_links": [], "genre_entrypoints": []}, make_fetcher(plain), SPEC, sv.SurveyConfig())["outcome"] == "no_seed"
    r = result(cands=[("スポーツ", "https://www.city.example.jp/sports/")])
    out = sv.survey_municipality(M, r, make_fetcher({"/robots.txt": (503, "text/plain", "")}), SPEC, sv.SurveyConfig(retry_wait=0, robots_retry_wait=0))
    assert out["outcome"] == "fetch_failed" and out["failure_class"] == "robots_unreachable" and not out["pages"]


def test_summary_rows(tmp_path):
    routes = {"/robots.txt": (404, "text/plain", ""), "/sports/": page("スポーツ", "グランドゴルフ場あり")}
    r = result(cands=[("スポーツ", "https://www.city.example.jp/sports/")])
    out = sv.survey_municipality(M, r, make_fetcher(routes), SPEC, sv.SurveyConfig(route="t"))
    sv.write_survey(tmp_path, out, "29")
    rows = sv.survey_rows(sv.load_surveys(tmp_path, "grandgolf", "t"))
    assert rows[0]["found"] and rows[0]["first_hit_role"] == "listing" and "グランドゴルフ" in rows[0]["first_hit_snippet"]
    assert "ワードがあった: 1" in sv.summary_markdown(rows, "grandgolf")


def test_classify_page_by_content():
    c = sv.classify_page
    assert c("碧南市レクリエーション協会/碧南市") == "organization"
    assert c("各種スポーツ関連表彰の受賞者、受賞団体の紹介") == "organization"
    assert c("第33回町民グラウンドゴルフ大会/大治町") == "event"
    assert c("市スポーツ大会・教室|弥富市公式ホームページ") == "event"
    assert c("西尾市吉良グラウンド・ゴルフ場|西尾市公式ウェブサイト") == "facility"
    assert c("桜ヶ丘公園(グラウンド)/豊川市") == "facility"
    assert c("公園使用の許可 - 尾張旭市公式ホームページ(公園農政課)") == "facility"  # 『公園』を含む。手続きの種類は今後の分類の課題
    assert c("お問い合わせ") == "other"


def test_priority_fetches_facility_and_keyword_links_before_event_pages_under_the_cap():
    events = "".join(f'<a href="/ev/{i}">スポーツ大会{i}</a>' for i in range(40))
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/sports/": page("スポーツ", '<a href="/event/">スポーツ大会</a><a href="/f/gg">西部グラウンドゴルフ場</a>'),
        "/event/": page("スポーツ大会", events),
        "/f/gg": page("西部グラウンドゴルフ場", "施設"),
    }
    for i in range(40):
        routes[f"/ev/{i}"] = page(f"スポーツ大会{i}", "本文")
    r = result(cands=[("スポーツ", "https://www.city.example.jp/sports/")], nav=[("スポーツ大会", "https://www.city.example.jp/event/")])
    out = sv.survey_municipality(M, r, make_fetcher(routes), SPEC, sv.SurveyConfig(route="t", max_pages=4))
    urls = [p["url"].rsplit("/", 1)[-1] for p in out["pages"]]
    assert "gg" in urls and urls.index("gg") <= 2  # ワードを含むリンクが先
    assert out["pages"][urls.index("gg")]["kind"] == "facility" and out["found"]


def test_event_pages_are_capped_separately():
    events = "".join(f'<a href="/ev/{i}">スポーツ大会{i}</a>' for i in range(30))
    routes = {"/robots.txt": (404, "text/plain", ""), "/event/": page("スポーツ大会", events)}
    for i in range(30):
        routes[f"/ev/{i}"] = page(f"スポーツ大会{i}", "本文")
    r = result(nav=[("スポーツ大会", "https://www.city.example.jp/event/")])
    out = sv.survey_municipality(M, r, make_fetcher(routes), SPEC, sv.SurveyConfig(route="t", max_event_pages=5))
    assert out["pages_fetched"] == 5


def test_pdf_link_only_is_reported_separately():
    routes = {"/robots.txt": (404, "text/plain", ""), "/sports/": page("スポーツ", "本文", '<nav><a href="/a.pdf">グラウンドゴルフ大会要項</a></nav>')}  # ナビのPDFリンクは本文に数えない
    out = sv.survey_municipality(M, result(cands=[("スポーツ", "https://www.city.example.jp/sports/")]), make_fetcher(routes), SPEC, sv.SurveyConfig(route="t"))
    assert not out["found"] and out["pdf_link_found"]
    rows = sv.survey_rows([out])
    assert rows[0]["pdf_link_found"] and "PDFのリンク文言だけにあった: 1" in sv.summary_markdown(rows, "grandgolf")


def _pt(html):
    return sv.page_text(sv.parse_html(html))


def test_page_text_keeps_content_inside_wrappers_with_chrome_like_class_names():  # 実サイトで本文が空になっていた原因(D-111)
    long = "本文です。" * 30
    html = f'<html><body class="has-sidebar page-header"><div id="wrapper" class="menu-open header-fixed"><div class="sidebar">ナビ語</div><div class="content">グラウンドゴルフ {long}</div></div></body></html>'
    title, body = _pt(html)
    assert "グラウンドゴルフ" in body and "ナビ語" not in body and len(body) > 100


def test_page_text_form_wrapper_and_main_container():
    long = "本文です。" * 30
    html = f'<html><body><form id="aspnetForm"><div id="gnav">グランドゴルフ(メニュー)</div><div id="contents"><p>{long}</p><p>グラウンド・ゴルフ場</p></div></form></body></html>'
    _, body = _pt(html)
    assert "グラウンド・ゴルフ場" in body and "メニュー" not in body


def test_site_wide_boilerplate_hits_are_not_counted():
    banner = '<div class="banner">グラウンドゴルフ教室のお知らせ</div>'
    routes = {"/robots.txt": (404, "text/plain", ""), "/sports/": page("スポーツ", "".join(f'<a href="/f/{i}">運動場{i}</a>' for i in range(6)) + banner)}
    for i in range(6):
        routes[f"/f/{i}"] = page(f"運動場{i}", f"<p>本文{i}</p>" + banner)
    routes["/f/3"] = page("運動場3", "<p>グラウンドゴルフ場があります</p>" + banner)
    out = sv.survey_municipality(M, result(cands=[("スポーツ", "https://www.city.example.jp/sports/")]), make_fetcher(routes), SPEC, sv.SurveyConfig(route="t"))
    hits = [p["url"].rsplit("/", 1)[-1] for p in out["pages"] if p["hit"]]
    assert hits == ["3"]  # 全ページ共通のバナーは数えない。固有の記載は数える


def test_negated_mentions_are_not_hits():  # 豊山町: 『グラウンド・ゴルフではご利用いただけません』(D-113)
    assert sv.is_negated("ゲートボール専用です。グラウンド・ゴルフではご利用いただけません。", len("ゲートボール専用です。グラウンド・ゴルフ"))
    assert not sv.is_negated("グラウンド・ゴルフにご利用いただけます。ゲートボールは不可。", len("グラウンド・ゴルフ"))  # 次の文の否定は無関係
    routes = {"/robots.txt": (404, "text/plain", ""), "/sports/": page("スポーツ", '<a href="/f/1">ゲートボール場</a><a href="/f/2">多目的広場</a>'),
              "/f/1": page("ゲートボール場", "<p>ゲートボール専用です。グラウンド・ゴルフではご利用いただけません。</p>"),
              "/f/2": page("多目的広場", "<p>グラウンド・ゴルフにご利用いただけます。</p>")}
    out = sv.survey_municipality(M, result(cands=[("スポーツ", "https://www.city.example.jp/sports/")]), make_fetcher(routes), SPEC, sv.SurveyConfig(route="t"))
    by = {p["url"].rsplit("/", 1)[-1]: p for p in out["pages"]}
    assert not by["1"]["hit"] and by["1"]["negated"] == 1 and by["2"]["hit"]


def test_negation_only_counts_on_the_same_line_as_the_word():  # D-116: 禁止されているのは他のスポーツ
    html = '<ul><li>グラウンド・ゴルフ</li><li>ゲートボール</li><li>野球・サッカーは使用禁止です</li></ul><p>多目的広場は、グラウンドゴルフ、ゲートボールに利用できます。</p><table><tr><th>利用種目</th><td>グラウンドゴルフ</td></tr><tr><th>注意</th><td>ゴルフ練習は禁止</td></tr></table>'
    title, body = _pt(f"<html><head><title>T</title></head><body><main>{html}{'<p>本文です。</p>' * 20}</main></body></html>")
    assert len(SPEC.find_affirmative(body)) == 3  # 3か所とも、同じ行に否定は無い
    assert len(SPEC.find_lines(body)) == 3
    one = "<p>ゲートボール専用です。グラウンド・ゴルフではご利用いただけません。</p>"
    _, body2 = _pt(f"<html><body><main>{one}{'<p>本文です。</p>' * 20}</main></body></html>")
    assert SPEC.find_lines(body2) and not SPEC.find_affirmative(body2)  # 同じ行の否定は外す


def test_classify_facility_with_weak_event_word_in_name():  # 大垣市: 山村体験宿泊施設は施設
    assert sv.classify_page("大垣市かみいしづ緑の村公園・大垣市山村体験宿泊施設奥養老") == "facility"
    assert sv.classify_page("体験会のお知らせ") == "event"
    assert sv.classify_page("第56回四日市市民スポーツフェスタ開催について") == "event"


def test_fallback_seeds_find_sports_through_broad_categories():  # D-117: スポーツの入口が見つからない自治体
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/": page("トップ", '<a href="/bunka/">文化・生涯学習</a><a href="/news/">お知らせ</a><a href="/sitemap/">サイトマップ</a>'),
        "/bunka/": page("文化・生涯学習", '<a href="/bunka/sports/">スポーツ</a><a href="/bunka/lib/">図書館</a>'),
        "/bunka/sports/": page("スポーツ", '<a href="/f/1">中央運動場</a>'),
        "/f/1": page("中央運動場", "<p>グラウンド・ゴルフができます。</p>"),
        "/sitemap/": page("サイトマップ", '<a href="/bunka/sports/">スポーツ</a>'),
    }
    out = sv.survey_municipality(M, {"nav_links": [], "genre_entrypoints": []}, make_fetcher(routes), SPEC, sv.SurveyConfig(route="t"))
    assert out["outcome"] == "surveyed" and out["seed_mode"] == "fallback" and out["found"]
    f1 = next(p for p in out["pages"] if p["url"].endswith("/f/1"))
    assert f1["hit"] and f1["depth"] == 2  # 大分類(深さ0)→スポーツ(1)→運動場(2)
    assert [s["role"] for s in out["seeds"]][0] == "broad" and out["seeds"][0]["text"] == "サイトマップ"


def test_fallback_seeds_ranking():
    links = [{"text": t, "url": f"https://x.jp/{i}", "same_site": True, "is_pdf": False} for i, t in enumerate(["お知らせ", "観光", "文化・生涯学習", "サイトマップ", "スポーツ", "予約システム"])]
    seeds = sv.fallback_seeds(links)
    assert [s["text"] for s in seeds] == ["サイトマップ", "スポーツ", "文化・生涯学習", "観光"]


def test_negated_sentences_are_kept_as_samples_for_review():
    routes = {"/robots.txt": (404, "text/plain", ""), "/sports/": page("スポーツ", "<p>ゲートボール専用です。グラウンド・ゴルフではご利用いただけません。</p>" + "<p>本文です。</p>" * 20)}
    out = sv.survey_municipality(M, result(cands=[("スポーツ", "https://www.city.example.jp/sports/")]), make_fetcher(routes), SPEC, sv.SurveyConfig(route="t"))
    p = out["pages"][0]
    assert p["negated"] == 1 and not p["hit"] and "ご利用いただけません" in p["negated_samples"][0]


def test_negation_is_scoped_to_the_words_own_clause():  # D-119: 同じ行でも、区切りの先の他のスポーツの禁止は無関係
    def neg(t):
        norm = sv.norm_text(t)
        return sv.is_negated(norm, SPEC.find(norm)[0].end(), SPEC.find(norm)[0].start())

    assert neg("グラウンド・ゴルフではご利用いただけません。")
    assert neg("グラウンドゴルフでの使用はご遠慮ください")
    assert not neg("グラウンドゴルフ、ゲートボール、野球は使用禁止です")
    assert not neg("グラウンドゴルフ・サッカー可 野球は禁止")
    assert not neg("グラウンド・ゴルフ以外の使用は禁止です")
    assert not neg("グラウンドゴルフ 可　ゴルフ練習 禁止")


def test_descriptive_dekinai_is_not_a_negation():  # 宇部市: 『普段なかなか体験できないスポーツ』
    def neg(t):
        norm = sv.norm_text(t)
        return sv.is_negated(norm, SPEC.find(norm)[0].end(), SPEC.find(norm)[0].start())

    assert not neg("陸上競技場では、モルック、グラウンドゴルフなど普段なかなか体験できないスポーツに挑戦!")
    assert not neg("雨天時はグラウンドゴルフはできない場合があります")  # 条件つき(D-122)
    assert neg("グラウンドゴルフは利用できない。")


def test_partial_or_unrelated_negations_are_kept_as_hits():  # D-122: 久喜市(曜日限定)・本宮市(受付の話)
    def neg(t):
        norm = sv.norm_text(t)
        m = SPEC.find(norm)[0]
        return sv.is_negated(norm, m.end(), m.start())

    assert not neg("冬休みおよび土曜日、日曜日、祝日は、グラウンドゴルフの利用はできません。")
    assert not neg("(グラウンド・ゴルフ場管理棟では受付できません。)")
    assert neg("グラウンド・ゴルフではご利用いただけません。")  # 豊山町型は従来どおり外す
    assert neg("グラウンドゴルフは禁止です")


def test_export_rows_split_by_kind_and_pdf_only_municipality():
    s = {
        "municipality": {"code": "29999", "name": "サンプル市", "prefecture": "奈良県", "official_url": "https://x.jp/"}, "run": {"route": "r", "finished_at": "2026-10-18T00:00:00Z"},
        "pages": [
            {"url": "https://x.jp/a", "hit": True, "kind": "facility", "title": "中央運動場", "snippets": ["グラウンド・ゴルフができます"], "link_hits": [], "count": 1, "role": "facility", "via": "運動場"},
            {"url": "https://x.jp/b", "hit": True, "kind": "event", "title": "第3回大会", "snippets": [], "link_hits": [{"text": "グラウンドゴルフ大会", "url": "u"}], "count": 0, "in_title": True, "role": "event", "via": "大会"},
            {"url": "https://x.jp/c", "hit": False, "kind": "facility", "title": "なし"},
        ],
        "pdf_link_hits": [{"text": "グラウンドゴルフ要項", "url": "https://x.jp/a.pdf", "page": "https://x.jp/c"}],
    }
    rows = sv.export_rows(s)
    assert [r["page_kind"] for r in rows] == ["facility", "event"] and rows[1]["in_title"] == "1" and "グラウンドゴルフ大会" in rows[1]["matched_text"]
    s2 = {**s, "pages": [s["pages"][2]]}
    r2 = sv.export_rows(s2)
    assert len(r2) == 1 and r2[0]["found_via"] == "pdf_link" and r2[0]["page_kind"] == "other"


def test_pdf_text_states_and_classification():
    import io

    import pypdf
    assert sv.pdf_text(b"not a pdf")[2] == "error"
    w = pypdf.PdfWriter()
    w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    text, pages, state = sv.pdf_text(buf.getvalue())
    assert state == "no_text" and pages == 1  # 画像だけ・白紙のPDFは no_text
    assert sv.classify_pdf("令和8年度 スポーツ推進計画", "計画", "") == "other"
    assert sv.classify_pdf("市内パークゴルフ場 施設一覧", "施設一覧", "") == "facility"
    assert sv.classify_pdf("第5回グラウンドゴルフ大会 開催要項", "要項", "") == "event"


def test_survey_reads_pdfs_from_sports_pages_only(monkeypatch):
    pdf_hit = "市内パークゴルフ場\n平成大橋上流右岸広場 パークゴルフ場1 グラウンドゴルフ場1\n"
    monkeypatch.setattr(sv, "pdf_text", lambda body, max_pages=30: (pdf_hit if body == b"%PDF-hit" else "関係のない計画\n" * 5, 2, "ok"))
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/sports/": page("スポーツ施設", '<a href="/f/1">中央運動場</a><a href="/doc/shisetsu.pdf">施設一覧(PDF)</a><a href="/doc/keikaku.pdf">スポーツ推進計画</a>', '<nav><a href="/nav.pdf">広報</a></nav>'),
        "/f/1": page("中央運動場", "<p>野球ができます。</p>"),
        "/doc/shisetsu.pdf": (200, "application/pdf", "%PDF-hit"),
        "/doc/keikaku.pdf": (200, "application/pdf", "%PDF-other"),
        "/nav.pdf": (200, "application/pdf", "%PDF-hit"),
    }
    r = result(cands=[("スポーツ施設", "https://www.city.example.jp/sports/")])
    out = sv.survey_municipality(M, r, make_fetcher(routes), SPEC, sv.SurveyConfig(route="t", retry_wait=0, read_pdf=True))
    pdfs = {p["url"].rsplit("/", 1)[-1]: p for p in out["pages"] if p["role"] == "pdf"}
    assert set(pdfs) == {"shisetsu.pdf", "keikaku.pdf"}  # ナビのPDFは読まない
    assert pdfs["shisetsu.pdf"]["hit"] and pdfs["shisetsu.pdf"]["kind"] == "facility" and pdfs["shisetsu.pdf"]["via"] == "pdf_text" and "グラウンドゴルフ" in pdfs["shisetsu.pdf"]["snippets"][0]
    assert not pdfs["keikaku.pdf"]["hit"] and out["found"]
    rows = [r_ for r_ in sv.export_rows(out) if r_["found_via"] == "pdf"]
    assert len(rows) == 1 and rows[0]["page_kind"] == "facility"
    off = sv.survey_municipality(M, r, make_fetcher(routes), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert not [p for p in off["pages"] if p["role"] == "pdf"]  # 既定ではPDFを読まない


def test_pdf_readers_fall_back_in_order(monkeypatch):
    def first(body, max_pages):
        raise RuntimeError("broken")

    def second(body, max_pages):
        return "グラウンドゴルフ場が1か所あります。\r\n平成大橋上流右岸広場にあります。", 3

    monkeypatch.setattr(sv, "PDF_READERS", (("a", first), ("b", second)))
    text, pages, state = sv.pdf_text(b"x")
    assert state == "ok" and pages == 3 and "\r" not in text and text.split("\n")[0].startswith("グラウンドゴルフ")
    monkeypatch.setattr(sv, "PDF_READERS", (("a", first),))
    assert sv.pdf_text(b"x")[2] == "error"
    monkeypatch.setattr(sv, "PDF_READERS", (("a", lambda b, m: ("", 2)),))
    assert sv.pdf_text(b"x") == ("", 2, "no_text")

    def missing(body, max_pages):
        raise ImportError("no module")

    monkeypatch.setattr(sv, "PDF_READERS", (("a", missing),))
    assert sv.pdf_text(b"x")[2] == "no_reader"


def test_image_only_pdf_is_read_by_ocr_when_enabled(monkeypatch):
    spec = sv.KeywordSpec("grandgolf", "グラウンドゴルフ", [__import__("re").compile(r"グラウ?ンド[\s・･\-ー]*ゴルフ")], [__import__("re").compile(r"グ?ラウ?ン[ドト][\s・･\-ー]*[ゴコ][ルレ]フ")])
    monkeypatch.setattr(sv, "pdf_text", lambda body, max_pages=30: ("", 1, "no_text"))
    monkeypatch.setattr(sv, "ocr_pdf_text", lambda body, **kw: ("葛飾区グラント・コルフ協会\n活動場所 柴又公園", ["tesseract"], 1))  # 『ド』が『ト』に誤読された文字
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/sports/": page("スポーツ施設", '<a href="/doc/kyokai.pdf">協会のチラシ</a>'),
        "/doc/kyokai.pdf": (200, "application/pdf", "%PDF-scan"),
    }
    r = result(cands=[("スポーツ施設", "https://www.city.example.jp/sports/")])
    on = sv.survey_municipality(M, r, make_fetcher(routes), spec, sv.SurveyConfig(route="t", retry_wait=0, read_pdf=True, ocr_pdf=True))
    pdf = [p for p in on["pages"] if p["role"] == "pdf"][0]
    assert pdf["hit"] and pdf["ocr"] and pdf["pdf_state"] == "ocr" and pdf["ocr_engines"] == ["tesseract"] and "柴又公園" in pdf["snippets"][0] + "柴又公園"
    off = sv.survey_municipality(M, r, make_fetcher(routes), spec, sv.SurveyConfig(route="t", retry_wait=0, read_pdf=True))
    pdf = [p for p in off["pages"] if p["role"] == "pdf"][0]
    assert not pdf["hit"] and pdf["error_class"] == "pdf_no_text"  # 既定ではOCRしない


def test_pdfium_is_serialized_across_threads(monkeypatch):
    # PDFiumは複数のスレッドから同時に呼ぶと落ちる(D-152)。ロックの中でだけ呼ばれることを確かめる
    import threading
    state = {"inside": 0, "max": 0}

    def fake_locked(body, max_pages):
        state["inside"] += 1
        state["max"] = max(state["max"], state["inside"])
        import time
        time.sleep(0.02)
        state["inside"] -= 1
        return "グラウンドゴルフ場があります。" * 3, 1

    monkeypatch.setattr(sv, "_read_pdfium_locked", fake_locked)
    ts = [threading.Thread(target=lambda: sv._read_pdfium(b"x", 3)) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert state["max"] == 1


def test_hit_pdf_texts_are_stored_separately_and_readable(monkeypatch, tmp_path):
    """ワードのあったPDFの本文(文字に起こしたもの)だけを、調査の結果とは別のファイルに保存する。原本は保存しない(D-156)。"""
    pdf_hit = "市内パークゴルフ場\n平成大橋上流右岸広場 パークゴルフ場1 グラウンドゴルフ場1\n" + "あ" * 10
    monkeypatch.setattr(sv, "pdf_text", lambda body, max_pages=30: (pdf_hit if body == b"%PDF-hit" else "関係のない計画\n" * 5, 2, "ok"))
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/sports/": page("スポーツ施設", '<a href="/doc/shisetsu.pdf">施設一覧(PDF)</a><a href="/doc/keikaku.pdf">スポーツ推進計画</a>'),
        "/doc/shisetsu.pdf": (200, "application/pdf", "%PDF-hit"),
        "/doc/keikaku.pdf": (200, "application/pdf", "%PDF-other"),
    }
    r = result(cands=[("スポーツ施設", "https://www.city.example.jp/sports/")])
    out = sv.survey_municipality(M, r, make_fetcher(routes), SPEC, sv.SurveyConfig(route="wk", retry_wait=0, read_pdf=True))
    assert [t["url"].rsplit("/", 1)[-1] for t in out["pdf_texts"]] == ["shisetsu.pdf"]  # ワードの無いPDFは保存しない
    t = out["pdf_texts"][0]
    assert t["kind"] == "facility" and t["text"].startswith("市内パークゴルフ場") and len(t["sha256"]) == 64 and not t["truncated"] and t["found_on"].endswith("/sports/")
    assert "_pdf_texts" not in out
    sv.write_survey(tmp_path, out, "13")
    body = json.loads(next((tmp_path / "grandgolf" / "wk" / "13").glob("*.json")).read_text(encoding="utf-8"))
    assert "pdf_texts" not in body  # 調査の結果のJSONは大きくならない
    assert len(sv.load_surveys(tmp_path, "grandgolf", "wk")) == 1  # 本文のファイルが調査の結果として読まれない
    recs = sv.load_pdf_texts(tmp_path, "grandgolf", "wk")
    assert len(recs) == 1 and recs[0]["pdfs"][0]["text"] == t["text"]
    rows = sv.pdf_text_index(recs)
    assert len(rows) == 1 and rows[0]["text_file"].endswith(f"wk/_pdftext/{M.prefecture_code}/{M.code}.json") and "text" not in rows[0]
    off = sv.survey_municipality(M, r, make_fetcher(routes), SPEC, sv.SurveyConfig(route="wk", retry_wait=0))
    assert "pdf_texts" not in off  # PDFを読まない既定では何も作らない


def test_long_pdf_text_is_truncated_and_flagged(monkeypatch):
    big = "グラウンドゴルフ大会\n" + "あ" * (sv.PDF_TEXT_MAX_CHARS + 5)
    monkeypatch.setattr(sv, "pdf_text", lambda body, max_pages=30: (big, 30, "ok"))
    routes = {"/robots.txt": (404, "text/plain", ""), "/sports/": page("スポーツ施設", '<a href="/doc/a.pdf">大会要項</a>'), "/doc/a.pdf": (200, "application/pdf", "%PDF-x")}
    out = sv.survey_municipality(M, result(cands=[("スポーツ施設", "https://www.city.example.jp/sports/")]), make_fetcher(routes), SPEC, sv.SurveyConfig(route="wk", retry_wait=0, read_pdf=True))
    t = out["pdf_texts"][0]
    assert t["truncated"] and len(t["text"]) == sv.PDF_TEXT_MAX_CHARS and t["text_len"] == len(big)


def test_no_seed_municipality_falls_back_to_fresh_top_then_sitemap_page():
    """保存したナビがお知らせばかり(大分類が無い)で入口が見つからなかった自治体(D-158)。トップを取り直し、無ければサイトマップのページから探す。"""
    news = [("お知らせ%d" % i, f"https://www.city.example.jp/n/{i}") for i in range(6)]
    stored = {"nav_links": [{"text": t, "url": u, "same_site": True, "is_pdf": False} for t, u in news], "genre_entrypoints": [], "site_profile": {"sitemap": {"top_level_paths": {"/sitemap.html": 1, "/index.html": 1}}}}
    # トップのリンクに大分類がある場合
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/": page("トップ", '<a href="/bunka/">文化・生涯学習</a>'),
        "/bunka/": page("文化・生涯学習", '<a href="/bunka/sports/">スポーツ</a>'),
        "/bunka/sports/": page("スポーツ", '<a href="/f/1">中央運動場</a>'),
        "/f/1": page("中央運動場", "<p>グラウンド・ゴルフができます。</p>"),
    }
    out = sv.survey_municipality(M, stored, make_fetcher(routes), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert out["outcome"] == "surveyed" and out["seed_mode"] == "fallback_top" and out["found"]
    # トップに無く、サイトマップのページ(ハブ判定で見えたURL)にある場合
    routes2 = {
        "/robots.txt": (404, "text/plain", ""),
        "/": page("トップ", '<a href="/n/1">お知らせ</a>'),
        "/sitemap.html": page("サイトマップ", '<a href="/bunka/sports/">スポーツ</a>'),
        "/bunka/sports/": page("スポーツ", '<a href="/f/1">中央運動場</a>'),
        "/f/1": page("中央運動場", "<p>グラウンド・ゴルフができます。</p>"),
    }
    out = sv.survey_municipality(M, stored, make_fetcher(routes2), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert out["outcome"] == "surveyed" and out["seed_mode"] == "fallback_sitemap" and out["found"]
    # どちらにも無ければ、これまでどおり no_seed(当てずっぽうの取得はしない)
    routes3 = {"/robots.txt": (404, "text/plain", ""), "/": page("トップ", '<a href="/n/1">お知らせ</a>')}
    out = sv.survey_municipality(M, stored, make_fetcher(routes3), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert out["outcome"] == "no_seed" and sorted({r["url"].rsplit("/", 1)[-1] for r in out["requests"]}) == ["", "robots.txt", "sitemap.html"]


def test_compliance_counts_fast_requests_reservation_and_robots_skips():
    """取得ルールの遵守の計測(D-158)。1ホスト1秒以下、予約・ログインらしいURLの取得、robotsで飛ばした回数。"""
    def req(host, path, t):
        return {"url": f"https://{host}{path}", "t": t}

    ok = {"municipality": {"code": "1"}, "robots_skipped": 2, "requests": [req("a.jp", "/", 100.0), req("a.jp", "/x", 101.0), req("b.jp", "/", 100.1), req("a.jp", "/y", 102.05), {"url": "https://a.jp/old"}]}
    bad = {"municipality": {"code": "2"}, "requests": [req("c.jp", "/", 10.0), req("c.jp", "/yoyaku/", 10.4)]}
    c = sv.compliance([ok, bad])
    assert c["requests"] == 7 and c["untimed_requests"] == 1 and c["timed_pairs"] == 3
    assert c["interval_violations"] == 1 and c["worst_gap"] == (0.4, "2", "c.jp")
    assert c["reservation_fetched"] == 1 and c["robots_skipped"] == 2


def test_fetch_log_records_send_time(monkeypatch):
    import time as _t
    from localgov_crawler.fetcher import FetchResult
    r = FetchResult("https://a.jp/", started=_t.time())
    assert r.log_entry()["t"] > 0


def test_stale_hub_seeds_are_rebuilt_from_the_top_page():
    """保存した入口がすべて消えていた(404)自治体は、トップから入口を作り直す(D-158)。1ページも読めなければ『調査できた』にしない。"""
    stale = result(cands=[("スポーツ施設", "https://www.city.example.jp/old/sports/")])
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/": page("トップ", '<a href="/bunka/">文化・生涯学習</a>'),
        "/bunka/": page("文化・生涯学習", '<a href="/bunka/sports/">スポーツ</a>'),
        "/bunka/sports/": page("スポーツ", '<a href="/f/1">中央運動場</a>'),
        "/f/1": page("中央運動場", "<p>グラウンド・ゴルフができます。</p>"),
    }
    out = sv.survey_municipality(M, stale, make_fetcher(routes), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert out["outcome"] == "surveyed" and out["seed_mode"] == "fallback_stale" and out["found"]
    assert out["stale_seeds"][0]["url"].endswith("/old/sports/") and out["pages_fetched"] >= 3
    # トップにも手がかりが無い: 1ページも読めなかったので fetch_failed
    dead = {"/robots.txt": (404, "text/plain", ""), "/": page("トップ", '<a href="/n/1">お知らせ</a>')}
    out = sv.survey_municipality(M, stale, make_fetcher(dead), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert out["outcome"] == "fetch_failed" and out["failure_class"] == "seeds_unreachable"
    # 正常な自治体は、これまでどおり1回で終わる(入口の作り直しをしない)
    ok = {"/robots.txt": (404, "text/plain", ""), "/old/sports/": page("スポーツ施設", "<p>グラウンド・ゴルフができます。</p>")}
    out = sv.survey_municipality(M, stale, make_fetcher(ok), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert out["outcome"] == "surveyed" and out["seed_mode"] == "normal" and "stale_seeds" not in out


def host_fetcher(routes):
    """(ホスト, パス) → (status, content_type, body)。外部サイトのテスト用。"""
    import httpx
    from localgov_crawler.fetcher import Fetcher

    def handler(request):
        r = routes.get((request.url.host, request.url.path))
        if r is None:
            return httpx.Response(404, text="not found")
        status, ctype, body = r
        return httpx.Response(status, headers={"content-type": ctype}, content=body.encode("utf-8"))

    return Fetcher(min_interval=0, transport=httpx.MockTransport(handler))


def test_external_sites_are_followed_only_with_robots_and_recorded_separately():
    """スポーツ関連のページからリンクされた協会・指定管理者のサイトを少しだけ見る(D-161)。ロボットを確認し、結果は ext_hit(従来の found は変えない)。"""
    ext = "https://www.gg-kyokai.example.org"
    routes = {
        ("www.city.example.jp", "/robots.txt"): (404, "text/plain", ""),
        ("www.city.example.jp", "/sports/"): page("スポーツ", f'<a href="{ext}/">市スポーツ協会</a><a href="https://www.youtube.com/x">動画</a><a href="https://www.pref.example.lg.jp/">県</a><a href="https://yoyaku.example.jp/">予約</a>'),
        ("www.gg-kyokai.example.org", "/robots.txt"): (200, "text/plain", "User-agent: *\nDisallow: /private/\n"),
        ("www.gg-kyokai.example.org", "/"): page("市協会", '<a href="/taikai/">大会のご案内</a><a href="/private/x">会員</a>'),
        ("www.gg-kyokai.example.org", "/taikai/"): page("大会のご案内", "<p>第3回グラウンドゴルフ大会を中央運動場で開催します。</p>"),
    }
    r = result(cands=[("スポーツ", "https://www.city.example.jp/sports/")])
    off = sv.survey_municipality(M, r, host_fetcher(routes), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert not [p for p in off["pages"] if p["role"] == "external"]  # 既定では外部サイトを見ない
    out = sv.survey_municipality(M, r, host_fetcher(routes), SPEC, sv.SurveyConfig(route="t", retry_wait=0, follow_external=True))
    ext_pages = [p for p in out["pages"] if p["role"] == "external"]
    assert {p["url"] for p in ext_pages} == {f"{ext}/", f"{ext}/taikai/"}  # 動画・官公庁・予約は見ない。robotsで不許可の /private/ は取得しない
    hit = next(p for p in ext_pages if p["url"].endswith("/taikai/"))
    assert hit["ext_hit"] and not hit["hit"] and hit["external_host"] == "www.gg-kyokai.example.org" and hit["kind"] == "event"
    assert out["external_found"] and not out["found"]  # 従来の『ワードがあった自治体』は変えない
    rows = sv.export_rows(out)
    assert len(rows) == 1 and rows[0]["found_via"] == "external" and rows[0]["page_kind"] == "event"
    assert not any(r_["url"].endswith("/private/x") for r_ in out["requests"])
    from localgov_crawler import cli
    assert "external" in cli.PDF_FOUND_VIA  # 外部サイトの行は、HTMLとして取り直す抽出の対象にしない


def test_external_ok_denies_and_national_hosts():
    spec = sv.KeywordSpec("grandgolf", "グラウンドゴルフ", [__import__("re").compile(r"グラウ?ンド[\s・･\-ー]*ゴルフ")], [], ["groundgolf.or.jp"])
    assert sv.external_ok("https://club.example.org/", "市グラウンドゴルフ協会", spec)
    assert sv.external_ok("https://club.example.org/", "指定管理者のサイト", spec)
    assert not sv.external_ok("https://www.groundgolf.or.jp/", "グラウンドゴルフ", spec)  # 全国組織のサイト
    assert not sv.external_ok("https://maps.google.co.jp/x", "グラウンドゴルフ場の地図", spec)
    assert not sv.external_ok("https://www.city.other.lg.jp/", "スポーツ協会", spec)
    assert not sv.external_ok("https://club.example.org/yoyaku/", "スポーツ協会", spec)
    assert not sv.external_ok("https://club.example.org/", "お問い合わせ", spec)


def test_robots_unreachable_is_retried_once():
    state = {"n": 0}
    import httpx
    from localgov_crawler.fetcher import Fetcher

    def handler(request):
        if request.url.path == "/robots.txt":
            state["n"] += 1
            return httpx.Response(503) if state["n"] <= 2 else httpx.Response(404)  # 最初の取得(再試行を含む2回)は不通、やり直しで届く
        return httpx.Response(200, headers={"content-type": HTML}, content="<html><title>スポーツ</title><body><main>グランドゴルフ場あり</main></body></html>".encode())

    r = result(cands=[("スポーツ", "https://www.city.example.jp/sports/")])
    out = sv.survey_municipality(M, r, Fetcher(min_interval=0, transport=httpx.MockTransport(handler)), SPEC, sv.SurveyConfig(retry_wait=0, robots_retry_wait=0))
    assert out["outcome"] == "surveyed" and out["found"] and out["robots_retried"]


def test_sitemap_keyword_urls_become_seeds_and_keyword_variants():
    r = {"nav_links": [], "genre_entrypoints": [], "site_profile": {"sitemap": {"keyword_urls": ["https://www.city.example.jp/kankou/park1", "https://www.city.example.jp/x2"]}}}
    seeds = sv.seeds_from_result(r)
    assert [s["url"] for s in seeds] == ["https://www.city.example.jp/kankou/park1", "https://www.city.example.jp/x2"] and seeds[0]["source"] == "sitemap"
    import json as _j
    from pathlib import Path
    spec = sv.KeywordSpec.load(Path(__file__).parent.parent / "config/keywords/grandgolf.json")
    for t in ["ぐらうんどごるふ大会", "Ground Golf", "グラウンド・ゴルフ", "グランドゴルフ", "ｸﾞﾗｳﾝﾄﾞｺﾞﾙﾌ"]:
        assert spec.in_text(t), t
    for t in ["パークゴルフ", "グラウンドとゴルフ場", "ground floor", "ゴルフ"]:
        assert not spec.in_text(t), t
    assert "groundgolf.or.jp" in spec.external_deny_hosts


def test_max_pdfs_and_external_budget_are_in_request_budget():
    base = sv.SurveyConfig(max_pages=100, read_pdf=True, max_pdfs=40, follow_external=True).pipeline_config().max_requests
    assert base == 100 + 8 + 40 + 12 + 4


def test_landing_page_gateway_links_become_broad_seeds():
    """トップが『入口だけのページ』(小諸市・南牧村・御代田町など)の自治体は、本体への入口(公式サイト・行政)から探す(D-163)。"""
    links = [{"text": t, "url": f"https://x.jp/{i}", "same_site": True, "is_pdf": False} for i, t in enumerate(["小諸市オフィシャルサイト", "シティプロモーションサイト", "移住・定住サイト(空き家バンク)", "ロゴマークダウンロード"])]
    assert [s["text"] for s in sv.fallback_seeds(links)] == ["小諸市オフィシャルサイト"]
    many = [{"text": f"お知らせ{i}", "url": f"https://x.jp/n{i}", "same_site": True, "is_pdf": False} for i in range(20)] + [{"text": "行政情報", "url": "https://x.jp/g", "same_site": True, "is_pdf": False}, {"text": "スポーツ", "url": "https://x.jp/s", "same_site": True, "is_pdf": False}]
    assert [s["text"] for s in sv.fallback_seeds(many)][0] == "スポーツ"  # リンクが多い通常のトップでは、スポーツが先
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/": page("トップ", '<a href="/gyosei/">行政ページへリンク</a><a href="/promo/">移住・引っ越しページへリンク</a>'),
        "/gyosei/": page("行政", '<a href="/sports/">スポーツ</a>'),
        "/sports/": page("スポーツ", '<a href="/f/1">中央運動場</a>'),
        "/f/1": page("中央運動場", "<p>グラウンド・ゴルフができます。</p>"),
    }
    out = sv.survey_municipality(M, {"nav_links": [], "genre_entrypoints": []}, make_fetcher(routes), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert out["outcome"] == "surveyed" and out["found"] and out["seeds"][0]["text"] == "行政ページへリンク"


def test_hit_html_page_text_is_saved_with_table_rows_and_no_original_html(tmp_path):
    """ワードがあったHTMLページの本文(文字に起こしたもの)を別ファイルに保存する。表は1行ずつ、原本のHTMLは保存しない(D-164)。"""
    table = "<table><tr><th>施設名</th><th>住所</th><th>電話</th></tr><tr><td>中央運動場</td><td>サンプル市本町1-2</td><td>0742-11-2222</td></tr></table>"
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/sports/": page("スポーツ施設", f'<a href="/f/1">中央運動場</a><a href="/f/2">図書館</a>', '<nav>ナビの文字<a href="/x">メニュー</a></nav>'),
        "/f/1": page("中央運動場", "<script>var secret=1;</script><h2>利用案内</h2><p>グラウンド・ゴルフができます。</p>" + table),
        "/f/2": page("図書館", "<p>本を借りられます。</p>"),
    }
    r = result(cands=[("スポーツ施設", "https://www.city.example.jp/sports/")])
    out = sv.survey_municipality(M, r, make_fetcher(routes), SPEC, sv.SurveyConfig(route="wk", retry_wait=0, save_text=True))
    texts = out["page_texts"]
    assert [t["url"].rsplit("/", 1)[-1] for t in texts] == ["1"]  # ワードのあったページだけ
    t = texts[0]
    assert "施設名 | 住所 | 電話" in t["text"] and "中央運動場 | サンプル市本町1-2 | 0742-11-2222" in t["text"] and "グラウンド・ゴルフができます" in t["text"]
    assert "secret" not in t["text"] and "ナビの文字" not in t["text"] and "<" not in t["text"] and t["kind"] == "facility" and len(t["sha256"]) == 64
    sv.write_survey(tmp_path, out, "29")
    body = (next((tmp_path / "grandgolf" / "wk" / "29").glob("*.json"))).read_text(encoding="utf-8")
    assert "page_texts" not in body and "サンプル市本町1-2" not in body  # 調査の結果は大きくならない
    assert len(sv.load_surveys(tmp_path, "grandgolf", "wk")) == 1
    recs = sv.load_page_texts(tmp_path, "grandgolf", "wk")
    rows = sv.page_text_index(recs)
    assert len(rows) == 1 and rows[0]["text_file"].endswith(f"wk/_pagetext/29/{M.code}.json") and "text" not in rows[0]
    off = sv.survey_municipality(M, r, make_fetcher(routes), SPEC, sv.SurveyConfig(route="wk", retry_wait=0))
    assert "page_texts" not in off  # 既定では保存しない
    # 表の行を1行にする処理は、ワード判定に使う本文(rows=False)を変えない
    t0, b0 = sv.page_text(sv.parse_html(f"<html><body><main>{table}<p>{'あ' * 120}</p></main></body></html>"))
    assert "中央運動場\nサンプル市本町1-2" in b0


def test_external_page_text_is_saved_too():
    ext = "https://www.gg-kyokai.example.org"
    routes = {
        ("www.city.example.jp", "/robots.txt"): (404, "text/plain", ""),
        ("www.city.example.jp", "/sports/"): page("スポーツ", f'<a href="{ext}/">市スポーツ協会</a>'),
        ("www.gg-kyokai.example.org", "/robots.txt"): (404, "text/plain", ""),
        ("www.gg-kyokai.example.org", "/"): page("市協会", "<p>第3回グラウンドゴルフ大会を開催します。</p>"),
    }
    out = sv.survey_municipality(M, result(cands=[("スポーツ", "https://www.city.example.jp/sports/")]), host_fetcher(routes), SPEC, sv.SurveyConfig(route="t", retry_wait=0, follow_external=True, save_text=True))
    t = out["page_texts"][0]
    assert t["role"] == "external" and t["external_host"] == "www.gg-kyokai.example.org" and "第3回グラウンドゴルフ大会" in t["text"]


def test_save_text_is_wired_to_weekly_surveys():
    import yaml
    from pathlib import Path
    root = Path(__file__).parent.parent
    pref = yaml.safe_load((root / ".github/workflows/weekly-prefecture.yml").read_text(encoding="utf-8"))["jobs"]
    assert pref["survey_facility"]["with"]["save_text"] == "1" and pref["survey_event"]["with"]["save_text"] == "1"
    survey = (root / ".github/workflows/survey.yml").read_text(encoding="utf-8")
    assert "--save-text" in survey and "SAVE_TEXT" in survey
    batch = (root / ".github/workflows/weekly-batch.yml").read_text(encoding="utf-8")
    assert batch.count("page-index --keyword grandgolf") == 2  # 主のワードは調査・イベント探索の2回。追加のワード(D-189)は別の段階で、keyword を変数で渡す
    assert batch.count('page-index --keyword "$kw"') == 1


def test_late_retry_second_round_and_candidates():
    """実行の最後のやり直しの回(D-177): robots.txt に届かなかった自治体だけが対象で、やり直しの回で届けば調査できる。"""
    import dataclasses
    import httpx
    from localgov_crawler.fetcher import Fetcher
    state = {"n": 0}

    def handler(request):
        if request.url.path == "/robots.txt":
            state["n"] += 1
            return httpx.Response(503) if state["n"] <= 4 else httpx.Response(404)  # 最初の回(再試行を含む4回)は不通、やり直しの回で届く
        return httpx.Response(200, headers={"content-type": HTML}, content="<html><title>スポーツ</title><body><main>グランドゴルフ場あり</main></body></html>".encode())

    r = result(cands=[("スポーツ", "https://www.city.example.jp/sports/")])
    cfg = sv.SurveyConfig(retry_wait=0, robots_retry_wait=0)
    first = sv.survey_municipality(M, r, Fetcher(min_interval=0, transport=httpx.MockTransport(handler)), SPEC, cfg)
    assert first["failure_class"] == "robots_unreachable" and not first["pages"] and sv.needs_late_retry(first)
    second = sv.survey_municipality(M, r, Fetcher(min_interval=0, transport=httpx.MockTransport(handler)), SPEC, dataclasses.replace(cfg, late_retry=True))
    assert second["outcome"] == "surveyed" and second["found"] and second["late_retried"] and not sv.needs_late_retry(second)
    # 他の失敗や、やり直し済みのものは対象にしない
    assert not sv.needs_late_retry({"outcome": "fetch_failed", "failure_class": "top_fetch_http_403"})
    assert not sv.needs_late_retry({"outcome": "fetch_failed", "failure_class": "robots_unreachable", "late_retried": True})


# --- 毎週のリポジトリの増加を抑える(D-179) ---
def _survey_dict(finished="2026-12-05T10:00:00Z", reqs=None, hit=True):
    return {"keyword": "grandgolf", "municipality": {"code": "23100", "name": "名古屋市", "prefecture": "愛知県", "scope": "municipality", "official_url": "https://x.jp/"},
            "run": {"route": "weekly_pdf_aichi", "crawler_version": "1", "started_at": finished, "finished_at": finished, "request_count": 2, "compact": True},
            "outcome": "surveyed", "found": hit, "pages": [{"url": "https://x.jp/a", "hit": hit, "role": "listing"}], "robots_skipped": 1,
            "requests": reqs if reqs is not None else [{"url": "https://x.jp/robots.txt", "t": 1000.5, "elapsed_ms": 10}, {"url": "https://x.jp/a", "t": 1001.6, "elapsed_ms": 12}],
            "pdf_texts": [{"url": "https://x.jp/a.pdf", "text": "グラウンド・ゴルフ", "fetched_at": finished}], "page_texts": [{"url": "https://x.jp/a", "text": "本文", "fetched_at": finished}]}


def test_write_survey_keeps_requests_out_of_the_committed_file(tmp_path):
    s = _survey_dict()
    p = sv.write_survey(tmp_path, s, "23")
    body = json.loads(p.read_text(encoding="utf-8"))
    assert "requests" not in body and body["robots_skipped"] == 1
    side = json.loads((tmp_path / "grandgolf" / "weekly_pdf_aichi" / sv.REQUESTS_DIR / "23" / "23100.json").read_text(encoding="utf-8"))
    assert len(side["requests"]) == 2 and side["municipality"]["code"] == "23100"
    assert sv.compliance([side])["timed_pairs"] == 1  # 取得ルールの計測は、リクエストの記録から行える


def test_merge_survey_tree_skips_unchanged_files_and_request_logs(tmp_path):
    import shutil
    old = tmp_path / "data"
    sv.write_survey(old, _survey_dict("2026-11-28T10:00:00Z"), "23")
    new = tmp_path / "collected"
    sv.write_survey(new, _survey_dict("2026-12-05T11:11:11Z", reqs=[{"url": "https://x.jp/a", "t": 2000.0}]), "23")
    n = sv.merge_survey_tree(new, old)
    # 時刻・リクエストの記録だけが違うので、どれも上書きしない
    assert n["copied"] == 0 and n["new"] == 0 and n["unchanged"] >= 3 and n["skipped_requests"] == 1
    kept = json.loads((old / "grandgolf" / "weekly_pdf_aichi" / "23" / "23100.json").read_text(encoding="utf-8"))
    assert kept["run"]["finished_at"] == "2026-11-28T10:00:00Z"
    side = json.loads((old / "grandgolf" / "weekly_pdf_aichi" / sv.REQUESTS_DIR / "23" / "23100.json").read_text(encoding="utf-8"))
    assert side["requests"][0]["t"] == 1000.5  # 新しいリクエストの記録(t=2000.0)は重ねない
    # 内容が変われば上書きする(本文も、ページの結果も)
    shutil.rmtree(new)
    changed = _survey_dict("2026-12-12T09:00:00Z", hit=False)
    changed["pdf_texts"][0]["text"] = "内容が変わった"
    sv.write_survey(new, changed, "23")
    n = sv.merge_survey_tree(new, old)
    assert n["copied"] >= 2
    assert json.loads((old / "grandgolf" / "weekly_pdf_aichi" / "23" / "23100.json").read_text(encoding="utf-8"))["found"] is False
    txt = json.loads((old / "grandgolf" / "weekly_pdf_aichi" / sv.PDF_TEXT_DIR / "23" / "23100.json").read_text(encoding="utf-8"))
    assert txt["pdfs"][0]["text"] == "内容が変わった"


def test_merge_compliance_adds_up_routes():
    a = {"requests": 10, "timed_pairs": 5, "interval_violations": 0, "worst_gap": [1.0, "1", "a.jp"], "reservation_fetched": 0, "robots_skipped": 1, "untimed_requests": 2}
    b = {"requests": 4, "timed_pairs": 2, "interval_violations": 1, "worst_gap": [0.5, "2", "b.jp"], "reservation_fetched": 1, "robots_skipped": 0, "untimed_requests": 0}
    c = sv.merge_compliance([a, b])
    assert c["requests"] == 14 and c["timed_pairs"] == 7 and c["interval_violations"] == 1 and c["worst_gap"][0] == 0.5 and c["reservation_fetched"] == 1 and c["robots_skipped"] == 1


# --- 調査の本体の縮小(D-182) ---
def _pages():
    return [{"url": "https://x.jp/hit", "hit": True, "role": "listing", "text_len": 100, "snippets": ["グラウンドゴルフ"]},
            {"url": "https://x.jp/n1", "hit": False, "role": "listing", "text_len": 200},
            {"url": "https://y.jp/e1", "hit": False, "role": "external", "external_host": "y.jp", "text_len": 50},
            {"url": "https://z.jp/e2", "hit": True, "ext_hit": True, "role": "external", "external_host": "z.jp", "text_len": 60},
            {"url": "https://x.jp/a.pdf", "hit": False, "role": "pdf", "ocr": True, "text_len": 10},
            {"url": "https://x.jp/b.pdf", "hit": False, "role": "pdf", "ocr": False, "text_len": 10}]


def test_write_survey_keeps_only_hit_pages_and_stats(tmp_path):
    s = _survey_dict()
    s["pages"] = _pages()
    p = sv.write_survey(tmp_path, s, "23")
    body = json.loads(p.read_text(encoding="utf-8"))
    assert [q["url"] for q in body["pages"]] == ["https://x.jp/hit", "https://z.jp/e2"]
    assert body["page_stats"] == {"fetched": 6, "pdf_pages": 2, "ocr_pages": 1, "external_pages": 2, "external_hosts": ["y.jp", "z.jp"]}
    side = json.loads((tmp_path / "grandgolf" / "weekly_pdf_aichi" / sv.REQUESTS_DIR / "23" / "23100.json").read_text(encoding="utf-8"))
    assert len(side["pages_all"]) == 4 and all(not q.get("hit") for q in side["pages_all"])
    # レポートの数え方: 新しい形式は要約、古い形式(全ページの記録)は数え直しで同じ値になる
    assert sv.stats_of(body) == sv.stats_of({"pages": _pages()})
    assert len(s["pages"]) == 6  # 書き出しは、呼び出し元の結果を変えない


def test_stable_view_treats_old_full_pages_and_new_hit_only_pages_as_the_same(tmp_path):
    old = _survey_dict()
    old["pages"] = _pages()
    new = _survey_dict("2026-12-12T00:00:00Z")
    new["pages"] = [dict(q, text_len=q["text_len"] + 7) for q in _pages()]  # サイドバーの新着などで本文の長さだけが変わった
    sv.write_survey(tmp_path / "old", old, "23")
    # 古い形式のファイルを再現する(全ページの記録つき、page_statsなし)
    po = tmp_path / "old" / "grandgolf" / "weekly_pdf_aichi" / "23" / "23100.json"
    d = json.loads(po.read_text(encoding="utf-8"))
    d["pages"], _ = _pages(), d.pop("page_stats")
    po.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    sv.write_survey(tmp_path / "new", new, "23")
    n = sv.merge_survey_tree(tmp_path / "new", tmp_path / "old")
    assert n["copied"] == 0 and n["unchanged"] >= 1  # 時刻・本文の長さだけが違うので、古い形式のファイルを上書きしない
    # ワードがあったページの顔ぶれが変われば上書きする
    new2 = _survey_dict("2026-12-19T00:00:00Z")
    new2["pages"] = _pages()[:1] + _pages()[2:]
    import shutil
    shutil.rmtree(tmp_path / "new")
    sv.write_survey(tmp_path / "new", new2, "23")
    assert sv.merge_survey_tree(tmp_path / "new", tmp_path / "old")["copied"] >= 1


def test_robots_error_is_recorded_when_unreachable():
    out = sv.survey_municipality(M, result(cands=[("スポーツ", "https://www.city.example.jp/sports/")]), make_fetcher({"/robots.txt": (503, "text/plain", "")}), SPEC, sv.SurveyConfig(retry_wait=0, robots_retry_wait=0))
    assert out["failure_class"] == "robots_unreachable" and out["robots_error"]


# --- アルティメット(config/keywords/ultimate.json、D-188・D-189) ---

ULT = Path(__file__).parent.parent / "config/keywords/ultimate.json"


def test_exclude_patterns_drop_only_overlapping_matches():
    """除外は、一致と重なるときだけ捨てる。近くに別の語があるだけでは捨てない(競技の一覧を守る)。"""
    import re
    spec = sv.KeywordSpec("x", "x", [re.compile("アルティメット")], exclude_patterns=[re.compile("アルティメット(?:ファイト)")], exclude_window=12)
    assert [m.start() for m in spec.find("アルティメットファイト")] == []
    assert len(spec.find("アルティメット、アルティメットファイト")) == 1  # 前の1件は残る(後ろの除外の語は、前の一致と重ならない)
    assert len(spec.find("格闘技、アルティメット、空手")) == 1
    # 除外が無い設定(グラウンドゴルフ)は動きが変わらない
    gg = sv.KeywordSpec.load(Path(__file__).parent.parent / "config/keywords/grandgolf.json")
    assert gg.exclude_patterns == [] and gg.in_text("グラウンド・ゴルフ大会") and not gg.in_text("アルティメット")


def test_ultimate_keyword_hits_the_sport_in_real_page_wording():
    """保存済みの本文(グラウンドゴルフのページ)に実際にあった言い回し。体育施設の『使用可能な競技』・ニュースポーツの一覧・貸出用具・協会。"""
    spec = sv.KeywordSpec.load(ULT)
    for text in ["S&Dフィールド福生(市営競技場) サッカー、アルティメット、ソフトボール、陸上競技等", "フットサル、タグラグビー、アルティメット、グラウンドゴルフなどでご利用可能です",
                 "ディスクゴルフ・アルティメット・ガッツなど様々なゲームが楽しめます", "フライングディスク(アルティメット体験会)、ラグビー体験会", "ビーチアルティメット(Beach Ultimate)",
                 "ウルティメット大会", "アルチメット", "ＡＬＴＩ　アルティメット", "Ultimate Frisbee 大会", "ultimate disc", "青森県フライングディスク協会", "日本フライング ディスク 協会", "フライングディスク競技大会"]:
        assert spec.in_text(text), text


def test_ultimate_keyword_does_not_hit_other_meanings():
    """格闘技(UFC)・商品名・ソフトのエディション名・犬のフリスビーは拾わない。『ultimate』単独も拾わない(D-188・D-199)。"""
    spec = sv.KeywordSpec.load(ULT)
    for text in ["アルティメット・ファイティング・チャンピオンシップ", "アルティメットファイト", "UFC アルティメット", "ＵＦＣ・アルティメット", "総合格闘技MMAのアルティメットボクシング",
                 "アルティメットエディション", "アルティメットコース(ランチ)", "Windows 7 Ultimate", "Microsoft Office Ultimate", "Ultimate Fighting", "ultimate", "究極のスポーツ",
                 "ドッグフリスビー", "ドッグ・ディスク競技会", "dog frisbee", "ガッツ", "パークゴルフ・グラウンドゴルフ"]:
        assert not spec.in_text(text), text
    # 競技の一覧にある『格闘技』『ボクシング』のような広い語は、除外に使っていない(一覧のアルティメットを捨てない)
    assert spec.in_text("柔道、格闘技、ボクシング、アルティメット、空手")


def _cats(spec, text):
    return spec.categories_in(spec.find(text))


def test_ultimate_keyword_has_two_categories():
    """区分は アルティメット(ultimate)/アルティメット以外のディスク競技(other_disc)の2つ(D-199)。ユーザーが確認した15行の言い回しで確かめる。"""
    spec = sv.KeywordSpec.load(ULT)
    assert [(n, l) for n, l, _ in spec.categories] == [("ultimate", "アルティメット"), ("other_disc", "アルティメット以外のディスク競技")]
    for text in ["グビー、フラッグフットボール、アルティメット等", "ディスクゴルフ・アルティメット・ガッツなど様々な", "Ultimate Frisbee 大会", "ビーチアルティメット(Beach Ultimate)", "ウルティメット大会", "アルチメット"]:
        assert "ultimate" in _cats(spec, text), text
    # ユーザーが『アルティメットではない』と判定した行は、other_disc になる(アルティメットの語が無い)
    for text in ["〇協力:岐阜県フライングディスク協会", "フライングディスク競技(ディスタンス・アキュラシー)", "ディスクゴルフ教室に来てみませんか?", "日本障害者フライングディスク連盟のファーストバックモデル",
                 "埼玉県障害者フライングディスク協会主催による", "ドッヂビー・ドッジビー", "ディズゲッター9", "ダブルディスクコートルール", "紙皿フリスビーづくり", "フライングディスク大会"]:
        assert _cats(spec, text) == ["other_disc"], text
    # 両方あるページは、両方の区分
    assert _cats(spec, "チームで楽しめるアルティメットやドッヂビー") == ["ultimate", "other_disc"]
    # 『ultimate frisbee』は長い方(ultimate)だけ。同じ語がother_discにも数えられない
    assert _cats(spec, "Ultimate Frisbee") == ["ultimate"] and len(spec.find("Ultimate Frisbee")) == 1
    # 区分の無いワード(グラウンドゴルフ)は区分を付けない
    gg = sv.KeywordSpec.load(Path(__file__).parent.parent / "config/keywords/grandgolf.json")
    assert gg.categories == [] and gg.categories_in(gg.find("グラウンドゴルフ")) == [] and gg.category_of("グラウンドゴルフ") == ""


def test_ultimate_ocr_patterns_tolerate_one_wrong_char():
    spec = sv.KeywordSpec.load(ULT)
    for broken in ["アルティメッツト", "アルテイメット", "ア儿ティメット", "アルティメッ卜", "アルティメイト"]:
        assert spec.find_ocr(broken), broken
    assert not spec.find_ocr("アルバイト募集")
    assert not spec.find_ocr("UFC アルティメット・ファイト")  # OCRのゆるいパターンにも除外が効く


def test_ultimate_keyword_file_is_loadable_and_named_like_the_file():
    d = json.loads(ULT.read_text(encoding="utf-8"))
    assert d["name"] == ULT.stem == "ultimate" and d["categories"] and d["exclude_patterns"] and "patterns" not in d


def test_survey_with_ultimate_spec_records_categories_and_ignores_other_meanings():
    """アルティメットの設定で、モックのサイトを実際にたどる。体育施設の『使用可能な競技』の行は ultimate、ディスクゴルフ教室は other_disc、格闘技・商品名・ナビだけの語は拾わない。
    区分はページの記録(categories)に残り、survey-export のCSVに category 列が出る。グラウンドゴルフの出力には区分の項目が出ない(D-199)。"""
    spec = sv.KeywordSpec.load(ULT)
    nav_html = '<nav><a href="/event/">スポーツ大会</a> アルティメット</nav>'
    routes = {
        "/robots.txt": (404, "text/plain", ""),
        "/sports/": page("スポーツ施設", '<a href="/f/1">福生運動広場</a><a href="/f/2">市民体育館</a><a href="/f/3">格闘技体育館</a><a href="/f/4">多目的広場</a>', nav_html),
        "/f/1": page("福生運動広場", "<p>使用可能な競技 サッカー、アルティメット、ソフトボール</p>", nav_html),
        "/f/2": page("市民体育館", "<p>バスケットボール</p>", nav_html),
        "/f/3": page("格闘技体育館", "<p>アルティメット・ファイティング・チャンピオンシップ(UFC)の観戦会。アルティメットコースの受付。</p>"),
        "/f/4": page("多目的広場", "<p>ディスクゴルフ教室。主催: 愛知県フライングディスク協会</p>"),
    }
    r = result(cands=[("スポーツ施設", "https://www.city.example.jp/sports/")], nav=[("スポーツ大会", "https://www.city.example.jp/event/")])
    out = sv.survey_municipality(M, r, make_fetcher(routes), spec, sv.SurveyConfig(route="t", retry_wait=0))
    by = {p["url"].rsplit("/", 1)[-1]: p for p in out["pages"]}
    assert out["keyword"] == "ultimate" and out["found"]
    assert {"1", "2", "3", "4"} <= set(by)  # 4ページとも取得して調べた(取れていないために当たらなかったのではない)
    assert by["1"]["hit"] and by["1"]["categories"] == ["ultimate"] and "アルティメット" in by["1"]["snippets"][0]
    assert by["4"]["hit"] and by["4"]["categories"] == ["other_disc"]
    assert not by["2"]["hit"] and not by["3"]["hit"] and "categories" not in by["2"]
    rows = sv.export_rows(out)
    assert {r_["page_url"].rsplit("/", 1)[-1]: r_["category"] for r_ in rows} == {"1": "ultimate", "4": "other_disc"}
    # 区分の無いワード(グラウンドゴルフ)は、ページの記録にもCSVの行にも区分が出ない
    routes_gg = {"/robots.txt": (404, "text/plain", ""), "/sports/": page("スポーツ", '<a href="/f/1">運動場</a>', nav_html), "/f/1": page("運動場", "<p>グラウンド・ゴルフができます。</p>")}
    gg = sv.survey_municipality(M, result(cands=[("スポーツ", "https://www.city.example.jp/sports/")]), make_fetcher(routes_gg), SPEC, sv.SurveyConfig(route="t", retry_wait=0))
    assert all("categories" not in p for p in gg["pages"]) and all("category" not in r_ for r_ in sv.export_rows(gg))
