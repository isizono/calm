# 注入体験マップ

## 0. 読み方

本ドキュメントはAIエージェントへの自動注入面（`check_in`応答、MCP instructions、compact時のSessionStart hook）ごとに、予算（字数上限の目安）と保証種別を一覧化したものである。仕様凍結を目的とせず、注入量の膨張を検知・議論するための作業用ドキュメントとして扱う。

一次情報は各注入面を実装するコード（`src/services/checkin_notices_service.py`、`src/services/dashboard_service.py`、`src/services/checkin_tier_service.py`、`src/main.py` の instructions 組み立て、`hooks/session_start_hook.py`）であり、本ドキュメントと食い違った場合はコードが正である。

### 保証種別の凡例

- **complete**: 対象データを全件配信する。省略・切り詰めは発生しない
- **selected+remainder**: 上限件数まで選抜して配信し、選抜から漏れた件数を機械算出して明示する。分母（選抜対象の母集団）は選抜規則と独立に定義される
- **truncated+count**: 予算超過時に本文を切り詰め、欠損件数を明示する

## 1. SessionStart hook

`source == "compact"` のときだけ、check-in中のアクティビティの題名・状態・goalのlabelと次の一手、transcript pathを出す（check-inが無ければtranscript pathだけ）。それ以外のsourceは何も出さない。

### check_in応答に添える一覧と通知

check_inを呼ばないセッションには、一覧とDB異常の警告は届かない（instructionsだけが届く）。

`env.dashboard`・`env.notices`は同じ呼び出し元の最初のcheck_inにだけ付き（呼び出し元を特定できなければ毎回、サブエージェントには付けない）、`env.alerts`は毎回付く。いずれも`check_in`の全体予算の外である。

| 節 | 予算（字） | 保証種別 | 備考 |
|---|---:|---|---|
| env.alerts（DB異常減少の警告） | 上限なし（異常時のみ） | complete | 正常時は無し |
| env.dashboard（一覧+未表示+固定ナビ） | ≤4,000（`config.INJECTION_BUDGET_ACTIVITIES_CHARS`） | selected+remainder | 階層1（別セッション作業中）は全件表示。階層2（優先）は in_progress かつ7日以内、または pinned（60日decay）の中から上位N件（`config.TIER2_MAX_ITEMS`、既定5）を表示。行は `#id タイトル` の形式。goal条件がactivity束縛の親には、未完了の子を `\|` `├-` `└-` で行の下にぶら下げ、行末尾に子の内訳（✓達成 ▷着手できる ◷待ち ✕失敗）を付ける。子は階層1・2の候補プールから除外し（親の下にのみ出す）、末尾の『未表示』節にdomain別の件数と直近更新2件の例示を出す（親の下に出た子は数えない）。未表示のいるdomainが5個以上のときは、件数上位3 domainのみ例示し、残りは名前と件数だけの1行に畳む。active な activity が1件も無いときは固定ナビのみ返す |
| env.notices: 版ずれ | ≤300（`config.INJECTION_BUDGET_VERSION_CHECK_CHARS`） | complete | 稼働中サーバー自身の版と、インストール版（`installed_plugins.json`から解決）が異なる場合のみ1行。解決できなければ非表示 |
| env.notices: 検索の劣化 | ≤300（`config.INJECTION_BUDGET_SEARCH_HEALTH_CHARS`） | complete | 閾値超過時のみ1行。signal_eventsにも記録する |
| env.notices: 未トリアージのシグナル | ≤500（`config.INJECTION_BUDGET_SIGNALS_CHARS`） | complete | 件数をkind内訳付きで1行。0件時は非表示 |
| env.notices: open ask + 回答済み未捌き | ≤1,200（見出し・meta行・meta向けCTA・全体CTAが必須要素だけでこれを超える極端な場合は例外） | meta: 必須要素として常時complete（ただしmeta本文の合計が概ね1,000字前後（実績値：meta10件×約100字）を超えると、見出し・meta向けCTA・全体CTA分（2バケットで約70〜100字）を含めた必須要素合計がbudget_chars（1,200字）を超え、injection_compositorの機械的な末尾切り詰めに委ねる。件数の明示はしない）/ 非メタ: selected+remainder | open ask（status='open'）と回答済み未捌き（status='answered' AND triage未了）をバケットごとにタイトル表示。見出し・meta行・meta向けCTA・全体CTAを必須要素として先に確定し、非メタ本文と「他N件」の残り件数行はその残り予算内でのみ追加する（kind='meta'のaskは各バケットの表示上限（既定5件）に関わらず常時全件表示、非メタは表示上限または残り予算を超えたら「他N件」に縮退）。両バケットとも0件時は非表示 |

## 2. check_in応答

下表の保証種別は、各フィールドをその場で組み立てる時点でのものである。組み立て後、
`response_budget`（応答dictと方針だけを入力に取る独立モジュール）が応答全体10,000字の
予算を適用する。制御信号（goal/asks/dependencies）とtag_notesはこの10,000字には
数えないが、それぞれ3,000字・6,000字の天井を別に持つ。超過分は「削る」ではなく
「件数と続きへのポインタに畳む」形で縮退するため、下表の complete/selected+remainder は
「予算内に収まっている限りの」保証と読む。

| フィールド | 保証種別 | 備考 |
|---|---|---|
| context.decisions | selected+remainder | 関連topic横断で新しい順に上位15件（`DECISIONS_FULL_LIMIT`）。`env.coverage.decisions` に "選抜件数/総件数" を明示。全体予算超過時はさらに末尾から削られ、分子も削った後の件数へ書き換わる |
| context.materials | selected+remainder | リレーション経由のカタログ形式。`env.coverage.materials` に総件数を明示。全体予算超過時はさらに末尾から削られ、分子も削った後の件数へ書き換わる |
| catalog.logs / context.latest_log | selected+remainder | 最新1件（`context.latest_log`）はcontent付き、残り（`catalog.logs`）はid+titleのカタログ。`env.coverage.logs` に総件数を明示。全体予算超過時はまずcatalog.logsが末尾から削られ、それでも収まらなければ最新1件がスタブ化される（このときのみ分子が0になる） |
| anchor.pinned | selected+remainder | activity自身とそのタグにpinされた対象を全件content付きで返す。ただしpinned専用の枠（3,000字）を超えると、種別をまたいだ小さい順に丸ごと残し、枠をまたぐ1件は先頭を残して切りポインタを付け、残りはid+titleのスタブになる |
| env.tag_notes | complete（6,000字の天井付き） | セッション内初回遭遇時のタグのみ（`intent:`は毎回）。対象タグのnotesは全文。合計が天井を超えると大きいnotesから順に、天井超過を示す1行ポインタ（decayとは別の文言）へ縮退する（全体予算10,000字には数えない）。縮退したタグは配信済みにならず、天井の無い書き込み応答、または天井に収まる次のcheck_inで全文が届く。天井を超える状況が続くcheck_inでは全文が届かず、ポインタも1回出したあとは項目ごと出さない（`intent:`は毎回ポインタを出す）。項目ごと出さなくなったあとも`truncated.tag_notes_over: true`は立ったままになる（意図した挙動）。ポインタは同じセッション（サブエージェントは別枠）で1回だけ出る |
| catalog.map | selected+remainder | `get_map` によるリレーショングラフ（depth 1-2）。全体予算超過時に最初に削られる対象で、末尾から間引かれる |

## 3. RULES（MCP instructions）

| 項目 | 予算（字） | 保証種別 | 備考 |
|---|---:|---|---|
| RULES全文 | ≤2,048（安全マージン1,900、現状は超過中） | complete | MCPクライアント側で2,048字を超えると切り詰められる実態があるため、全文がこのハードリミット以内に収まることを回帰テストで保証する。安全マージンとして1,900字以内を目指すが、確定済み運用ポリシー文言の追加により現状は超過している（既知の超過としてxfailで追跡）。先頭にコンテキスト取得原則・アクティビティ運用・記録の使い分け・タグ運用を置き、末尾に `calm:man` skillへの導線1行を置く |
| always層のhabit | RULESと合わせて≤4,000 | truncated+count | サーバー起動時とhabitの更新時に、1件1行でRULESの後ろへ足す。入らない分は「他N件 → get_habits」。クライアントがinstructionsを2,048字で切る場合、後ろの行は届かない |
