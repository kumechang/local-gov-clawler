# 仕様(確定分)

出典: `docs/handoff.md`(設計資料)+ `docs/decisions.md`。矛盾する場合は decisions.md が新しい。

## 目的とスコープ
- 全自治体Webサイトの**浅い構造解析**。トップ、robots.txt、サイトマップ、トップから2階層程度まで。
- ジャンル別の入口(ハブ)ページ候補への到達まで。最初のジャンルは `sports_facility`(スポーツ施設・公共グラウンド)で、構造解析の受け入れテストの物差し。
- 施設情報の抽出(グラウンドゴルフ可否など)は後続フェーズ。

## 非目標
全ページクロール / 予約システム / CAPTCHA・WAF突破 / robots禁止パスの取得 / 複数IP分散によるレート制限回避 / DOM構造の保存 / ページ本文の転載。

## 取得ルール
robots.txt遵守、1ホスト1req/秒以下、UAに連絡先、自治体単位の並列、WAFで弾かれたら`fetch_failed`(理由つき)で終了、規約でクロール禁止のサイトは対象外。

## 入力
`data/input/municipalities_master.csv`(1,918行 = 市区町村1,747 + 政令市の区171)。主な列: 地方公共団体コード、名称、`official_website_url`、`xml_sitemap_url` / `xml_sitemap_candidate_url`。

`data/input/prefectures_master.csv`(都道府県の台帳。D-201。パイロット3行。列は同じで `record_scope=prefecture`、コードは下3桁000の5桁)。市区町村の台帳とは別ファイルで、`--master` で指したときだけ使う(`prefecture-sites.yml`)。

## 1自治体の処理(`pipeline.analyze`)
1. robots.txt取得・解釈 → 2. トップページ取得(リダイレクト先・ステータス・所要時間) → 3. JS描画要否判定(本文もリンクも少なく画像も少ない場合のみ) → 4. 同一サイトのリンク抽出(文言・URL・領域。画像のみのリンクはファイル名を仮ラベルに) + メニュー区分の検出 → 5. サイトマップ(robots記載 → CSVの候補 → /sitemap.xml の順に最大3件試行、indexは子5件まで)→ 件数・lastmod分布・トップレベルパス別件数 → 6. CMS推定(generator/HTML/URL形式のシグネチャ) → 7. ハブ探索 → 8. 判定。

### ハブ探索(`pipeline._find_hub` / `hub.py`)
- **候補の採点**: リンク文言(NFKC正規化)をスポーツ語(スポーツ施設・体育施設・運動施設など)、探索語(施設を探す・町の施設など)、大分類(教育・文化・くらしなど)、サイトマップページで採点。お知らせ記事らしい文言は取得も採用もしない。
- **1段目**: スコア2以上の候補を上位6件まで取得し、施設名リンク(体育館・グラウンド・プール等)の数とtitle/h1で再採点。ページ内のリンクを2段目の候補にする。
- **2段目**: 2段目の候補のうち有望なもの(スコア5以上)を上位3件まで取得して再採点。
- **深さ3の記録**: 2段目のページ内のリンクも候補として記録する(取得はしない)。
- **ラベルの種類**: 専用(スポーツ・体育など)/ 複合(観光・文化・スポーツなど)/ 汎用(公共施設一覧など)/ 大分類(教育・くらしなど)。
- **3段目の確認**: 深さ3の候補のうち、専用ラベルでスコア8以上のものを最大2件取得して施設名リンクを確認する。
- **強いラベル優先**: スポーツ施設/体育施設/運動施設を含むラベルを、「スポーツ」だけ等の弱いラベルより先に評価する。
- **採用(精度優先)**: ページを取得して施設名リンクを確認できた候補だけ。専用ラベルは施設名リンク2件以上(1件だけのページは一段上のカテゴリであることが多い)。複合ラベルは強い語(スポーツ施設等)を含み3件以上。汎用ラベルは3件以上(専用ページが無いときのみ、`quality=generic`)。大分類・サイトマップ・お知らせ記事は採用しない。専用ラベルのうち浅い(トップに近い)ものを選び、同じ深さの次点との差が4未満なら `hub_multiple`。ページ未確認で有望な候補だけがあるときも `hub_multiple`。
- リクエスト上限は1自治体30件。robotsで禁止されたパスは候補から除外する。
- 一時的な失敗(408/429/5xx/タイムアウト/接続リセット)は1回だけ再試行。

## 出力(`data/results/<route>/<pref>/<code>.json`、schema_version=1)
`municipality` / `run` / `outcome` / `failure_class` / `needs_review` / `ai_needed` / `site_profile`(robots, top, rendering, sitemap, cms, fetch_method, used_proxy) / `nav_links` / `menu_labels` / `genre_entrypoints`(decision, selected, candidates, blocked_by_robots) / `requests`。
判定の出所は `provenance`(auto / ai / manual)。現状はauto のみ。

### outcome
| outcome | 意味 | 次の扱い |
|---|---|---|
| hub_selected | ハブ候補が1つに絞れた(スコア≥8 かつ次点との差≥4、または唯一) | 完了(auto) |
| hub_multiple | 候補が複数で絞れない | AI判定へ(`ai_needed`) |
| hub_not_found | 候補なし | AI判定へ(`ai_needed`) |
| needs_headless | 本文が空に近くJS描画が必要そう | ヘッドレス取得へ(未実装) |
| fetch_failed | 取得できなかった | `failure_class` で原因別に手動確認/プロキシ検討 |
| robots_blocked | トップページがrobotsで禁止 | 対象外 |
| no_url | マスタに公式URLがない(5件) | 手動で補完 |

### failure_class
`timeout` / `dns` / `tls` / `conn_refused` / `conn_reset` / `connect_error` / `proxy_error` / `too_many_redirects` / `http_403` / `http_404` / `http_429` / `http_4xx` / `http_5xx` / `robots_unreachable` / `other`

## データモデル(handoff §5との対応)
- municipalities / site_profiles / genre_entrypoints / nav_links → JSONの各セクション。`merge-db` でSQLiteを生成(派生物)。
- pages(生データ層)・extractions(構造化層)は後続フェーズ。未作成。

## 受け入れテスト(暫定)
奈良県で、目視の正解データ10件に対し、ハブ候補上位5件への到達率 **8割**(handoff §9。ユーザーと調整可)。測り方は `data/ground_truth/README.md`。

## 計測する指標
outcome別件数 / プログラムのみで確定できた割合 / AIに回る件数 / 1自治体あたりリクエスト数・所要時間 / ヘッドレス要の割合 / route間の失敗率(`localgov-crawler compare`)。

## コマンド
```
localgov-crawler list      --prefecture 奈良県
localgov-crawler run       --prefecture 奈良県 --route local            # 結果は data/results/local/29/*.json
localgov-crawler run       ... --route proxy --use-proxy                # CRAWL_PROXY_URL 必須
localgov-crawler summarize --route local                                # data/summary/local.{json,md}
localgov-crawler evaluate  --route local --truth data/ground_truth/sports_hub_nara.csv
localgov-crawler compare   actions_direct proxy local
localgov-crawler merge-db  --route local --db out/crawl.sqlite
```
GitHub Actions: `crawl` ワークフローを手動実行(`.github/workflows/crawl.yml`)。

## ジャンルと施設一覧の階層について(2026-10-15 ユーザー指摘)
自治体ごとに、スポーツ施設を「スポーツ施設一覧」として専用にまとめているところと、「公共施設一覧」にまとめているところがある。両者は固定の親子関係ではない。そのため、スポーツ専用の一覧があればそれを(`quality=specific`)、無ければ汎用の施設一覧を(`quality=generic`)入口とし、他ジャンルの入口も別々に探す。


## 自動クロール(マージをきっかけにした実行、D-056)
`main` に `src/**` か `config/auto_crawl.json` の変更がマージされると、`auto-crawl` ワークフローが `config/auto_crawl.json` の `targets`(県と route)を `crawl` ワークフローで実行し、結果を `main` にコミットする。
- コードを変えたら、`config/auto_crawl.json` の route を新しい名前に更新する(結果がある route は実行されない)
- 止める: `enabled: false`、またはコミットメッセージに `[skip crawl]`
- 手動実行: Actions の `auto-crawl`(設定どおり)または `crawl`(県・routeを指定)

## 全国実行用の軽量形式(D-062)・範囲指定(D-063)
- `localgov-crawler run --compact`: インデントなしの1行JSONで保存する(`run.compact=true`)。`nav_links`(トップページ内のaタグのリンク文言・URL・領域。同一サイト内、最大400件、画像のみのリンクはalt/ファイル名)は**残す**(D-065)。
- `list/run --scope municipality|designated_city_ward`: 政令市の区(171件)を除く/区のみ。
- `config/auto_crawl.json` の各 target は `scope`(省略可)と `compact`(省略可、既定false)を持てる。`crawl` ワークフローにも同名の入力がある。

## 「一覧ページ」の人間の判断基準(2026-10-16 ユーザー、D-075)
人間は次の2点で一覧と判断する: ①リスト形式になっている(人間が見て)、②体育館・グラウンド・広場など、運動を連想する施設がいくつか並んでいる。
現行の近似: 施設名の語を含むaタグリンクの数(`facility_link_count`)。リンクでない本文の施設語は診断(`body_terms`)のみで、判定には使っていない。

## 施設の数え方(v10、D-079)
`hub.page_features` が、候補ページの「施設の数」(`facility_link_count`)を返す。リンクと、リスト/表の項目(li・dt・dd・td・th)の文字から、施設語(`FACILITY_NAME`)を含むものを集め、施設名(先頭の【…】を除き、最後の施設語まで)で重複をまとめる。強いお知らせ語(`STRONG_NEWS`)を含むものは数えない。弱い語(`SOFT_NOISE`)を含むものは、きれいな施設名が2件以上あるか、合計3件以上のときに数える。
## 規則R(v10、D-080)
`hub.ascend`: 確定した(または1位の)ページが `sports_other` で、1つ上の階層(`parent_check`)の題名が専用ラベルかつ施設2件以上なら、親ページを採る。

## v11の数え方と順序(D-083)
`page_features(rich)`: 専用ラベル(sports_pure)と強い語を含む複合ラベルのページだけ rich(本文の項目・弱いお知らせ語・同じ施設は1件)。それ以外は v9 のリンクだけの数え方。`decide`: 専用ラベル → 強いラベル → 浅い → スコアの順。

## v12.1 同点のタイブレーク(D-103/D-104)
`hub.decide` で同点(同じ深さで、スコア差が MARGIN 未満)になったとき、`hub.break_tie` が順に絞る。1件に絞れなければ hub_multiple のまま。同点でない自治体の判定は変えない。
- T4: 『…について』を含むラベルは、含まない候補があれば除く
- T1: 名前に『一覧』がある sports_pure/sports_other だけを残す(複合ラベルの『…連絡先一覧』は対象外)
- T2: 強いラベル(スポーツ施設・体育施設・運動施設)の sports_pure の候補が、他のすべての候補の親(URLのディレクトリ)なら、その親を採る。『スポーツ』だけの親は対象外(D-105)
- T3(`hub.ascend`): hub_multiple で、同点の上位2件がどちらも1つの施設の名前(『・』を含まない)のとき、1つ上のページが汎用ラベル(公共施設利用案内 など)で施設リンク3件以上なら、それを採る(quality=generic)。予約・申込のタイトルは除く
- 同じページ(http/https・www・末尾スラッシュ・index.html だけが違う)は、候補を1件にまとめる
- `localgov-crawler redecide`: 保存済みの結果から判定だけをやり直す(サイトには接続しない)

## ワード調査(D-106/D-107)
`localgov-crawler survey --from-route <ハブ判定のroute> --keywords config/keywords/<名前>.json --route <実行ラベル>`。入口(確定ページ・上位候補・ナビのスポーツ/イベント)から同じサイトを2階層まで、取得は1自治体200ページまで。結果は `data/survey/<keyword>/<route>/<都道府県>/<自治体>.json`(1行JSON)。主な項目: `found`(ワードがあったか)、`hit_roles`、`pages[]`(url・role・hit・snippets)、`nav_hits`、`pdf_link_hits`、`outcome`(surveyed / no_seed / no_url / fetch_failed)。集計は `survey-summary`(`data/summary/survey_<keyword>_<route>.{csv,md}`)。**リクエストの記録(`requests`)は調査のJSONに入れず**(`_requests/` に別に書くが `.gitignore`。実行のartifactのみ)、取得ルールの遵守は `survey-compliance` が `data/summary/compliance/<keyword>/<route>.json` に集計する(D-179)。`survey-merge` は、内容(時刻・所要時間などを除く)が変わっていないファイルを上書きしないので、`run.finished_at`・本文の `fetched_at`・`surveyed_at` は『内容が最後に変わった(または初めて見つかった)時刻』を指す。`robots_unreachable` の自治体は、シャードの最後にもう一度試す(`--late-retry-wait`、D-177)。リポジトリに入れる `pages[]` は**ワードがあったページだけ**で、取得数の要約は `page_stats`(ワードが無かったページの記録は実行のartifactの `_requests/` の `pages_all`。D-182)。届かなかった原因は `robots_error`(D-183)。

## 全国の週次バッチ(D-154)

- `.github/workflows/weekly-batch.yml`: 毎週土曜6時JST(cron `0 21 * * 5`)と手動実行。定期実行はmainで動く。
- 県ごとに `weekly-prefecture.yml`: ワード調査(PDF+OCR、`weekly_pdf_<県>`)・イベント専用の探索(`weekly_ev_<県>`)→施設の詳細(`weekly_<県>`)・イベントの詳細(`weekly_<県>`)。結果は毎週同じroute名で上書きし、gitに履歴が残る。
- 出力: `data/survey/<keyword>/weekly_*`、`data/extract/<keyword>/weekly_*`、`data/events/<keyword>/weekly_*`、全国のCSV `data/export/weekly/`、レポート `data/summary/weekly/latest.md`。
- 設定: `config/weekly_batch.json`(県・シャード・上限ページ・止めるスイッチ)、入力の一覧 `config/survey_sets/weekly_facility.json`・`weekly_events.json`。
- 施設・イベントの取り出しは、PDF由来の行(`found_via` が `pdf`/`pdf_link`)を対象にしない(PDFの中のイベント・施設の取り出しは未対応)。
- **複数のワード(D-189)**: 主のワード(`keyword`=grandgolf)は上の4段階。`config/weekly_batch.json` の `extra_keywords` に書いたワードは、主の4段階のあとに、同じ県の中で1本ずつ『ワード調査だけ』を足す(`weekly-prefecture.yml` の `survey_extra`。同じサイトに同時にアクセスしない)。ワード設定 `config/keywords/<名前>.json` が必要。
  - 項目: `keyword`・`label`・`enabled`・`stages`(今は `survey` だけ)・`route_prefix`(例 `weekly_ult_`。保存先は `data/survey/<keyword>/<route_prefix><県>/`)・`prefectures`(slugの一覧、または `"all"`)・`max_pages`・`read_pdf`・`ocr_pdf`・`follow_external`・`save_text`・`max_pdfs`。
  - 出力: CSV `data/export/weekly/<keyword>/<keyword>_{places,events,others,pages,pdfs}.csv`、差分 `data/summary/weekly/diff_<keyword>.md`、レポート `latest.md` の『追加のワード』の節。
  - 追加のワードの失敗は、主のワードの結果・コミットを止めない。止めるには `enabled` を false にする。現在の追加のワード: `ultimate`(アルティメット。パイロット福井・愛知・東京から。D-190)。
- ワード設定の `categories`(D-199): `[{name, label, patterns}]`。区分の語は、そのまま探す語になる(`patterns` は使わない)。ページ・PDFの記録に `categories`、`survey-export` のCSVに `category` 列(複数は `|`)を足す。無指定(グラウンドゴルフ)は出力が変わらない。区分つきの全件CSV: `scripts/export_keyword_all.py --keyword K --routes R... --out DIR` → `K_all.csv`(ページ・PDF単位)・`K_municipalities.csv`(自治体ごと)。現在 `ultimate` は `ultimate`(アルティメット)/`other_disc`(アルティメット以外のディスク競技)。
- ワード設定の `exclude_patterns`・`exclude_window`(D-189): 別の意味で使われる語を捨てる正規表現。**一致と重なるときだけ**捨てる(近くに別の語があるだけでは捨てない)。省略すると何も捨てない(grandgolf.json)。
- 主のワードを別のワードに置き換えるときは `keyword` を変える(route名は同じなので、前のワードの結果は `data/*/<旧keyword>/` に残る)。

### PDFの本文の保存と取り出し(D-156)

- 保存: ワードがあったPDFの本文を `data/survey/<keyword>/<route>/_pdftext/<県コード>/<自治体コード>.json` に保存(原本は保存しない)。1PDFあたり15万文字まで。
- 取り出し: `localgov-crawler pdf-text --keyword K --routes-file config/survey_sets/weekly_facility.json [--code C] [--url U] [--max-chars N]`
- 一覧: `localgov-crawler pdf-index --keyword K --routes-file ... --out DIR` → `K_pdfs.csv`(本文なし。`text_file` で本文のファイルを指す)。週次バッチが `data/export/weekly/` に出す。

### HTMLページの本文の保存と取り出し(D-164)

- 保存: ワードがあったHTMLページ(外部サイトのページを含む)の本文を `data/survey/<keyword>/<route>/_pagetext/<県コード>/<自治体コード>.json` に保存(原本のHTMLは保存しない)。表は1行(セルを ' | ' でつなぐ)。1ページ3万文字まで。
- 取り出し: `localgov-crawler page-text --keyword K --routes-file config/survey_sets/weekly_facility.json [--code C] [--url U] [--max-chars N]`
- 一覧: `localgov-crawler page-index --keyword K --routes-file ... --out DIR` → `K_pages.csv`(本文なし。`text_file` で本文のファイルを指す)。

## 体育施設の公式サイトの台帳と巡回(D-186・D-187)

目的: 体育施設(指定管理者の民間サイトを含む)の公式サイトの中にある、**キーワード(グラウンド・ゴルフなど)の情報を増やす**。施設サイトの一覧づくり自体は目的ではない。

- **外部リンクの記録**(`survey --follow-external` のとき): スポーツ関連のページ(入口・一覧・施設・イベント。ナビ・ヘッダー・フッターを除く)にある外部サイトへのリンクを、取りに行かずに調査のJSONの `external_links`(URL・リンク文言・リンク元・たどる条件に当たったか=`followed`。1自治体80件まで)に記録する。SNS・官公庁・全国組織(`facility_sites.NATIONAL_HOST`)・予約システムは記録せず、外部サイトの枠も使わない。
- **台帳**: `localgov-crawler facility-registry --keyword K --routes-file config/survey_sets/weekly_facility.json` → `data/facility_sites/registry.json`(1ホスト1件。クラス=facility/operator/association/other。`crawl`=facility・operator)。保存済みの調査だけを読む(ネットワークに接続しない)。時刻は入れず、同じ材料なら同じ内容(変わらないファイルを書き換えない)。
- **巡回**: `localgov-crawler facility-survey --prefecture 東京都 --keywords config/keywords/K.json [...] --route R --shard i/n`。**1ホスト=1つの処理**(シャードはホスト名のハッシュ。同じホストを複数のジョブが取らない)。入口は台帳のエントリ(役所のページがリンクしていたURL)で、同じホストの施設・教室・イベント・お知らせ・料金・利用案内などのリンクを深さ2まで(1入口25ページ・1ホスト100ページ・入口10件まで)。ワードがあったページの本文は `data/facility_sites/<route>/_pagetext/<ホスト>.json`、ページの一覧は `sites/<ホスト>.json`、`facility-export` が `pages.csv`・`sites.csv`(人が確かめる欄つき)を出す。PDFは読まない(リンク文言にワードがあるものだけ `pdf_link_hits` に記録)。
- **取得ルール**は役所サイトの調査と同じ(ロボットファイル・1ホスト1リクエスト/秒以下・予約/ログインに入らない・原本を保存しない)。遵守の計測は**ホスト単位**(`facility-compliance`、`data/facility_sites/<route>/compliance.json`)。
- 実行: `.github/workflows/facility-sites.yml`(手動だけ。パイロットは東京都、route=`pilot_tokyo`)。事前基準は `docs/reports/facility-sites-plan.md`。
- **週次バッチへの組み込み**(D-195): `weekly-batch.yml` の `facility_sites` の段が、県ごとの調査・詳細がすべて終わったあとに `facility-sites.yml` を呼ぶ(全国・台帳の作り直しつき・12シャード)。`config/weekly_batch.json` の `facility_sites.enabled` で切り替える(既定は false)。route=`weekly_facility_sites`(`data/facility_sites/weekly_facility_sites/`)。
- **時間の上限**(D-196): 1リクエストの合計120秒(`Fetcher.max_seconds`。以前のhttpxのタイムアウトは1回の読み取りごと)、1ホスト600秒(`SiteConfig.max_seconds_per_host`)、続けて6回応答が無いホストは止める(`DEAD_LIMIT`)。1ホストの例外はそのホストの記録(`outcome=error`)に残して先へ進む。

## 届かない自治体の別扱い(D-212)

- 定義: ロボットファイルに届かず(`failure_class=robots_unreachable`)、施設側・イベント探索側のどちらのrouteでも調べられなかった自治体。片方だけなら別扱いにしない。
- 除外はしない(毎週また試す)。レポート `latest.md` の頭に『届かない自治体(別扱い)』の節、ワード調査の『調査できた』は含める数と除く数の両方を出す。
- 台帳 `data/summary/weekly/unreachable.json`(週次レポートの段が更新): `items`(今届かない自治体。原因・`first_week`・`consecutive`)、`recovered`(届くようになった自治体)。結果が無い自治体は `carried_over` で持ち越す。
- `weekly_diff.py --unreachable <台帳>`: 届かなかった自治体の行は、差分の『無くなった』から分けて『届かず確認できない』に出す。
