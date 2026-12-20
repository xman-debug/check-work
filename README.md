# check-work

> An automated checker for single-file HTML and code: rendering, interaction, accessibility, and storage checks in one command. AI-assisted development.

単一 HTML ファイルを静的検査し、ローカルの Chromium で表示と JavaScript の動作を確認する CLI です。対象ファイルは読み取り専用で扱い、ブラウザー検査では外部への通信を遮断します。HTML 以外に Python / JSON / SVG / JS / CSS / TypeScript / シェルスクリプト / GLB / EPUB の形式別検査も行います（対応する外部ツールがある場合）。

> **AI-assisted development / AI支援で開発**: 本プロジェクトは AI の支援を受けて開発されました。生成されたコードと文書はテストで検証していますが、利用前に内容を確認してください。

## 前提・依存関係

- Python 3（検証環境: 3.12）
- Node.js（検証版 v24）と、以下の npm パッケージ（検証版）:
  [Playwright](https://playwright.dev/) 1.49.1（Chromium 本体を含む）、
  [axe-core](https://github.com/dequelabs/axe-core) 4.14.1、
  [ESLint](https://eslint.org/) 9.39.5 と [globals](https://github.com/sindresorhus/globals) 14.0.0、
  [html-validate](https://html-validate.org/) 11.25.0、
  [Stylelint](https://stylelint.io/) 18.2.0
- `html-check` コマンド（HTML の静的検査に必須。**本リポジトリには含まれていません**。PATH 上、または後述のツール置き場の `bin/html-check` に置いてください。見つからない場合、HTML 検査は終了コード 2 になります）
- 形式別検査の任意依存: TypeScript（`tsc`）、ShellCheck、gltf-transform（GLB）、EPUBCheck と Ace（EPUB）。無い形式の検査は未実施として報告されます

### ツール置き場の配置

外部ツールの探索先は環境変数 `CHECK_WORK_TOOLS_DIR` で指定できます（未指定時は `check_work.py` のあるディレクトリ）。次の配置を前提とします。

```text
$CHECK_WORK_TOOLS_DIR/
  bin/html-check                  # 任意（PATH 上でも可）
  pw/node_modules/playwright      # Playwright 本体
  pw/node_modules/axe-core
  pw/node_modules/.bin/           # html-validate / stylelint / eslint（PATH 上でも可）
  pw/browsers/                    # Playwright の Chromium（PLAYWRIGHT_BROWSERS_PATH で上書き可）
```

## 使い方

```sh
python3 check_work.py FILE.html
python3 check_work.py FILE.html --json --brief
python3 check_work.py FILE.html --json --detail
python3 check_work.py FILE.html --shot OUT.png
python3 check_work.py FILE.html --shots before
python3 check_work.py FILE.html --shots after --baseline before
```

## ライセンス

MIT License（[LICENSE](LICENSE)）。依存パッケージのライセンスは各プロジェクトに従います。

通常検査の既定のテキスト出力は最大12行です。操作検査を指定すると、指摘の種類や検査結果に応じて行が増えます。`--json` は1行の JSON、`--detail` は検査の内訳を最大30行追加します。`--shot` は通常読み込み時の画面を保存します。Chromium が利用できない場合は静的検査の結果で判定します。

初回の確認には `--json --brief` を使えます。`exit_code`、`verdict`、未完了の検査名 `incomplete_checks`、保存・復元の状態 `storage_persistence`、各検査の件数、次の確認先 `next` を返します。終了値2では `FAIL` と併存しても、まず独立した `reason` で検査環境や設定を確認してください。`--brief` 単独は引数エラーです。

`findings` は伏字処理後の主因を最大3種類、各種類の件数と先頭3行までの行番号を示します。`omitted_groups` は省いた種類数、`omitted_lines` は省いた行数です。`truncated: true` の場合、内訳は保持上限内の集計です。経路や画像一覧は省き、保存できた操作記録は `interaction_record`、撮影記録は `visual.manifest` に示します。詳細を見る場合は `--brief` を外して `--json --detail` を使います。

html-validate の JSON は検査対象のソースを含みます。Node.js の終了時にパイプへの書き込みが途中で切れることがあるため、`--formatter json=<ファイル>` で一時ファイルへ書き出し、検査の終了後に読み取ります。64 KiB を超える HTML で、診断の件数と行番号を取得できることを回帰テストで確認しています。

Stylelint と ESLint の診断 JSON も一時ファイルから読み取ります。HTML 内の CSS と JS はそれぞれ固定 glob で渡し、`.js` と `.mjs` の扱いと HTML 内の行番号を維持します。

## インラインのベンダー JavaScript

第三者ライブラリの配布コードや生成バンドルを埋め込む場合は、対象の `<script data-check-work-vendor>` に印を付けます。レビューで出典を確認できるよう、ライブラリ名・バージョン・ライセンスもコードの冒頭に記載してください。

属性が付いたインラインの JavaScript 本体（クラシックとモジュール）は、ESLint と Canvas `fillText` の `fillStyle` 未指定警告から除外します。`html-check`、html-validate、ブラウザー検査、秘密情報スキャン、その他の JS 静的警告と処理予算は引き続き適用されます。作品コードは別の `<script>` に置いてください。ESLint の `--no-inline-config` は引き続き有効です。

除外がある場合、テキストの検査要約に件数と先頭3件までの開始タグの行番号を表示します。JSON の `vendor_scripts` には `count` と全件の `lines` が入ります。除外件数は終了コードの判定に加算されません。

## 押せない操作候補

Chromium の 414×794 CSS px で、表示中のボタン、リンク、入力欄、選択欄、テキスト欄、`summary` を調べます。画面外、スクロール後も残る見切れ、複数の測定点すべてでヒットテストが対象に届かない要素を1要素1件として数えます。通常の縦スクロールや横スクロールで届く要素、非表示・無効の要素、閉じたダイアログや `details` の内容は除外します。

`browser.untappable_controls` に件数を出します。候補があり `--json --detail` を指定した場合は、`browser.untappable_control_details` にタグ、候補セレクターで数えた DOM 順の位置（1始まり）、理由（`outside`、`clipped`、`covered`）、見切れた辺またはヒットした別要素のタグを載せます。

矩形と有限個の測定点を使うため、複雑な変形、クリップ形状、スクロールに反応する UI では結果が実際の操作と異なることがあります。検査範囲は最初に表示された文書の DOM です。

## タップ対象の大きさ

押せない操作候補と同じ操作要素を調べ、到達できる領域の幅または高さが 44 CSS px 未満の場合は `browser.small_tap_targets` に数えます。文中のインラインテキストリンクや、44×44 CSS px 以上の表示されたラベルから操作できる入力欄は除外します。ボタン内の小さなアイコンはボタン全体の寸法で判定します。`--json --detail` の `browser.small_tap_target_details` にはタグ、DOM 順の位置、幅、高さが入ります。検出時は終了コード `1` です。

計測は初回表示時のネイティブ操作要素の矩形に基づきます。独自のクリック領域、疑似要素による当たり判定の拡張、後から表示する操作要素は別途、実際の画面で確認してください。

## スクリーンショットの寸法

撮影結果にはブラウザーの表示範囲と保存したPNGの実寸を併記します。既定のChromiumでは、414×794 CSS pxのビューポートをDPR 2で撮るため、PNGは828×1588 pxです。`--shot OUT.png --json` では `browser.viewport_css_px` と `browser.screenshot_png_px` に入ります。`--shots` の `shots.json` と `--json` の `visual` には `viewport_css_px` と各撮影行の `png_px` が入ります。差分の切り出し寸法は `box` で確認できます。

撮影尺度を変える場合は、414×794 CSS pxのコンテキストで [Playwrightの撮影尺度](https://playwright.dev/docs/api/class-page#page-screenshot-option-scale) を指定します。

```js
await page.screenshot({ path: 'preview.png', scale: 'css' });
```

## スクリーンショット比較

`--shots DIR` で初期画面を保存します。`--capture LABEL=SELECTOR` を追加すると、クリック後の画面も撮影できます。前回の `--shots` の出力を `--baseline DIR` に指定すると、同じラベルの画像を比較し、`shots.json` に状態と差分矩形を記録します。固定のビューポートで画素を比較し、差があれば前後の切り出し画像も保存します。差分は目視確認用で、撮影失敗は終了コード `2` です。

前回の有効な撮影ラベルのうち、今回要求しなかったものがあれば通常 JSON の `visual.baseline_only` と `shots.json` の `baseline_only` に並びます。テキストの画像集計行には件数と先頭3件を表示します。前回失敗したラベルと、今回要求して失敗したラベルは含みません。この参考表示は判定・終了値に影響しません。同じ比較元 PNG が続く場合も毎回容量・寸法と内容の SHA-256 を確認し、直前の1枚と一致した場合だけ画素を再利用します。

`--shots` に `--focus-images` を足すと、`shots.json` と `--json` の `visual` に `review_images` が入ります。初期画面全体、変更の前後の切り出し（新規・寸法変更は全景）、撮れた失敗時の全景の順です。各行の `image` は `--shots` の出力先からの相対ファイル名です。元画像は `shots[].image` から開けます。同じ画素の元画像は従来どおり共有します。

失敗した操作の画面は、対象ページに留まっていて撮影できた場合に保存し、該当行に `failure_image` を記録します。画面が遷移した場合などは失敗理由を確認してください。`--focus-images` を省略すると従来の出力になります。

## 不可視アイコン

初回読み込み時の DOM で、SVG 名前空間に属さない `svg`、表示領域と描画候補があるのに `getBBox()` が失敗するか幅・高さともにゼロの SVG、読み込みが完了しても `naturalWidth` がゼロの `img` を数えます。形状検査では非表示・領域ゼロの SVG、空の SVG、定義専用 SVG を除外します。縦線や横線を許容するため、片方の寸法がゼロの境界箱は許容します。画像検査では空の参照、`data:`、読み込み中の画像を除外します。

テキストのブラウザー集計行と JSON の `browser.invisible_icons` に合計を出します。種類別の件数はテキストと JSON の `browser.invisible_icon_types`（`svg_namespace`、`svg_no_geometry`、`img_load_failed`）に出します。`--detail` では該当する種類も内訳に出します。検出時は終了コード `1` です。

DOM と境界箱による判定です。透明な塗り、複雑なクリップ、マスク、重なりで隠れる描画、操作後に生成されるアイコン、iframe や Shadow DOM 内の要素は検査範囲外です。外部画像も初回読み込み時に失敗すれば計上するため、通信遮断の影響を受けます。

## localStorage 失敗時の未捕捉エラー

インラインのスクリプトやイベント属性に `localStorage` の識別子または角括弧での参照が見つかると、別々の新規コンテキストで `file:` から開き直します。一方では `window.localStorage` の取得に `SecurityError`、もう一方では `localStorage.setItem()` に `QuotaExceededError` を発生させます。読み込みと既存の簡易操作（最大20回）で通知された未捕捉エラーを条件ごとに数えます。

`browser.local_storage_errors` の `getter` と `set_item` が件数です。該当ページだけに出力し、実行できなかった条件は JSON では `null`、テキストでは「未検査」と表示します。捕捉済みの例外やコンソール出力に加え、保存後の表示や値の復元はこの件数の対象外です。外部スクリプトや実行時に組み立てるプロパティ名からの参照は検出できないことがあります。

`check-work` では `html-check` の `web-storage` を静的な参考情報として扱います。未使用のライブラリを含め、静的検出だけで終了コード `1` にはなりません。同じ警告コードを使う `sessionStorage` の静的検出も参考情報に含みます。参考情報の件数は `html_check.advisories.web-storage.count` に記録し、`--detail` 指定時は `lines` に行番号も記録します。`html_check.warnings` と `html_check.top_warnings` は判定に使う警告の集計です。

`browser.local_storage_faults_triggered` の `getter` と `set_item` は、検査中にメインフレームで各例外を発生させたかを示します。`localStorage` 単独の静的検出で、操作の省略がなく、両方の障害が発火して未捕捉エラーが0件なら、従来どおり `html_check.downgraded_warnings.web-storage` に `count`、`reason`、`--detail` 指定時の `lines` を記録します。テキストでも情報への降格を表示します。到達しなかった条件は「障害未発火」と表示します。

通常実行時のエラーや障害注入で観測した未捕捉例外は終了コード `1` の対象です。障害注入を含む検査処理そのものの失敗や未完了、要求した撮影の失敗は終了コード `2` です。ストレージ参照を検出した場合、保存・再読込を検査するまで、テキストには「保存・復元 未確認」、JSON には `checks.storage_persistence: "unverified"` を出力します。保存機能を検証するときは、[状態を伴う自動操作検査](#状態を伴う自動操作検査) で作品の操作と再読み込み後の期待値を指定できます。

## 状態を伴う自動操作検査

`--interactions` を付けると、設定なしで同一文書内を探索します。ボタン、ページ内リンク、入力、選択、タブ、メニュー、ダイアログ、開閉パネル、編集可能・ドラッグ可能な要素から代表を選びます。操作後に追加された要素も探し、表示、はみ出し、被覆、axe、短時間の `NaN`・`Infinity` 表示、フォーカス、JavaScript 例外を調べます。目次リンクは HTML の `id` と `a[name]` を照合します。ハッシュルーターとテキストフラグメントは未確認になります。

操作検査では、テキストの冒頭に「操作指摘」として、探索中の異常・警告、リンク先の欠落、プロファイルの期待値違反を種類別に表示します。例えば `操作指摘 FAIL control-covered 2件　#header > a (.logo)、#menuBtn` は、2つの操作対象が他の要素に覆われたという観測です。操作の成否は該当画面で確認してください。「全検査の指摘」は通常検査も含む集計です。「発見範囲」と「探索制限・未確認」は別の行に表示します。時間切れや未操作は不具合件数に加算しません。

`--json` と `--json --brief` は同じ `interaction_summary` を返します。

- `findings` は `status`（FAIL / WARNING）と `code` ごとの `count` と `targets`（異なる対象の表示例を最大3件）です。被覆や実行時エラーを優先し、種類数は従来の簡易版の主因3種類に制限されません。対象はセレクター、行番号、ケース名などです。操作要素にはクラス名を括弧で補う場合があります。正確なセレクターや経路は通常版の `exploration.issues` で確認できます。
- `coverage` は DOM・画面・Canvas の確認範囲です。探索結果がない場合は `null` です。
- `limits` は省略理由ごとの回数 `omissions`、必須の未確認理由 `required_unverified`、描画内容の判定状況 `drawing_semantics`、未確認の操作検査名 `unverified_checks`、未確認アンカー数 `unverified_anchors`、アンカー上限到達の有無 `anchors_capped` です。

既存の `interaction_counts` は維持します。FAIL・WARNING には重複調整後の通常検査の指摘も含むため、操作指摘の合計とは異なる場合があります。UNVERIFIED は探索の省略理由の種類数、描画内容の未確認、未確認の操作検査数とアンカー数の合計です。同じ理由で複数回省略しても探索では1種類と数えます。

Canvas は既定で対象になります。初期描画と操作前後の代表画素を採取し、描画領域内の複数点でタップ・クリック・ドラッグ・スワイプ・キー入力を試します。414×794 CSS pxを基準に幅320pxでも描画とタップを確認し、元の寸法に戻します。2D は小さなサンプルを使い、WebGL・WebGL2（Three.jsを含む）は表示領域のスクリーンショットも使います。コンテキスト喪失や例外は FAIL、黒・白・透明・無変化の継続は WARNING です。WebAudio のコンテキスト生成、`resume()`、音声の読み込み失敗も記録します。

自動探索とプロファイルは、ブラウザー内だけで応答を合成する検査用オリジンで実行します。入力HTMLと同じフォルダ以下の対応するアセットを読み込めます。各ケース・経路の保存領域は一時的です。外部通信、別文書への移動、別ウィンドウ、フォーム送信、ファイル選択、ダウンロードを遮断します。購入やログアウトなどの操作は構造・属性・ラベルから省略します。操作中の確認は原則キャンセルし、ローカルリセットと判定できる場合に限り承認します。外部ライブラリが必要な場合は、作品に含まれるローカル版を使って検査できます。

リポジトリ直下から実行します。

```sh
python3 check_work.py FILE.html --interactions
python3 check_work.py FILE.html --interaction-profile actions.json --json
python3 check_work.py buggy.html --interaction-record before.json --json
python3 check_work.py fixed.html --interaction-replay before.json --json
python3 check_work.py fixed.html --interaction-compare before.json --json
```

`--interaction-record` は失敗と警告の代表経路、対象、座標、待機、シード、期待値・実測値、検査地点を新規 JSON に保存します。上限は512 KiBです。`--interaction-replay` は同じ隔離設定の下で経路を再実行し、自動で記録と比較します。`--interaction-compare` は新規探索の結果を記録と比較します。JSON の `interaction_comparison` に新規、解消、継続、未確認が入ります。同じ画面・検査地点に到達し、該当の検査を完了できた場合に解消と判定します。セレクターの再解決や処理タイミングは作品の変更の影響を受けるため、再現できない経路は未確認です。

前回の指摘が再検出されず、解消も確認できないときは `interaction_comparison.unverified` の各項目に `reason` が付きます。次の表の上から最初に該当する観測結果を示します。複数の地点のどこかで同じ画面の該当検査が完了していれば解消です。

| reason | 観測結果 |
|---|---|
| `check_not_completed` | 同じ地点・画面で該当検査の完了記録がない |
| `screen_changed` | 地点キーは一致したが同じ画面がない |
| `checkpoint_missing` | 前回の対応地点が今回の記録にない |
| `insufficient_record` | 前回記録内で指摘に対応する地点が見つからない |

テキストと JSON は、発見したDOM操作対象の操作数、代表画面の検査数、Canvasの観測数、判定別件数を返します。JSON の `exploration` には省略理由、描画方式、操作・リサイズの実績、ソフトウェア描画の有無も入ります。自動探索は原則20秒、1経路5秒、画面12件、状態遷移の深さ4、代表経路への操作試行55件、撮影36回が上限です。描いた内容の意味、音の可聴性、実機の挙動は未確認です。描画や内部状態の正解を照合する場合は、作品が DOM や公開状態に出す観測値を下記のプロファイルに指定します。

`--interaction-profile` は自動操作検査も有効にします。作品の HTML はそのままで、設定に手順と期待値を書きます。

| `checks` のキー | 検査内容 |
| --- | --- |
| `rapid` | 同じ位置の連続タップ後に、得点や手数などを照合 |
| `reset` | 処理中にリセットし、待機後に状態を照合 |
| `switch` | 処理中に画面、ページ内タブ、章などを切り替えて状態を照合 |
| `lifecycle` | 開始・終了・再開を操作し、初期条件や終了状態を照合 |
| `persistence` | 保存操作後に同じコンテキストで再読込し、復元値を照合 |
| `random` | シード付きタップ。設定があれば操作後の期待値も照合 |
| `state` | 操作前後の表示、入力値、個数、公開された内部状態を照合 |

設定例では、同じ位置を5回タップしても点数が1回分に収まることを調べます。

```json
{
  "observe": {"得点": {"text": "#score"}},
  "checks": {
    "rapid": [{"name": "加算ボタンの5連打", "steps": [
      {"require": {"得点": "0"}},
      {"tap": "#add", "times": 5},
      {"wait": 400},
      {"expect": {"得点": "1"}}
    ]}],
    "persistence": null
  }
}
```

- `observe` で `text`（前後の空白を除いた文字列）、`value`（入力値）、`count`（要素数）、`visible`（表示の真偽値）に CSS セレクターを指定します。`state` には `['__game', 'state', 'turn']` のような公開済みのプロパティの順序を、JSON の文字列配列で指定します。観測値は文字列、有限の数、真偽値、`null` を使えます。
- `require` は検査の前提、`expect` は成否を判定する期待値です。`{"mark":"リセット直後"}` で値を保存し、`{"same":"リセット直後","fields":["得点"]}` で再照合できます。`fields` を省略すると記録した全項目を比較します。
- `tap` は一意に絞れる Playwright セレクターです。`times` は最大8回です。`wait` は1〜2500ミリ秒、`{"reload":true}` は現在のページを再読込します。`{"random":12,"within":"#board"}` の `within` は候補の範囲を限定します。共通の `tap`・`fill`・`wait` 手順は `sequences` に配列で定義し、`{"use":"手順名"}` で展開できます。
- `seed` の既定値は `1` です。候補の DOM 順や表示状態が同じなら選択を再現できます。`seedApp: true` はページの `Math.random()` も固定します。`clock: true` は Playwright の時計を止めて `wait` で進めます。タイマー競合では、処理中であることを `require` で確かめてから、切り替えやリセットを行います。
- 独立した Chromium コンテキストをケースごとに使用します。設定は32 KiB、10ケース、1ケース64手を上限とし、実行予算は1ケース5秒、全体20秒です。ランダム操作は1ステップあたり最大16試行（設定なしでは12試行）、最大3.5秒です。

`PASS` は実行した手順と期待値を満たした場合、`FAIL` は期待値との不一致や未捕捉例外が出た場合です。`SKIP` は `null` で対象外と指定した項目か、自動探索の対象ボタンがなかった場合です。手順の省略、前提不足、操作タイムアウトは `UNVERIFIED` です。複数ケースのどれかが `FAIL` なら項目も `FAIL` です。`FAIL` は終了コード `1` の対象で、`SKIP` と `UNVERIFIED` は終了コードを引き上げません。設定不正は `2` になります。

### 文字列入力と保存の確認

`fill` は表示中で操作可能な対象を一意に指定します。`input`（type 省略または text）と `textarea` に限定し、パスワード欄、読み取り専用、無効、重複、隔離設定で禁止した対象などは未確認になります。`value` は空文字を含む UTF-16 で256単位以内の文字列です。改行は `textarea` に LF（JSON の `\n`）で指定できます。値は JSON や記録に残り得るので架空のテスト値だけを使ってください。伏字で操作を再現できない記録は再実行時に未確認になります。

次の設定では入力直後と再読込後に同じ値を確認します。`persistence` では最後の入力・タップなどの後に `reload` があり、その後に `expect` または `same` が必要です。

```json
{
  "observe": {"メモ": {"value": "#memo"}},
  "checks": {
    "persistence": [{"name": "メモの復元", "steps": [
      {"fill": "#memo", "value": "春の海\n月"},
      {"expect": {"メモ": "春の海\n月"}},
      {"reload": true},
      {"expect": {"メモ": "春の海\n月"}}
    ]}]
  }
}
```

テキストは7項目の判定を1行で表示し、失敗時にケース名、シード、操作の末尾、期待値、実測値を追加します。JSON の `interaction_suite` に実行した操作とケースごとの判定が入ります。条件不足の実測値は `--detail` または `--json` で確認できます。保存の検査は同じ一時オリジンとコンテキストで再読込して照合します。

## 終了コードとテスト

操作検査の総合判定 `verdict` は `FAIL`、`UNVERIFIED`、`PASS WITH WARNINGS`、`PASS` の優先順です。異常ありは終了コード1、警告のみは0です。到達条件が不足して一部検査が未確認の場合は `UNVERIFIED` と範囲を表示します。CLI入力不正や検査プロセスの失敗は2です。比較・再実行の個別結果は JSON の `interaction_comparison` に入ります。

通常検査の終了コードは以下のとおりです。

| コード | 意味 |
| --- | --- |
| `0` | 実行できた検査で問題を検出しなかった |
| `1` | エラーまたは警告を検出した。不可視アイコン、押せない操作候補、ストレージ検査での未捕捉エラーも含む |
| `2` | 入力不正などで実行不能、または処理予算に達して検査未完了 |

予算を超えると、テキストは `判定 検査未完了`、JSON は `status: "incomplete"` と `exit_code: 2` を返します。途中まで取得した件数は残り、判明する場合は `checks` に未完了の検査を示します。

通常のテキスト入力は8 MiB、外部ツールの診断出力は1ファイルあたり16 MiBです。HTML 内の CSS・JS は合計10,000ブロック、JS 静的検査は1ブロックあたり200,000トークンです。DOM の要素数は20,000、タップ対象の計測は2,000候補までです。簡易操作は各ページで最大200候補、20回の成功、5秒のいずれかに達するまで行います。操作を省略した場合は試行・成功・スキップ・省略を `browser.interaction` で確認できます。

撮影画像は一時 PNG に保存します。画像比較では PNG の容量（8 MiB）と寸法をヘッダーで確認し、比較元のマニフェストは64 KiBまで読み込みます。

```sh
python3 -B -m unittest -v
```

リポジトリ直下から実行します。外部ツールの場所が既定と異なる場合は `CHECK_WORK_TOOLS_DIR` を設定してください。回帰テストでは通常検査に加え、操作後の表示・axe・一時異常、CanvasとWebGL、リサイズ、隔離・再実行、アンカー、修正前後の比較を検証します。

実機ブラウザでの動作は別途確認してください（本ツールの判定は Chromium での確認に基づきます）。
