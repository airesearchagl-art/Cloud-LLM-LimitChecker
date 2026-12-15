# UtilityDeck（Windows Desktop Shell・MVP）

既存のFastAPI dashboardを、ブラウザではなくネイティブウィンドウで開くための薄いShellです。Shellが持つ責務は**ローカルbackendの生存管理**・**ウィンドウ表示**・**「ツール」メニューからHybridGaugeを開くこと**の3つだけで、API・cache・provider・永続化・診断は既存実装をそのまま再利用します。

「UtilityDeck」は**表示名だけ**です。次の名前は、起動中のbackendの判定・既存データ・ショートカットが切れないよう、従来のまま変えていません。

- `/api/desktop/identity` の値（`Cloud-LLM-LimitChecker`）
- `%LOCALAPPDATA%\Cloud-LLM-LimitChecker`（cache・DB・ログ・`.env`）
- リポジトリ名、`CloudLLMLimitChecker.exe`、`CloudLLMLimitChecker.spec`
- ページ内の見出しとブラウザのタブ名（`static/` はブラウザ版と共用のため）

## 構成

| 対象 | 役割 |
|---|---|
| `app/desktop/__main__.py` | エントリポイント。環境準備 → backend確保 → ウィンドウ表示 → 後始末 |
| `app/desktop/lifecycle.py` | port・identity・readiness・ownership・shutdown（GUI非依存） |
| `app/desktop/paths.py` | 実行ファイル／リソース／app-data／`.env`／DBのpath契約 |
| `app/desktop/views.py` | 管理画面とコンパクト表示の切り替え（メニュー・URL・ウィンドウサイズ。GUI非依存） |
| `app/desktop/tools.py` | 「ツール」メニュー。HybridGaugeの設定確認・起動中判定・UAC経由の起動（GUI非依存） |
| `app/desktop/taskbar.py` | タスクバー用のAppUserModelID（アプリとショートカットの共通の値）と、ウィンドウからピン留めするときの名前・絵 |
| `app/desktop/shell_properties.py` | AppUserModelプロパティの書き込み（ctypes。taskbar.pyとショートカット作成で共用） |
| `assets/utilitydeck.ico` | exe・ウィンドウ・タスクバーのアイコン。元データは `assets/icon/` のSVG |
| `scripts/windows_shortcut.py` | AppUserModelID付きショートカットの作成（build時のみ。bundleしない） |
| `CloudLLMLimitChecker.spec` | PyInstaller（onedir）のbuild定義。最後に `UtilityDeck.lnk` も作る |

`app/desktop/` はFastAPIアプリから一切importされません。`webview` のimportはウィンドウを開く関数の内部だけで行うため、GUI未導入の環境でもbackendとテストは動きます。

## 依存関係の分離

| ファイル | 内容 | 用途 |
|---|---|---|
| `requirements.txt` | 既存のまま（GUI依存なし） | backend実行・CI |
| `requirements-desktop.txt` | `-r requirements.txt` ＋ `pywebview==6.2.1` | Desktop実行 |
| `requirements-build.txt` | `-r requirements-desktop.txt` ＋ `pyinstaller==6.22.2` | packaging時のみ |

CIは従来どおり `requirements.txt` だけを使います。

## 開発時の起動

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
.venv\Scripts\python.exe -m app.desktop
```

## port契約

- bindは `127.0.0.1` 固定です。`0.0.0.0` へbindする経路はありません。
- 既定portは `8001` で、既存の `start_dashboard.bat` と同じです（`.bat` は変更していません）。
- `CLOUD_LLM_DESKTOP_PORT` でDesktopのみ上書きできます。受け付けるのはASCII数字だけで、範囲は1〜65535です。`+8001`・`8_001`・全角数字のような紛らわしい表記は、黙って解釈せず起動時にエラーにします。
- MVPではephemeral portへ移行しません。

## identityとbackendの所有権

`GET /api/desktop/identity` は固定値 `{"app": "Cloud-LLM-LimitChecker", "desktop_protocol": 1}` を返す read-only endpointです。version・path・account・credentialは含みません。Basic Auth有効時も `/api/health` と同じ狭い免除対象です。

port上のサービスは3通りに分類します。

| 状態 | 判定 | 動作 |
|---|---|---|
| 応答なし | ABSENT | 自分でbackendを起動（**OWNED**） |
| health OK ＋ identity一致 | OURS | 既存backendへ接続（**ATTACHED**） |
| 応答はあるがidentity不一致 | FOREIGN | **ウィンドウを開かず終了**（fail closed） |

HTTPを話さないプロセスがportを握っている場合も、接続自体は成立するためFOREIGNとして扱います（空きportとみなしてbindしに行き、分かりにくい失敗になるのを防ぐためです）。接続が拒否された場合だけABSENTです。

healthだけでは判定しません。ブラウザ用に `start_dashboard.bat` で起動済みの場合は ATTACHED になり、ウィンドウを閉じてもそのbackendは停止しません。OWNEDのときだけ停止します。

## 起動と終了

```text
環境準備 → port決定 → identity判定 → (必要なら)backend起動 → readiness待ち
→ ウィンドウ表示 → クローズ → OWNEDならshutdown → プロセス終了
```

- backendは**サブプロセスではなく同一プロセスのdaemon thread**でuvicornを起動します。子プロセスが無いため、孤児プロセスが構造的に発生しません。
- packaged（windowed）ビルドでは `sys.stdout` / `sys.stderr` が `None` になります。uvicornはlog formatter生成時に `sys.stdout.isatty()` を呼ぶため、そのままでは**backendが起動できません**。launcherは起動直後にstdout/stderrをログファイルへ向けます。出力先は `%LOCALAPPDATA%\Cloud-LLM-LimitChecker\desktop.log`（`LOCALAPPDATA` が無い環境では `XDG_DATA_HOME` または `~/.local/share` 配下）で、書き込めない場合はnullへfallbackし、起動は継続します。source実行では何も変更しません。
- ログは追記式で、番号付きrotationは行いません。サイズが約1MBを超えていた場合のみ、次回起動時に切り捨てて書き直します。
- ウィンドウ表示中にbackendが落ちた場合の自動クローズ（watchdog）は、Shellがbackendを起動した **OWNED のときだけ**動作します。ATTACHEDでは他者のbackendなので監視しません。
- 起動に失敗した場合は、ログへの記録に加えてネイティブのダイアログでも通知します（コンソールが無くても「何も起きずに終了」しないため）。表示するのは固定の一般的な文言とログのパスだけで、環境変数値やcredentialは含めません。
- readinessは最大20秒。timeout・backend thread死亡・foreign応答のいずれもウィンドウを開かずに失敗させます。
- 終了は `should_exit` による協調停止で、既存lifespan（scheduler停止・診断shutdown）がそのまま走ります。joinは上限付きで、停止しきらない場合は警告を出します。
- ウィンドウ表示中にbackend threadが死んだ場合は、watchdog（OWNED時のみ）がウィンドウを閉じます。ユーザーのクローズと同時に発生した場合は、破棄済みウィンドウに触れないよう停止フラグを再確認してから処理します。

## 画面の切り替え（管理画面 ⇔ コンパクト表示）

ウィンドウ上部のメニュー **「表示」→「管理画面」／「コンパクト表示」** で切り替えます。メニューはどちらの画面でも同じ場所に出るため、コンパクト表示から戻る入口も兼ねます。起動直後は常に管理画面です。

- 入口を画面上のボタンではなくネイティブメニューにしたのは、`static/` がブラウザ版と共用であること、ページ内のボタンにはJS API bridge（下記「security境界」で不採用）が必要になることが理由です。`static/` は変更していないため、ブラウザ版（`start_dashboard.bat`）の表示と動作は変わりません。
- コンパクト表示は初回 480×820（カード1列）で開きます。以後は、それぞれの画面で最後に使っていたサイズへ戻します。記憶するのは起動中だけで、保存はしません。
- 管理画面を最大化していた場合は、解除してからコンパクトサイズにし、管理画面へ戻すと再び最大化します。
- 位置は記憶しません。切り替え後のウィンドウがはみ出す場合だけ、切り替え前にいたモニターの作業領域に収まるよう動かします（モニターより大きい場合は縮めます）。
- 表示中の画面をもう一度選んでも再読込しません（入力途中のフォームを消さないため）。一方、もう片方の画面へ切り替えるとページを読み込み直すので、保存していない入力は残らず、管理画面は「概要」から始まります。

## ツール（HybridGauge）

メニュー **「ツール」→「ハードウェア監視（HybridGauge）」** で、別アプリのHybridGaugeを開きます。

場所は `.env` の `HYBRID_GAUGE_EXE` で指定します。`%LOCALAPPDATA%\Cloud-LLM-LimitChecker\.env` に1行追加し、アプリを開き直してください（exeの隣の `.env` は再ビルドで消えます）。

```text
HYBRID_GAUGE_EXE=C:\path\to\hybrid-gauge.exe
```

値は引用符で囲まずに書きます。空白を含むパスもそのままで構いません。二重引用符で囲むと `\n` や `\t` が制御文字に変換され、パスが壊れます。

| 状態 | 動作 |
|---|---|
| 未設定・相対パス・`.exe` 以外・ファイルなし | 理由と設定方法をダイアログで表示。何も起動しない |
| すでに起動中 | その旨を表示。新しく起動しない |
| 起動中かどうかを確認できない | その旨を表示。起動しない |
| 上記以外 | 「別ウィンドウで開きますか？」と聞いてから、UACの確認画面を出す。UACで「はい」なら起動、「いいえ」なら何もしない |

### 別ウィンドウか、このウィンドウの位置か

UACの確認画面より前に、開き方を聞きます。

| 答え | 渡す引数 | UtilityDeck |
|---|---|---|
| はい（別ウィンドウ） | `--view=full` | そのまま |
| いいえ（この位置で） | `--view=compact --window-rect=X,Y,W,H` | HybridGaugeが起動したら隠し、**HybridGaugeのプロセスが終わったら**再表示 |

- `X,Y,W,H` はUtilityDeckの外枠（タイトルバー・枠を含む）の位置と大きさです。物理ピクセルで渡すため、測るときだけスレッドをPer-Monitor DPI v2にしています。拡大率の違う2枚目のモニターでも同じ位置に重なります。
- 位置が読めない・幅や高さが0・座標が±32767を超える場合は `--window-rect` を付けず、`--view=compact` だけを渡します（HybridGaugeの既定の位置に開きます）。
- 再表示を待つのはウィンドウではなく**プロセス**の終了です。HybridGaugeはウィンドウを閉じたあと、ファンを自動制御に戻してから終わるため、最大15秒ほどかかります。
- 待っている間はプロセス一覧を0.5秒ごとに見ます。起動から10秒たってもHybridGaugeが見えない場合や、プロセス一覧が読めなくなった場合は、すぐ再表示します（何も表示されない状態を残さないため）。
- UACで「いいえ」を選んだとき、起動に失敗したとき、すでに起動中のときは、UtilityDeckを隠しません。
- 隠れている間にアプリが終了した場合は、待つのをやめ、再表示もしません。
- 開き方の確認ダイアログが出せなかった場合は、別ウィンドウで開きます。

- 起動中の判定は**プロセスのファイル名**で行います。設定したexeの名前に加えて `hybrid-gauge.exe` と `HybridGauge.exe` も見ます。管理者権限で動くプロセスのフルパスは、権限のないプロセスから確実には読めないためです。同じ名前の別プログラムが動いている場合も「起動中」として扱います。
- 2つ同時に動くとファン制御が競合するため、判定に迷う場合は起動しない側に倒しています。HybridGauge側にも二重起動の防止があります（2つ目は起動中のウィンドウを前に出して終わり、引数は無視されます）。
- 確認画面やダイアログが出ている間、およびHybridGaugeのためにUtilityDeckを隠している間の2回目のクリックは無視します。
- ファン制御はHybridGauge側の機能です。このアプリには持ち込まず、HybridGaugeとの通信もしません。UtilityDeckを閉じてもHybridGaugeは動き続けます。

## アイコンとタスクバー

アイコンは `assets/utilitydeck.ico`（16・20・24・32・40・48・64・128・256px）です。`static/` の外に置いているため、ブラウザ版には出ません。元データは `assets/icon/a-*.svg` で、16・20・24pxは縮小でつぶれないよう専用に描いたもの、32px以上は `a-256.svg` から作っています。`b-*.svg` は採用しなかった案です（比較画像: `assets/icon/comparison.png`）。

### ピン留め

buildのたびに、exeと同じフォルダへ `UtilityDeck.lnk` を作ります。ピン留めはWindowsの仕様上、手で行います。

1. 古いピン「Cloud LLM Limit Checker」があれば、右クリック →「タスクバーからピン留めを外す」。
2. `dist\CloudLLMLimitChecker` を開き、`UtilityDeck.lnk` を右クリック →「タスクバーにピン留めする」（見当たらなければ「その他のオプションを確認」の中）。

- **ピン留めは `UtilityDeck.lnk` から行います**（実行中のウィンドウからピン留めした場合も、同じ名前と絵になるよう設定しています）。exeや、ID導入前に作ったショートカットをピン留めすると、実行中のウィンドウが別のアイコンに分かれます。
- ピン留めは1回だけで済みます。buildは出力フォルダを空にして作り直しますが、exeのパスは変わらず、Windowsはピンの控えを別の場所に持つため、次からも最新のexeが開きます。リポジトリのフォルダを移動した場合は、ピン留めし直してください。
- **絵の場所は、exeではなく `_internal\assets\utilitydeck.ico` を明示しています。** エクスプローラーはexeの絵をパスごとに覚え、exeを作り直しても古い絵を出し続けることがあります。この状態では、ピンの付け直し・ショートカットへのexeの明示・変更の通知（`SHChangeNotify` / `SHUpdateImage`）では直りません。`UtilityDeck.lnk` は `IconLocation` に、ウィンドウは `RelaunchIconResource` に.icoを指定しているため、この記憶の影響を受けません。
- exeやデスクトップの古いショートカットの絵が古いまま残る場合は、タスクマネージャーで「エクスプローラー」を再起動します。.icoの絵を差し替えたときも同じです。
- ウィンドウとピンが1つにまとまるのは、両方が同じAppUserModelID（`CloudLLMLimitChecker.UtilityDeck`）を持つためです。アプリは起動直後に自分のプロセスへ、buildは `UtilityDeck.lnk` へ、同じ定数を設定します。この値を変えると、既存のピンは分かれます。

## データベース

自動migration・自動コピーは行いません。優先順位は次のとおりです。

1. `APP_DB_URL` が設定済み → **そのまま使用**
2. source実行（開発） → 既存どおり `sqlite:///./limit_checker.db`
3. packaged実行で未設定 → `%LOCALAPPDATA%\Cloud-LLM-LimitChecker\limit_checker.db`

packaged版で既存の履歴を使いたい場合は、`APP_DB_URL` に明示指定してください（例：`APP_DB_URL=sqlite:///C:/path/to/limit_checker.db`）。既存DBを勝手に読み込んだりコピーしたりはしません。

3のとき（packagedで未指定）だけ、launcherがapp-dataディレクトリを `mkdir(parents=True, exist_ok=True)` で作成してから `APP_DB_URL` を設定します。SQLiteは親ディレクトリを作らないため、これが無いと起動時のテーブル作成が失敗します。作成できない場合はbackendを起動せず、`Desktop application data directory could not be prepared.` とだけ表示して終了します。OSのエラー内容（errno / strerror）はログにのみ記録し、画面には出しません。ダイアログにログファイルのパスを併記するのは、実際にログを書き込めている場合だけです（ログ自体が開けずnullへfallbackしたときは併記しません）。1・2のケースでは、他者のパスを推測してディレクトリを作ることはありません。

## .env

- `.env` は**bundleしません**。
- launcherは `app.main` のimport前に、次の順で探索して読み込みます（`override=False`）。
  1. packaged：実行ファイルと同じフォルダ → `%LOCALAPPDATA%\Cloud-LLM-LimitChecker\`
  2. source：リポジトリroot → `%LOCALAPPDATA%\Cloud-LLM-LimitChecker\`
- **プロセス環境変数が常に優先**です。読み込んだ値をログ・画面・診断出力に出しません。

## 静的リソースとworking directory

`app/main.py` の `STATIC_DIR` は `__file__` 基準に解決します（CWD非依存）。`StaticFiles` と `/compact` の両方が同じ定数を使い、source実行とpackaged実行で同一コードパスです。`sys._MEIPASS` 分岐は `app/main.py` に持ち込んでいません。

packaged実行時のみ、launcherがworking directoryをbundle rootへ固定します。`config/seed.yaml` が相対パスで読まれ、見つからない場合は「seed対象なし」として静かに続行する実装のため、ショートカットの起動場所によって挙動が変わらないようにするためです。source実行では変更しません。

## packaging

- 形式は **onedir**（onefileは後回し）。
- 定義は `CloudLLMLimitChecker.spec`（追跡対象）。
- bundleするもの：アプリケーションコード（`app/` はPYZアーカイブ内のバイトコードとして格納され、`_internal/app/` というフォルダは生成されません）、`static/`、`config/`、`assets/utilitydeck.ico`
- bundleしないもの：`.env`、データベース、cacheファイル
- 生成物のレイアウトは `CloudLLMLimitChecker.exe` ＋ `UtilityDeck.lnk` ＋ `_internal/`（`_internal/static/`、`_internal/config/`、`_internal/assets/` を含む）です。`STATIC_DIR` は `app.main.__file__` から解決され、packaged時は `_internal/static` を指します。
- `build/` `dist/` はgitignore済みで、成果物はcommitしません。
- buildの前にUtilityDeckを閉じてください。起動中はexeを置き換えられず、buildが失敗します。

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.venv\Scripts\python.exe -m PyInstaller CloudLLMLimitChecker.spec --noconfirm
```

## security境界

- bindは `127.0.0.1` のみ。
- ウィンドウの初期URLは検証済みのloopback URLだけです。メニューでの切り替え先も、そのURLから作る固定の2つ（`/` と `/compact`）だけです。
- 任意のリモートページをWebView内に表示する機能は追加していません。pywebviewにはnavigation制限の公式APIが無いため、URL生成をShell側に閉じることで担保しています。
  - 現行Dashboard（`static/index.html` / `app.js` / `compact.html` / `compact.js`）を確認したところ、外部URLへ遷移する経路（`<a href>`、`window.open`、`location` への外部URL代入、`form action`）は**存在しません**。
  - 外部リンクを既定ブラウザへ委譲する処理は**未実装**です。将来Dashboardに外部リンクを追加する場合は、委譲処理をセットで実装してください（下記「既知の制約」）。
- devtoolsはrelease buildで無効（`debug=False`）。
- JS API bridgeはMVPでは追加しません。
- `shell=True` を使いません。Shellが別のプログラムを起動するのは、次の**1つの例外だけ**です。
  - **対象は固定の1つのexe（HybridGauge）だけ**です。場所は `.env` またはプロセス環境変数の `HYBRID_GAUGE_EXE` からのみ決まり、ページ・API・メニューの引数からは変えられません。絶対パスの `.exe` だけを受け付けます。引数は固定の語（`--view=full` / `--view=compact` / `--window-rect=`）と、UtilityDeck自身のウィンドウ位置の整数4つだけです。
  - **必ずUACを経由します。** `os.startfile` の `runas` で開くため、対象exeのマニフェストに関係なくWindowsの確認画面が出ます（UACを無効にしている環境を除く）。
  - **UtilityDeck本体は管理者権限を要求しません。** 確認画面が出るのは、メニューからHybridGaugeを開いたときだけです。
  - 起動処理は `app/desktop/tools.py` だけにあります。`app/desktop/` のほかのファイルに起動処理が増えるとテストが失敗します。
  - ダイアログとログに `HYBRID_GAUGE_EXE` の値は出しません。
- credential値の表示・保存・自動refreshは行いません。既存の `.env` / `gh auth` の扱いは変更していません。

## テスト方針

GUIはCIで起動しません。port検証・identity判定・readiness・ownership・shutdown・path契約・stdio/ログ・エラー通知・ウィンドウ生成（fake webview）・ツールの起動可否はすべて依存注入で検証しています（`tests/test_desktop_shell.py`、`tests/test_desktop_tools.py`、`tests/test_desktop_taskbar.py`）。実際のHybridGaugeとUACの確認画面は、テストでは起動しません。pywebview自体の動作と、packaged実レイアウト（`_internal/` 配下でのstatic解決、起動から終了までの一連の流れ）はCIでは検証せず、ローカルの手動smokeで担保します。

## 既知の制約（MVP対象外）

- installer・コード署名・自動更新なし
- macOS / Linux未対応
- UI再設計なし（既存Dashboardをそのまま表示）
- 外部リンクを既定ブラウザへ委譲する処理は未実装（現行Dashboardに外部リンクが無いため、追加時に対応が必要）
- **Basic Auth有効時（`ENABLE_BASIC_AUTH=true`）はDesktopから利用できません。** health / identity は免除されるためreadinessは成功しますが、Dashboard本体は401を返し、ネイティブウィンドウには資格情報を入力する手段がありません。この場合はウィンドウを開かず、理由を表示して終了します。ブラウザから利用するか、Desktop利用時のみ無効化してください。
- JSONエクスポートボタン（`app.js` の `/api/export/json` への遷移）は、`Content-Disposition` が付かないためWebView内に生JSONを表示します。戻るボタンはありませんが、メニューの「表示」→「管理画面」で復帰できます（CSVはattachment指定があるため影響なし）。Dashboard UIとエクスポート仕様は本MVPの変更対象外のため、既知の制約として記載します。
- コンパクト表示の「レイアウト編集」の結果は、Desktopではアプリを閉じると初期配置に戻ります（画面の切り替えでは残ります）。保存先がlocalStorageで、pywebviewの既定のprivate modeでは終了時に破棄されるためです。ブラウザ版では従来どおり保存されます。
