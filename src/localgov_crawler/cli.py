"""コマンドライン。run / merge-db / summarize / evaluate / compare / list / review-list。"""
from __future__ import annotations

import argparse
import csv
import dataclasses
import datetime
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import municipalities as mun
from . import store
from .fetcher import DEFAULT_CONTACT, Fetcher, build_user_agent
from .pipeline import Config, analyze


# PDF由来の行(PDFのリンク・PDFの本文)と外部サイトの行は、HTMLとして取得し直す抽出(施設・イベント)の対象にしない(D-154)
PDF_FOUND_VIA = ("pdf", "pdf_link", "external")  # external: 外部サイトのページ(D-161)


def _shard(arg: str | None):
    if not arg:
        return None
    i, n = arg.split("/")
    return int(i), int(n)


def _select(args):
    items = mun.load(args.master)
    return items, mun.select(items, args.prefecture, args.code, _shard(args.shard), getattr(args, "scope", None) or None)


def cmd_list(args) -> int:
    _, sel = _select(args)
    for m in sel:
        print(m.code, m.name, m.url)
    print(f"{len(sel)} municipalities", file=sys.stderr)
    return 0


def cmd_run(args) -> int:
    _, sel = _select(args)
    proxy = os.environ.get("CRAWL_PROXY_URL") if args.use_proxy else None
    if args.use_proxy and not proxy:
        print("--use-proxy が指定されましたが CRAWL_PROXY_URL が未設定です", file=sys.stderr)
        return 2
    contact = os.environ.get("CRAWLER_CONTACT", DEFAULT_CONTACT)
    cfg = Config(route=args.route, save_html_dir=Path(args.save_html) if args.save_html else None)
    out = Path(args.out)

    # 並列化はホスト単位。同じホスト(政令市の区は親市と同じホスト)の自治体は1つのワーカーが順番に処理し、
    # Fetcher(最小間隔の管理)を共有するので、1ホストへのリクエストは常に1秒に1回以下になる(D-096)
    lock = threading.Lock()

    def work(group):
        f = Fetcher(user_agent=build_user_agent(contact), proxy=proxy, min_interval=args.interval)
        try:
            for m in group:
                res = analyze(m, f, cfg)
                store.write_result(out, res, m.prefecture_code, compact=args.compact)
                with lock:
                    counter[0] += 1
                    print(f"[{counter[0]}/{len(sel)}] {m.code} {m.name}: {res['outcome']} {res['failure_class']}".strip(), flush=True)
        finally:
            f.close()

    counter = [0]
    groups = group_by_host(sel)
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = [ex.submit(work, g) for g in groups]
        for fut in as_completed(futures):
            fut.result()
    return 0


def group_by_host(sel):
    """同じホストの自治体をまとめる(順序は保つ)。ホストが空の自治体は単独のグループ。"""
    groups: dict[str, list] = {}
    for m in sel:
        groups.setdefault(m.host or f"_nohost_{m.code}", []).append(m)
    return list(groups.values())


def cmd_merge_db(args) -> int:
    items = mun.load(args.master)
    if args.prefecture:
        items = mun.select(items, args.prefecture)
    store.build_db(Path(args.results), args.route, items, Path(args.db))
    print(f"wrote {args.db}")
    return 0


def cmd_summarize(args) -> int:
    s = store.summarize(store.load_results(Path(args.results), args.route))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{args.route}.json").write_text(json.dumps(s, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    (out / f"{args.route}.md").write_text(store.summary_markdown(s), encoding="utf-8")
    print(store.summary_markdown(s))
    return 0


def cmd_evaluate(args) -> int:
    ev = store.evaluate(store.load_results(Path(args.results), args.route), Path(args.truth))
    print(json.dumps(ev, ensure_ascii=False, indent=1))
    return 0


def cmd_compare(args) -> int:
    print("route\ttotal\tfetch_failure_rate\thub_selected_rate\tneeds_headless")
    for route in args.routes:
        s = store.summarize(store.load_results(Path(args.results), route))
        if s.get("total"):
            print(f"{route}\t{s['total']}\t{s['fetch_failure_rate']:.1%}\t{s['hub_selected_rate']:.1%}\t{s['needs_headless']}")
    return 0


def cmd_review_list(args) -> int:
    """確定できなかった自治体を、都道府県別のCSV(手動確認用、候補つき)に書き出す。"""
    items = {m.code: m for m in mun.load(args.master)}
    results = []
    for route in args.routes:
        results += store.load_results(Path(args.results), route)
    by_pref: dict[str, list[dict]] = {}
    for r in results:
        by_pref.setdefault(items[r["municipality"]["code"]].prefecture_code, []).append(r)
    total = 0
    for pc, rs in sorted(by_pref.items()):
        rows = store.review_rows(rs)
        if rows:
            name = items[rows[0]["municipality_code"]].prefecture_name
            store.write_review_csv(Path(args.out) / f"{pc}_{name}.csv", rows)
            total += len(rows)
    print(f"{total} municipalities to review → {args.out}")
    return 0


def cmd_ward_report(args) -> int:
    """政令市の区の結果を親市と比べ、CSVと概要に書き出す(D-096)。"""
    items = {m.code: m for m in mun.load(args.master)}
    parent_of = {c: m.parent_code for c, m in items.items() if m.scope == "designated_city_ward"}
    wards, parents = [], {}
    for route in args.ward_routes:
        wards += store.load_results(Path(args.results), route)
    for route in args.parent_routes:
        for r in store.load_results(Path(args.results), route):
            parents[r["municipality"]["code"]] = r
    rows = store.ward_rows(wards, parents, parent_of)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "wards.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    from collections import Counter
    rel = Counter(r["relation"] for r in rows)
    oc = Counter(r["ward_outcome"] for r in rows)
    text = [f"# 政令市の区の結果(D-096)", "", f"- 区: {len(rows)}件", f"- 関係: " + "、".join(f"{k} {v}" for k, v in sorted(rel.items())),
            f"- 区の結果: " + "、".join(f"{k} {v}" for k, v in sorted(oc.items())),
            f"- 区または親市のハブが分かる(`effective_hub_url`あり): {sum(1 for r in rows if r['effective_hub_url'])}件", ""]
    (out / "wards.md").write_text("\n".join(text), encoding="utf-8")
    print("\n".join(text))
    return 0


def cmd_redecide(args) -> int:
    """保存済みの結果にハブの判定ルールをやり直して、新しいrouteに書く(自治体サイトには接続しない、D-104)。"""
    from .redecide import redecide
    n = changed = 0
    for route in args.from_routes:
        for r in store.load_results(Path(args.results), route):
            new = redecide(r, args.route, args.rules)
            store.write_result(Path(args.out), new, r["municipality"]["code"][:2], compact=args.compact)
            n += 1
            changed += new["outcome"] != r["outcome"]
    print(f"{n} results → {args.out}/{args.route} ({changed} outcomes changed)")
    return 0


def cmd_survey(args) -> int:
    """保存済みのハブ判定の結果を入口に、ワードがあるページを調べる(D-107)。ホスト単位の処理は run と同じ(1ホスト1リクエスト/秒以下)。"""
    from . import survey as sv
    _, sel = _select(args)
    spec = sv.KeywordSpec.load(args.keywords)
    stored = {r["municipality"]["code"]: r for r in store.load_results(Path(args.results), args.from_route)}
    proxy = os.environ.get("CRAWL_PROXY_URL") if args.use_proxy else None
    contact = os.environ.get("CRAWLER_CONTACT", DEFAULT_CONTACT)
    cfg = sv.SurveyConfig(route=args.route, max_pages=args.max_pages, seed_depth=args.depth + (1 if args.event_focus else 0), event_focus=args.event_focus, max_event_pages=args.max_pages if args.event_focus else 80, read_pdf=args.read_pdf, ocr_pdf=args.ocr_pdf, follow_external=args.follow_external, max_pdfs=args.max_pdfs, save_text=args.save_text)
    out = Path(args.out)
    lock = threading.Lock()
    counter = [0]
    late: list = []  # robots.txt に届かなかった自治体(実行の最後にもう一度試す。D-177)
    errors: list = []  # 調査中に例外が出た自治体(コード・名前・例外)。その自治体は保存しない(前回の結果が残る)

    def work(group, cfg=cfg):
        f = Fetcher(user_agent=build_user_agent(contact), proxy=proxy, min_interval=args.interval, max_bytes=8_000_000 if args.read_pdf else 5_000_000)
        hl = None
        try:
            for m in group:
                r = stored.get(m.code)
                fetcher, before = f, (0, 0)
                # JS描画のサイトは、ヘッドレスブラウザで取得する(handoff §2のフォールバック。D-117)
                if args.headless and r and r.get("site_profile", {}).get("rendering", {}).get("needs_headless"):
                    from .headless import HeadlessFetcher, HybridFetcher
                    hl = hl or HeadlessFetcher(build_user_agent(contact), min_interval=args.interval)
                    fetcher, before = HybridFetcher(f, hl), (hl.pages, hl.subrequests)
                try:
                    res = sv.survey_municipality(m, r, fetcher, spec, cfg)
                    if fetcher is not f:
                        res["run"]["headless"] = {"pages": hl.pages - before[0], "subrequests": hl.subrequests - before[1]}
                    sv.write_survey(out, res, m.prefecture_code)
                except Exception as exc:  # 1自治体の予期しない例外で、同じホストの残りの自治体と、シャードの終了まで失われないようにする(D-212)。保存済みの前回の結果は残る
                    with lock:
                        errors.append((m.code, m.name, f"{type(exc).__name__}: {exc}"[:200]))
                        print(f"::warning::調査中に例外: {m.code} {m.name}: {type(exc).__name__}: {exc}"[:300], flush=True)
                    continue
                with lock:
                    counter[0] += 1
                    if sv.needs_late_retry(res):
                        late.append(m)
                    print(f"[{counter[0]}/{len(sel)}] {m.code} {m.name}: {res['outcome']} found={res['found']} pages={res.get('pages_fetched', 0)} {res['failure_class']}".strip(), flush=True)
        finally:
            f.close()
            if hl is not None:
                hl.close()

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for fut in as_completed([ex.submit(work, g) for g in group_by_host(sel)]):
            fut.result()
    if late and args.late_retry_wait >= 0:
        # 一時的に不通だったかもしれない自治体だけ、しばらく待って最後にもう一度試す(D-177)。待つのは1回だけ。それでも届かなければ取得しない
        print(f"やり直しの回: robots.txt に届かなかった {len(late)} 自治体を {args.late_retry_wait:.0f} 秒待ってからもう一度試す", flush=True)
        time.sleep(args.late_retry_wait)
        retry_cfg = dataclasses.replace(cfg, late_retry=True)
        todo, late[:] = list(late), []
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            for fut in as_completed([ex.submit(work, g, retry_cfg) for g in group_by_host(todo)]):
                fut.result()
    if errors:
        print(f"::warning::例外で調べられなかった自治体 {len(errors)}: " + ", ".join(f"{c} {n}" for c, n, _ in errors[:20]), flush=True)
    return 0


def cmd_survey_summary(args) -> int:
    from . import survey as sv
    rows = sv.survey_rows(sv.load_surveys(Path(args.surveys), args.keyword, args.route))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"survey_{args.keyword}_{args.route}"
    if rows:
        with open(out / f"{stem}.csv", "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    text = sv.summary_markdown(rows, args.keyword)
    (out / f"{stem}.md").write_text(text, encoding="utf-8")
    print(text)
    return 0


def cmd_survey_merge(args) -> int:
    """実行結果の木を data/survey に重ねる。内容が変わっていないファイルは上書きしない(D-179)。"""
    from . import survey as sv
    n = sv.merge_survey_tree(Path(args.src), Path(args.dst))
    print(f"重ねた: 新規 {n['new']}、更新 {n['copied']}、変わらず(上書きしない) {n['unchanged']}、リクエスト記録(入れない) {n['skipped_requests']}")
    return 0


def cmd_survey_compliance(args) -> int:
    """リクエストの記録(_requests)から、取得ルールの遵守を集計して data/summary/compliance/<keyword>/<route>.json に書く(D-179)。"""
    from . import survey as sv
    base = Path(args.collected) / args.keyword / args.route / sv.REQUESTS_DIR
    recs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/*.json"))]
    if not recs:
        print(f"compliance {args.route}: リクエストの記録が無いので集計しない(前回の集計をそのまま残す)")
        return 0
    c = sv.compliance(recs)
    c["surveyed_on"] = datetime.date.today().isoformat()
    c["municipalities"] = len(recs)
    out = Path(args.out) / args.keyword
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{args.route}.json").write_text(json.dumps(c, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"compliance {args.route}: 自治体{len(recs)}、リクエスト{c['requests']}、間隔違反 {c['interval_violations']}/{c['timed_pairs']}、予約・ログインらしいURL {c['reservation_fetched']}")
    return 0


def _routes_of(args) -> list[str]:
    if getattr(args, "routes_file", None):
        return json.loads(Path(args.routes_file).read_text(encoding="utf-8"))["routes"]
    return args.routes



def _prefecture_code(master: str, arg: str | None) -> str:
    """都道府県名または2桁コードから2桁コードを返す。空なら全国(空文字)。"""
    if not arg:
        return ""
    if arg.isdigit():
        return arg.zfill(2)
    for m in mun.load(master):
        if m.prefecture_name == arg:
            return m.prefecture_code
    raise SystemExit(f"都道府県が見つかりません: {arg}")


def cmd_facility_registry(args) -> int:
    """保存済みの調査から、体育施設サイトの台帳を作る(D-186)。ネットワークには接続しない。"""
    from . import facility_sites as fs
    from . import survey as sv
    chosen: dict[str, dict] = {}
    for route in _routes_of(args):
        for s in sv.load_surveys(Path(args.surveys), args.keyword, route):
            chosen.setdefault(s["municipality"]["code"], s)
    reg = fs.build_registry(chosen[c] for c in sorted(chosen))
    fs.write_registry(Path(args.out), reg)
    crawl = [x for x in reg["sites"] if x["crawl"]]
    print(f"台帳 {args.out}: 自治体{len(chosen)}の調査から、ホスト{len(reg['sites'])}(巡回する施設・運営者 {len(crawl)}、除外した全国組織など {reg['denied_hosts']})。内訳 {reg['by_class']}")
    return 0


def cmd_facility_survey(args) -> int:
    """台帳の体育施設サイトを、ホスト単位で巡回する(D-186)。1ホストは1つの処理が順に取る(シャードはホスト名のハッシュ)ので、1ホスト1リクエスト/秒以下が全体で守れる。"""
    from . import facility_sites as fs
    from . import facility_survey as fv
    from . import survey as sv
    specs = [sv.KeywordSpec.load(k) for k in args.keywords]
    reg = fs.load_registry(Path(args.registry))
    pref = _prefecture_code(args.master, args.prefecture)
    sites = fs.select_sites(reg, pref, _shard(args.shard) or (0, 1), tuple(args.classes))
    cfg = fv.SiteConfig(route=args.route, max_entries=args.max_entries, max_pages_per_entry=args.max_pages_per_entry, max_pages_per_host=args.max_pages_per_host, depth=args.depth)
    proxy = os.environ.get("CRAWL_PROXY_URL") if args.use_proxy else None
    contact = os.environ.get("CRAWLER_CONTACT", DEFAULT_CONTACT)
    fetcher = Fetcher(user_agent=build_user_agent(contact), proxy=proxy, min_interval=args.interval)  # 全ホストで1つ。ホストごとの間隔を管理する
    lock = threading.Lock()
    counter = [0]

    def work(site):
        try:
            res = fv.survey_site(site, fetcher, specs, cfg)
        except Exception as exc:  # 1ホストの失敗でシャード全体を落とさない(D-196)。原因を記録して先へ進む
            res = fv.failed_site(site, specs, cfg, exc)
        fv.write_site(Path(args.out), res)
        with lock:
            counter[0] += 1
            print(f"[{counter[0]}/{len(sites)}] {site['host']}: {res['outcome']} pages={len([p for p in res['pages'] if p.get('fetched')])} hit={res['hit_keywords']} {res['failure_class']}".strip(), flush=True)

    try:
        with ThreadPoolExecutor(max_workers=args.workers) as ex:  # ホストごとに1つのタスク(同じホストを同時に取らない)
            for fut in as_completed([ex.submit(work, s) for s in sites]):
                fut.result()
    finally:
        fetcher.close()
    return 0


def cmd_facility_merge(args) -> int:
    from . import facility_survey as fv
    n = fv.merge_tree(Path(args.src), Path(args.dst))
    print(f"重ねた: 新規 {n['new']}、更新 {n['copied']}、変わらず(上書きしない) {n['unchanged']}、リクエスト記録(入れない) {n['skipped_requests']}")
    return 0


def cmd_facility_compliance(args) -> int:
    """リクエストの記録(collected)から、ホスト単位で取得ルールの遵守を集計する(D-186。P-1・P-2)。"""
    from . import facility_survey as fv
    c = fv.compliance(Path(args.collected), args.route)
    if not c["hosts"]:
        print(f"compliance {args.route}: リクエストの記録が無いので集計しない")
        return 0
    c["surveyed_on"] = datetime.date.today().isoformat()
    out = Path(args.out) / args.route
    out.mkdir(parents=True, exist_ok=True)
    (out / "compliance.json").write_text(json.dumps(c, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"compliance {args.route}: ホスト{c['hosts']}、リクエスト{c['requests']}、間隔違反 {c['interval_violations']}/{c['timed_pairs']}、予約・ログインらしいURL {c['reservation_fetched']}")
    return 0


def cmd_facility_export(args) -> int:
    """巡回した施設サイトの、ページの一覧(pages.csv)とホストの一覧(sites.csv。人が体育施設サイトかを確かめる欄つき)を書く。"""
    from . import facility_survey as fv
    sites = fv.load_sites(Path(args.sites), args.route)
    out = Path(args.sites) / args.route
    for name, rows in (("pages.csv", fv.page_rows(sites)), ("sites.csv", fv.site_rows(sites))):
        if rows:
            with open(out / name, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
    found = [s for s in sites if s.get("found")]
    print(f"施設サイト{len(sites)}、うちキーワードがあったサイト {len(found)}。ページ {len(fv.page_rows(sites))}行")
    return 0


def cmd_survey_export(args) -> int:
    """ワード調査の結果を、場所(施設)・イベント・その他のCSVに分けて書き出す。ワードのあったページ1件が1行。"""
    from . import survey as sv
    chosen: dict[str, dict] = {}
    for route in _routes_of(args):
        for s in sv.load_surveys(Path(args.surveys), args.keyword, route):
            chosen.setdefault(s["municipality"]["code"], s)
    groups = {"places": [], "events": [], "others": []}
    for code in sorted(chosen):
        for row in sv.export_rows(chosen[code]):
            groups[{"facility": "places", "event": "events"}.get(row["page_kind"], "others")].append(row)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with_cat = any("category" in r for rows in groups.values() for r in rows)  # 区分のあるワード(D-199)だけ、列を足す
    for name, rows in groups.items():
        with open(out / f"{args.keyword}_{name}.csv", "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=sv.EXPORT_COLUMNS + (["category"] if with_cat else []), restval="")
            w.writeheader()
            w.writerows(rows)
        print(f"{args.keyword}_{name}.csv: {len(rows)}行({len({r['municipality_code'] for r in rows})}自治体)")
    return 0


def _pdf_texts(args) -> list[dict]:
    from . import survey as sv
    recs: dict[str, dict] = {}
    for route in _routes_of(args):
        for r in sv.load_pdf_texts(Path(args.surveys), args.keyword, route):
            recs.setdefault(r["municipality"]["code"], r)
    return [recs[c] for c in sorted(recs)]


def cmd_pdf_index(args) -> int:
    """ワードのあったPDFの本文の一覧(CSV。本文は含めない)を書き出す(D-156)。本文は pdf-text で取り出す。"""
    from . import survey as sv
    rows = sv.pdf_text_index(_pdf_texts(args))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    cols = ["prefecture", "municipality_code", "municipality_name", "pdf_url", "title", "kind", "found_on", "pdf_pages", "ocr", "text_len", "truncated", "sha256", "fetched_at", "text_file"]
    with open(out / f"{args.keyword}_pdfs.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    print(f"{args.keyword}_pdfs.csv: {len(rows)}行({len({r['municipality_code'] for r in rows})}自治体)  OCR {sum(1 for r in rows if r['ocr'])}  先頭から切った {sum(1 for r in rows if r['truncated'])}")
    return 0


def _page_texts(args) -> list[dict]:
    from . import survey as sv
    recs: dict[str, dict] = {}
    for route in _routes_of(args):
        for r in sv.load_page_texts(Path(args.surveys), args.keyword, route):
            recs.setdefault(r["municipality"]["code"], r)
    return [recs[c] for c in sorted(recs)]


def cmd_page_index(args) -> int:
    """ワードがあったHTMLページの本文の一覧(CSV。本文は含めない)を書き出す(D-164)。本文は page-text で取り出す。"""
    from . import survey as sv
    rows = sv.page_text_index(_page_texts(args))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    cols = ["prefecture", "municipality_code", "municipality_name", "page_url", "title", "kind", "found_via", "external_host", "text_len", "truncated", "sha256", "fetched_at", "text_file"]
    with open(out / f"{args.keyword}_pages.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    print(f"{args.keyword}_pages.csv: {len(rows)}行({len({r['municipality_code'] for r in rows})}自治体)  外部サイト {sum(1 for r in rows if r['external_host'])}  先頭から切った {sum(1 for r in rows if r['truncated'])}")
    return 0


def cmd_page_text(args) -> int:
    """保存したHTMLページの本文を取り出して表示する(D-164)。--code(自治体コード)か --url(URLの一部)で絞る。"""
    n = 0
    for r in _page_texts(args):
        if args.code and r["municipality"]["code"] != args.code:
            continue
        for p in r["pages"]:
            if args.url and args.url not in p["url"]:
                continue
            n += 1
            print(f"===== {r['municipality']['prefecture']} {r['municipality']['name']} ({r['municipality']['code']}) [{p['kind']}] {p['title']}\n{p['url']}  文字数={p['text_len']}{'(先頭から切った)' if p['truncated'] else ''}\n")
            print(p["text"] if not args.max_chars else p["text"][: args.max_chars])
            print()
    if not n:
        print("該当するページがありません", file=sys.stderr)
        return 1
    return 0


def cmd_pdf_text(args) -> int:
    """保存したPDFの本文を取り出して表示する(D-156)。--code(自治体コード)か --url(PDFのURLの一部)で絞る。"""
    n = 0
    for r in _pdf_texts(args):
        if args.code and r["municipality"]["code"] != args.code:
            continue
        for p in r["pdfs"]:
            if args.url and args.url not in p["url"]:
                continue
            n += 1
            print(f"===== {r['municipality']['prefecture']} {r['municipality']['name']} ({r['municipality']['code']}) [{p['kind']}] {p['title']}\n{p['url']}  ページ数={p['pdf_pages']} OCR={'あり' if p['ocr'] else 'なし'} 文字数={p['text_len']}{'(先頭から切った)' if p['truncated'] else ''}\n")
            print(p["text"] if not args.max_chars else p["text"][: args.max_chars])
            print()
    if not n:
        print("該当するPDFがありません", file=sys.stderr)
        return 1
    return 0


def cmd_extract(args) -> int:
    """ワード調査で見つかった『場所(施設)』のページを取得し直し、施設の名前・住所・電話番号・問い合わせ先を取り出す(D-124)。"""
    from . import extract as ex
    from . import survey as sv
    _, sel = _select(args)
    spec = sv.KeywordSpec.load(args.keywords)
    chosen: dict[str, dict] = {}
    for route in _routes_of(args):
        for s_ in sv.load_surveys(Path(args.surveys), spec.name, route):
            chosen.setdefault(s_["municipality"]["code"], s_)
    pages = {code: [r for r in sv.export_rows(s_) if r["page_kind"] == "facility" and r["found_via"] not in PDF_FOUND_VIA] for code, s_ in chosen.items()}
    proxy = os.environ.get("CRAWL_PROXY_URL") if args.use_proxy else None
    contact = os.environ.get("CRAWLER_CONTACT", DEFAULT_CONTACT)
    cfg = ex.ExtractConfig(route=args.route, max_pages=args.max_pages)
    out = Path(args.out)
    todo = [m for m in sel if pages.get(m.code)]
    lock = threading.Lock()
    counter = [0]

    def work(group):
        f = Fetcher(user_agent=build_user_agent(contact), proxy=proxy, min_interval=args.interval)
        hl = None
        try:
            for m in group:
                fetcher = f
                if args.headless and chosen[m.code]["run"].get("headless"):
                    from .headless import HeadlessFetcher, HybridFetcher
                    hl = hl or HeadlessFetcher(build_user_agent(contact), min_interval=args.interval)
                    fetcher = HybridFetcher(f, hl)
                rec = ex.extract_municipality(m, [{"page_url": r["page_url"], "page_title": r["page_title"], "matched_text": r["matched_text"]} for r in pages[m.code]], fetcher, spec, cfg)
                ex.write_extract(out, rec, m.prefecture_code)
                with lock:
                    counter[0] += 1
                    n = sum(1 for p_ in rec["pages"] if p_.get("items"))
                    print(f"[{counter[0]}/{len(todo)}] {m.code} {m.name}: {rec['outcome']} pages={len(rec['pages'])} with_items={n} {rec['failure_class']}".strip(), flush=True)
        finally:
            f.close()
            if hl is not None:
                hl.close()

    with ThreadPoolExecutor(max_workers=args.workers) as exr:
        for fut in as_completed([exr.submit(work, g) for g in group_by_host(todo)]):
            fut.result()
    return 0


def cmd_extract_export(args) -> int:
    from . import extract as ex
    rows = []
    for route in args.extract_routes:
        for rec in ex.load_extracts(Path(args.extracts), args.keyword, route):
            rows += ex.detail_rows(rec)
    rows.sort(key=lambda r: (r["municipality_code"], r["page_url"], r["facility_name"]))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / f"{args.keyword}_places_detail.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ex.DETAIL_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    n = len(rows)
    print(f"{args.keyword}_places_detail.csv: {n}行({len({r['municipality_code'] for r in rows})}自治体)  住所あり {sum(1 for r in rows if r['address'])}  電話あり {sum(1 for r in rows if r['phone'])}  問い合わせ先の電話あり {sum(1 for r in rows if r['inquiry_phone'])}")
    return 0


def cmd_events(args) -> int:
    """ワード調査で見つかった『イベント』のページを取得し直し、イベントの名称・開催日・会場・申込・問い合わせ先などを取り出す(D-137)。"""
    from . import events as evm
    from . import survey as sv
    _, sel = _select(args)
    spec = sv.KeywordSpec.load(args.keywords)
    chosen: dict[str, dict] = {}
    pages: dict[str, dict[str, dict]] = {}
    for route in _routes_of(args):
        for s_ in sv.load_surveys(Path(args.surveys), spec.name, route):
            code = s_["municipality"]["code"]
            chosen.setdefault(code, s_)
            # 複数のrouteの『イベント』のページを合わせる(同じURLは1つ。探索と、ワード調査のついでに見つけたページの両方を取り出す)
            for r in sv.export_rows(s_):
                if r["page_kind"] == "event" and r["found_via"] not in PDF_FOUND_VIA:
                    pages.setdefault(code, {}).setdefault(r["page_url"], r)
    pages = {code: list(rs.values()) for code, rs in pages.items()}
    proxy = os.environ.get("CRAWL_PROXY_URL") if args.use_proxy else None
    contact = os.environ.get("CRAWLER_CONTACT", DEFAULT_CONTACT)
    cfg = evm.EventsConfig(route=args.route, max_pages=args.max_pages)
    out = Path(args.out)
    todo = [m for m in sel if pages.get(m.code)]
    lock = threading.Lock()
    counter = [0]

    def work(group):
        f = Fetcher(user_agent=build_user_agent(contact), proxy=proxy, min_interval=args.interval)
        hl = None
        try:
            for m in group:
                fetcher = f
                if args.headless and chosen[m.code]["run"].get("headless"):
                    from .headless import HeadlessFetcher, HybridFetcher
                    hl = hl or HeadlessFetcher(build_user_agent(contact), min_interval=args.interval)
                    fetcher = HybridFetcher(f, hl)
                rec = evm.events_municipality(m, [{"page_url": r["page_url"], "page_title": r["page_title"], "matched_text": r["matched_text"]} for r in pages[m.code]], fetcher, spec, cfg)
                evm.write_events(out, rec, m.prefecture_code)
                with lock:
                    counter[0] += 1
                    n = sum(len(p_.get("events", [])) for p_ in rec["pages"])
                    print(f"[{counter[0]}/{len(todo)}] {m.code} {m.name}: {rec['outcome']} pages={len(rec['pages'])} events={n} {rec['failure_class']}".strip(), flush=True)
        finally:
            f.close()
            if hl is not None:
                hl.close()

    with ThreadPoolExecutor(max_workers=args.workers) as exr:
        for fut in as_completed([exr.submit(work, g) for g in group_by_host(todo)]):
            fut.result()
    return 0


def cmd_events_export(args) -> int:
    from . import events as evm
    rows = []
    for route in args.events_routes:
        for rec in evm.load_events(Path(args.events), args.keyword, route):
            rows += evm.event_rows(rec)
    rows.sort(key=lambda r: (r["municipality_code"], r["page_url"], r["date_start"], r["event_name"]))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / f"{args.keyword}_events_detail.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=evm.EVENT_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    n = len(rows)
    print(f"{args.keyword}_events_detail.csv: {n}行({len({r['municipality_code'] for r in rows})}自治体)  開催日あり {sum(1 for r in rows if r['date_start'])}  会場あり {sum(1 for r in rows if r['venue'])}  期間内 {sum(1 for r in rows if r['period'] == '期間内')}")
    return 0


def cmd_survey_national(args) -> int:
    """複数routeのワード調査を1つにまとめる(同じ自治体は、先に指定したrouteの結果を使う)。都道府県別の表も出す。"""
    from collections import Counter
    from . import survey as sv
    chosen: dict[str, dict] = {}
    source: dict[str, str] = {}
    for route in _routes_of(args):
        for s in sv.load_surveys(Path(args.surveys), args.keyword, route):
            code = s["municipality"]["code"]
            if code not in chosen:
                chosen[code], source[code] = s, route
    rows = sv.survey_rows(list(chosen.values()))
    for r in rows:
        r["route"] = source[r["municipality_code"]]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"survey_{args.keyword}_national"
    rows.sort(key=lambda r: r["municipality_code"])
    with open(out / f"{stem}.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    by_pref: dict[str, list[dict]] = {}
    for r in rows:
        by_pref.setdefault(r["prefecture"], []).append(r)
    lines = [f"# ワード調査 全国まとめ (keyword: {args.keyword})", "", f"- 対象: {len(rows)}自治体(政令市の区を除く)",
             f"- 調査できた: {sum(1 for r in rows if r['outcome'] == 'surveyed')}", f"- ワードがあった: {sum(1 for r in rows if r['found'])}",
             "- outcome別: " + "、".join(f"{k} {v}" for k, v in sorted(Counter(r["outcome"] for r in rows).items())), "",
             "| 都道府県 | 対象 | 調査できた | ワードあり | 割合(調査できた中) | 入口なし | 取得失敗 |", "|---|---|---|---|---|---|---|"]
    for pref, rs in by_pref.items():
        sv_n = sum(1 for r in rs if r["outcome"] == "surveyed")
        f_n = sum(1 for r in rs if r["found"])
        lines.append(f"| {pref} | {len(rs)} | {sv_n} | {f_n} | {f_n / sv_n:.0%} |" .replace("| |", "| - |") if sv_n else f"| {pref} | {len(rs)} | 0 | 0 | - |")
        lines[-1] += f" {sum(1 for r in rs if r['outcome'] == 'no_seed')} | {sum(1 for r in rs if r['outcome'] == 'fetch_failed')} |"
    (out / f"{stem}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:8]))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="localgov-crawler")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_select(sp):
        sp.add_argument("--master", default=str(mun.DEFAULT_MASTER))
        sp.add_argument("--prefecture", help="都道府県名または2桁コード")
        sp.add_argument("--code", action="append", help="自治体コード(複数指定可)")
        sp.add_argument("--shard", help="i/n 形式(例: 0/4)")
        sp.add_argument("--scope", choices=["municipality", "designated_city_ward", "prefecture"], help="municipality=区を除く / designated_city_ward=政令市の区のみ / prefecture=都道府県(--master data/input/prefectures_master.csv と組み合わせる。D-201)")

    sp = sub.add_parser("list"); add_select(sp); sp.set_defaults(fn=cmd_list)
    sp = sub.add_parser("run"); add_select(sp)
    sp.add_argument("--route", default="local", help="取得経路ラベル(actions_direct / proxy / local)")
    sp.add_argument("--out", default="data/results")
    sp.add_argument("--workers", type=int, default=4)
    sp.add_argument("--interval", type=float, default=1.0, help="同一ホストへの最小リクエスト間隔(秒)")
    sp.add_argument("--compact", action="store_true", help="軽量形式で保存(インデント無しの1行JSON。リンク一覧は残す。全国実行用、D-062/D-065)")
    sp.add_argument("--use-proxy", action="store_true", help="環境変数 CRAWL_PROXY_URL 経由で取得")
    sp.add_argument("--save-html", help="トップページHTML原本の保存先(リポジトリ外・gitignore対象を推奨)")
    sp.set_defaults(fn=cmd_run)
    sp = sub.add_parser("merge-db")
    sp.add_argument("--master", default=str(mun.DEFAULT_MASTER)); sp.add_argument("--prefecture")
    sp.add_argument("--results", default="data/results"); sp.add_argument("--route", required=True); sp.add_argument("--db", default="out/crawl.sqlite")
    sp.set_defaults(fn=cmd_merge_db)
    sp = sub.add_parser("summarize")
    sp.add_argument("--results", default="data/results"); sp.add_argument("--route", required=True); sp.add_argument("--out", default="data/summary")
    sp.set_defaults(fn=cmd_summarize)
    sp = sub.add_parser("evaluate")
    sp.add_argument("--results", default="data/results"); sp.add_argument("--route", required=True); sp.add_argument("--truth", required=True)
    sp.set_defaults(fn=cmd_evaluate)
    sp = sub.add_parser("compare")
    sp.add_argument("--results", default="data/results"); sp.add_argument("routes", nargs="+")
    sp.set_defaults(fn=cmd_compare)

    sp = sub.add_parser("review-list")
    sp.add_argument("--master", default=str(mun.DEFAULT_MASTER)); sp.add_argument("--results", default="data/results")
    sp.add_argument("--out", default="data/review/v11"); sp.add_argument("routes", nargs="+")
    sp.set_defaults(fn=cmd_review_list)

    sp = sub.add_parser("redecide")
    sp.add_argument("--results", default="data/results"); sp.add_argument("--out", default="data/results")
    sp.add_argument("--route", required=True); sp.add_argument("--rules", default="v12.1")
    sp.add_argument("--from-routes", nargs="+", required=True); sp.add_argument("--compact", action="store_true")
    sp.set_defaults(fn=cmd_redecide)

    sp = sub.add_parser("survey"); add_select(sp)
    sp.add_argument("--from-route", required=True, help="入口にするハブ判定の結果のroute(例: redecide_v12_1)")
    sp.add_argument("--keywords", required=True, help="ワードの設定ファイル(config/keywords/*.json)")
    sp.add_argument("--route", default="local", help="この調査の実行ラベル(結果の保存先)")
    sp.add_argument("--results", default="data/results"); sp.add_argument("--out", default="data/survey")
    sp.add_argument("--max-pages", type=int, default=200); sp.add_argument("--depth", type=int, default=2)
    sp.add_argument("--workers", type=int, default=4); sp.add_argument("--interval", type=float, default=1.0)
    sp.add_argument("--use-proxy", action="store_true")
    sp.add_argument("--headless", action="store_true", help="JS描画のサイト(needs_headless)をヘッドレスブラウザで取得する(要 playwright)")
    sp.add_argument("--follow-external", action="store_true", help="スポーツ関連のページからリンクされた外部サイト(協会・指定管理者など)を少しだけ見る(D-161。ロボットファイルを確認し、1ホスト1リクエスト/秒以下)")
    sp.add_argument("--save-text", action="store_true", help="ワードがあったHTMLページの本文(文字に起こしたもの。表は1行ずつ)を保存する(D-164。HTML原本は保存しない)")
    sp.add_argument("--max-pdfs", type=int, default=20, help="1自治体で読むPDFの数(--read-pdf のとき)")
    sp.add_argument("--ocr-pdf", action="store_true", help="画像だけのPDFをOCRで読む(D-149。--read-pdf が前提。tesseract か rapidocr が必要)")
    sp.add_argument("--read-pdf", action="store_true", help="スポーツ関連のページから出るPDFを読む(D-144。要 pypdfium2 か pypdf)")
    sp.add_argument("--event-focus", action="store_true", help="イベント専用の探索(D-141): イベント・お知らせ・カレンダーを入口にし、イベントのページを優先する")
    sp.add_argument("--late-retry-wait", type=float, default=180.0, help="実行の最後に、robots.txt に届かなかった自治体だけをもう一度試すまでの待ち(秒。D-177)。負の値でやり直さない")
    sp.set_defaults(fn=cmd_survey)

    sp = sub.add_parser("facility-registry")
    sp.add_argument("--surveys", default="data/survey"); sp.add_argument("--keyword", required=True)
    sp.add_argument("--routes", nargs="+"); sp.add_argument("--routes-file")
    sp.add_argument("--out", default="data/facility_sites/registry.json")
    sp.set_defaults(fn=cmd_facility_registry)

    sp = sub.add_parser("facility-survey")
    sp.add_argument("--master", default=str(mun.DEFAULT_MASTER)); sp.add_argument("--prefecture", help="都道府県名または2桁コード。空なら全国")
    sp.add_argument("--shard", help="i/n 形式。ホスト名のハッシュで分ける")
    sp.add_argument("--registry", default="data/facility_sites/registry.json")
    sp.add_argument("--keywords", nargs="+", required=True, help="ワードの設定ファイル(config/keywords/*.json)。複数指定可")
    sp.add_argument("--route", default="local"); sp.add_argument("--out", default="data/facility_sites")
    sp.add_argument("--workers", type=int, default=8); sp.add_argument("--interval", type=float, default=1.0)
    sp.add_argument("--max-entries", type=int, default=10); sp.add_argument("--max-pages-per-entry", type=int, default=25); sp.add_argument("--max-pages-per-host", type=int, default=100)
    sp.add_argument("--depth", type=int, default=2); sp.add_argument("--use-proxy", action="store_true")
    sp.add_argument("--classes", nargs="+", default=["facility", "operator"], choices=["facility", "operator", "association", "other"], help="巡回する台帳のクラス(既定は施設と運営者。協会を足すときは association)")
    sp.set_defaults(fn=cmd_facility_survey)

    sp = sub.add_parser("facility-merge")
    sp.add_argument("--src", default="collected"); sp.add_argument("--dst", default="data/facility_sites")
    sp.set_defaults(fn=cmd_facility_merge)

    sp = sub.add_parser("facility-compliance")
    sp.add_argument("--collected", default="collected"); sp.add_argument("--route", required=True); sp.add_argument("--out", default="data/facility_sites")
    sp.set_defaults(fn=cmd_facility_compliance)

    sp = sub.add_parser("facility-export")
    sp.add_argument("--sites", default="data/facility_sites"); sp.add_argument("--route", required=True)
    sp.set_defaults(fn=cmd_facility_export)

    sp = sub.add_parser("survey-merge")
    sp.add_argument("--src", default="collected"); sp.add_argument("--dst", default="data/survey")
    sp.set_defaults(fn=cmd_survey_merge)

    sp = sub.add_parser("survey-compliance")
    sp.add_argument("--collected", default="collected"); sp.add_argument("--keyword", required=True); sp.add_argument("--route", required=True)
    sp.add_argument("--out", default="data/summary/compliance")
    sp.set_defaults(fn=cmd_survey_compliance)

    sp = sub.add_parser("survey-summary")
    sp.add_argument("--surveys", default="data/survey"); sp.add_argument("--keyword", required=True); sp.add_argument("--route", required=True)
    sp.add_argument("--out", default="data/summary")
    sp.set_defaults(fn=cmd_survey_summary)

    sp = sub.add_parser("survey-national")
    sp.add_argument("--surveys", default="data/survey"); sp.add_argument("--keyword", required=True)
    sp.add_argument("--routes", nargs="+", help="優先順(先に書いたrouteの結果を使う)")
    sp.add_argument("--routes-file", help="routeの優先順を書いたファイル(config/survey_sets/*.json)")
    sp.add_argument("--out", default="data/summary")
    sp.set_defaults(fn=cmd_survey_national)

    sp = sub.add_parser("extract"); add_select(sp)
    sp.add_argument("--keywords", required=True); sp.add_argument("--routes", nargs="+"); sp.add_argument("--routes-file")
    sp.add_argument("--surveys", default="data/survey"); sp.add_argument("--route", default="local", help="この抽出の実行ラベル")
    sp.add_argument("--out", default="data/extract"); sp.add_argument("--max-pages", type=int, default=60)
    sp.add_argument("--workers", type=int, default=4); sp.add_argument("--interval", type=float, default=1.0)
    sp.add_argument("--use-proxy", action="store_true"); sp.add_argument("--headless", action="store_true")
    sp.set_defaults(fn=cmd_extract)
    sp = sub.add_parser("events"); add_select(sp)
    sp.add_argument("--keywords", required=True); sp.add_argument("--routes", nargs="+"); sp.add_argument("--routes-file")
    sp.add_argument("--surveys", default="data/survey"); sp.add_argument("--route", default="local", help="この抽出の実行ラベル")
    sp.add_argument("--out", default="data/events"); sp.add_argument("--max-pages", type=int, default=60)
    sp.add_argument("--workers", type=int, default=4); sp.add_argument("--interval", type=float, default=1.0)
    sp.add_argument("--use-proxy", action="store_true"); sp.add_argument("--headless", action="store_true")
    sp.set_defaults(fn=cmd_events)

    sp = sub.add_parser("extract-export")
    sp.add_argument("--extracts", default="data/extract"); sp.add_argument("--keyword", required=True)
    sp.add_argument("--extract-routes", nargs="+", required=True); sp.add_argument("--out", default="data/export")
    sp.set_defaults(fn=cmd_extract_export)
    sp = sub.add_parser("events-export")
    sp.add_argument("--events", default="data/events"); sp.add_argument("--keyword", required=True)
    sp.add_argument("--events-routes", nargs="+", required=True); sp.add_argument("--out", default="data/export")
    sp.set_defaults(fn=cmd_events_export)

    sp = sub.add_parser("survey-export")
    sp.add_argument("--surveys", default="data/survey"); sp.add_argument("--keyword", required=True)
    sp.add_argument("--routes", nargs="+"); sp.add_argument("--routes-file")
    sp.add_argument("--out", default="data/export")
    sp.set_defaults(fn=cmd_survey_export)

    sp = sub.add_parser("pdf-index")
    sp.add_argument("--surveys", default="data/survey"); sp.add_argument("--keyword", required=True)
    sp.add_argument("--routes", nargs="+"); sp.add_argument("--routes-file")
    sp.add_argument("--out", default="data/export")
    sp.set_defaults(fn=cmd_pdf_index)

    sp = sub.add_parser("page-index")
    sp.add_argument("--surveys", default="data/survey"); sp.add_argument("--keyword", required=True)
    sp.add_argument("--routes", nargs="+"); sp.add_argument("--routes-file")
    sp.add_argument("--out", default="data/export")
    sp.set_defaults(fn=cmd_page_index)

    sp = sub.add_parser("page-text")
    sp.add_argument("--surveys", default="data/survey"); sp.add_argument("--keyword", required=True)
    sp.add_argument("--routes", nargs="+"); sp.add_argument("--routes-file")
    sp.add_argument("--code"); sp.add_argument("--url"); sp.add_argument("--max-chars", type=int, default=0)
    sp.set_defaults(fn=cmd_page_text)

    sp = sub.add_parser("pdf-text")
    sp.add_argument("--surveys", default="data/survey"); sp.add_argument("--keyword", required=True)
    sp.add_argument("--routes", nargs="+"); sp.add_argument("--routes-file")
    sp.add_argument("--code"); sp.add_argument("--url"); sp.add_argument("--max-chars", type=int, default=0)
    sp.set_defaults(fn=cmd_pdf_text)

    sp = sub.add_parser("ward-report")
    sp.add_argument("--master", default=str(mun.DEFAULT_MASTER)); sp.add_argument("--results", default="data/results")
    sp.add_argument("--out", default="data/summary"); sp.add_argument("--ward-routes", nargs="+", required=True)
    sp.add_argument("--parent-routes", nargs="+", required=True)
    sp.set_defaults(fn=cmd_ward_report)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
