# 注入体験マップ

## 0. 読み方

本ドキュメントはAIエージェントへの自動注入面（SessionStart hookの各セクション、`check_in`応答、MCP instructions）ごとに、予算（字数上限の目安）と保証種別を一覧化したものである。仕様凍結を目的とせず、注入量の膨張を検知・議論するための作業用ドキュメントとして扱う。

一次情報は各注入面を実装するコード（`hooks/session_start_hook.py`、`src/services/checkin_tier_service.py`、`src/main.py` の `RULES` 定数）であり、本ドキュメントと食い違った場合はコードが正である。

### 保証種別の凡例

- **complete**: 対象データを全件配信する。省略・切り詰めは発生しない
- **selected+remainder**: 上限件数まで選抜して配信し、選抜から漏れた件数を機械算出して明示する。分母（選抜対象の母集団）は選抜規則と独立に定義される
- **truncated+count**: 予算超過時に本文を切り詰め、欠損件数を明示する

## 1. SessionStart hook

| セクション | 予算（字） | 保証種別 | 備考 |
|---|---:|---|---|
| snapshot警告 | 0（異常時のみ全文） | complete | DBデータ異常減少検知時のみ出力。定常予算はゼロで、異常時は予約枠として全文を出す |
| 版チェック警告 | ≤300（`config.INJECTION_BUDGET_VERSION_CHECK_CHARS`） | complete | 稼働中サーバーの`/health`の`version`と、インストール版（`installed_plugins.json`から解決）が異なる場合のみ1行警告を出す。どちらかが解決不能（サーバー未応答・gitチェックアウト実行等）な場合は非表示 |
| 自動クローズ | 0（閉じたものがあるときだけ ≤400、`config.INJECTION_BUDGET_ONEOFF_AUTOCLOSE_CHARS`） | selected+remainder | 14日（`config.ONEOFF_AUTOCLOSE_DAYS`、0で無効）以上動きの無い一回きりの相談・調査と、ベータ機能 stale-autoclose が有効なら30日（`config.STALE_AUTOCLOSE_DAYS`、0で無効）以上動きの無い止まった作業（続いているプロジェクトでないdomainのもの）を一覧の前に閉じ、題名と閉じ方（completed/shelved）を閉じた回にだけ出す。予算に収まらない分は「他N件」に畳む |
| activities（一覧+未表示+固定ナビ） | ≤4,000（`config.INJECTION_BUDGET_ACTIVITIES_CHARS`） | selected+remainder | 階層1（別セッション作業中）は全件表示。階層2（優先）は in_progress かつ7日以内、または pinned（60日decay）の中から上位N件（`config.TIER2_MAX_ITEMS`、既定5）を表示。行は `#id タイトル` の形式。goal条件がactivity束縛の親には、未完了の子を `\|` `├-` `└-` で行の下にぶら下げ、行末尾に子の内訳（✓達成 ▷着手できる ◷待ち ✕失敗）を付ける。子は階層1・2の候補プールから除外し（親の下にのみ出す）、末尾の『未表示』節にdomain別の件数と直近更新2件の例示を出す（親の下に出た子は数えない）。未表示のいるdomainが5個以上のときは、件数上位3 domainのみ例示し、残りは名前と件数だけの1行に畳む。active な activity が1件も無いときは固定ナビのみ返す |
| habits（投影ファイルの鮮度検証+縮退フォールバック） | 0（fresh時）/ 約80字（stale時、通知1行）/ always全文+件数1行（absent時） | fresh・stale時: complete（注入なし、または1行通知のみ）/ absent時: always=complete, intelligently=truncated+count | 通常配信は`~/.claude/rules/cc-memory-habits.md`への自動生成ファイル（launch時読み込み、本hookとは別の注入面）が担う。本セクションはverify_and_healで当該セッションが投影ファイルを読み込めているかを検証するだけで、fresh時は注入ゼロ、stale時は1行通知のみ。投影ファイルが読めない・未生成・kill switch（`CALM_HABITS_RULES_EXPORT=0`）中に限り、always層全文+intelligently層は件数1行の縮退注入を行う。`~/.claude/rules`を読まないCodexと、compact後は、鮮度に関わらず常にこの縮退注入を行う |
| signals | ≤120 | complete | 未トリアージ(status='new')件数をkind内訳付きで1行表示。0件時は非表示 |
| open ask + 回答済み未捌き | ≤1,200（見出し・meta行・meta向けCTA・全体CTAが必須要素だけでこれを超える極端な場合は例外） | meta: 必須要素として常時complete（ただしmeta本文の合計が概ね1,000字前後（実績値：meta10件×約100字）を超えると、見出し・meta向けCTA・全体CTA分（2バケットで約70〜100字）を含めた必須要素合計がbudget_chars（1,200字）を超え、injection_compositorの機械的な末尾切り詰めに委ねる。件数の明示はしない）/ 非メタ: selected+remainder | open ask（status='open'）と回答済み未捌き（status='answered' AND triage未了）をバケットごとにタイトル表示。見出し・meta行・meta向けCTA・全体CTAを必須要素として先に確定し、非メタ本文と「他N件」の残り件数行はその残り予算内でのみ追加する（kind='meta'のaskは各バケットの表示上限（既定5件）に関わらず常時全件表示、非メタは表示上限または残り予算を超えたら「他N件」に縮退）。両バケットとも0件時は非表示 |

## 2. check_in応答

下表の保証種別は、各フィールドをその場で組み立てる時点でのものである。組み立て後、
`response_budget`（応答dictと方針だけを入力に取る独立モジュール）が応答全体10,000字の
予算を適用する。次の4つの枠はこの10,000字に数えない。

- `control`（goal/asks/dependencies等）: 3,000字の天井を持つが、超えても`truncated.control_over`を立てるだけで畳まない（字数の天井は実質無く、件数の上限だけが効く）
- `env.tag_notes`: 6,000字の天井。超えると大きいnotesからポインタへ畳む
- `env.subjects`: 2,000字の天井。超えると事実→対象の順に畳み、件数を`more_facts`・`more`に出す
- `anchor.pinned`: 字数の天井を持たず、本文ごと出す件数の上限（10件、`config.CHECKIN_PINNED_MAX_ITEMS`）だけを持つ

予算に数える枠の超過分は「削る」ではなく「件数と続きへのポインタに畳む」形で縮退する
ため、下表の complete/selected+remainder は「予算内に収まっている限りの」保証と読む。
応答全体の実質の上限は「10,000字＋control＋tag_notes 6,000字＋subjects 2,000字＋pinned」
で、最後の防波堤として応答全体を32,000字（`config.CHECKIN_HARD_MAX_CHARS`、クライアントが
受け取れる応答の大きさから決めた実用上限）に抑える。この上限は`truncated`を付けた後の
応答全体で測り、予算の後に足されるもの（宛先候補のmiddleware、add_activityの外側のキー）
の分として2,000字（と外側のキーの実測分）を空けておく。これを超えたときだけ、まずpinnedを
縮め、それでも超えれば削る枠を超過分だけ狭めた予算でもう一度削り、なお超えれば
`anchor.activity.description`を切る。削った枠のポインタに並べるtopicは先頭5件まで。

| フィールド | 保証種別 | 備考 |
|---|---|---|
| context.decisions | selected+remainder | 関連topic横断で新しい順に上位15件（`DECISIONS_FULL_LIMIT`）。`env.coverage.decisions` に "選抜件数/総件数" を明示。全体予算超過時はさらに末尾から削られ、分子も削った後の件数へ書き換わる |
| context.materials | selected+remainder | リレーション経由のカタログ形式。`env.coverage.materials` に総件数を明示。全体予算超過時はさらに末尾から削られ、分子も削った後の件数へ書き換わる |
| catalog.logs / context.latest_log | selected+remainder | 最新1件（`context.latest_log`）はcontent付き、残り（`catalog.logs`）はid+titleのカタログ。`env.coverage.logs` に総件数を明示。全体予算超過時はまずcatalog.logsが末尾から削られ、それでも収まらなければ最新1件がスタブ化される（このときのみ分子が0になる） |
| anchor.pinned | selected+remainder | activity自身とそのタグにpinされた対象をcontent付きで返す。全体予算10,000字には数えず、字数では縮めない。本文を持つ種類（decision・log・material）を合わせて10件（`config.CHECKIN_PINNED_MAX_ITEMS`）まで全文で出し、超えた分はid+title+字数+ポインタのスタブにする（decisions→logs→materialsの順、同じ種類の中は新しくpinした順に数える）。topic・activityのpinは数えずにそのまま出す。応答全体が実用上限（32,000字）を超えたときだけ、種別をまたいだ小さい順に丸ごと残し、枠をまたぐ1件は先頭を残して切りポインタを付け、残りはスタブになる（スタブの方が大きくなる小さな要素はそのまま残す） |
| env.subjects | selected+remainder（2,000字の天井付き） | この作業につながった機械・repoとタグが対応する対象の現行の事実。全体予算10,000字には数えない。天井を超えると、事実の多い対象の末尾から事実を`more_facts`へ、事実が尽きたら末尾の対象を`more`へ畳む（`truncated.subjects_over: true`） |
| env.tag_notes | complete（6,000字の天井付き） | セッション内初回遭遇時のタグのみ（`intent:`は毎回）。対象タグのnotesは全文。合計が天井を超えると大きいnotesから順に、天井超過を示す1行ポインタ（decayとは別の文言）へ縮退する（全体予算10,000字には数えない）。縮退したタグは配信済みにならず、天井の無い書き込み応答、または天井に収まる次のcheck_inで全文が届く。天井を超える状況が続くcheck_inでは全文が届かず、ポインタも1回出したあとは項目ごと出さない（`intent:`は毎回ポインタを出す）。項目ごと出さなくなったあとも`truncated.tag_notes_over: true`は立ったままになる（意図した挙動）。ポインタは同じセッション（サブエージェントは別枠）で1回だけ出る |
| catalog.map | selected+remainder | `get_map` によるリレーショングラフ（depth 1-2）。全体予算超過時に最初に削られる対象で、末尾から間引かれる |

## 3. RULES（MCP instructions）

| 項目 | 予算（字） | 保証種別 | 備考 |
|---|---:|---|---|
| MCP指示文の全文（RULES＋足した節） | ≤2,048（安全マージン1,900） | complete | MCPクライアント側で2,048字を超えると切り詰められる実態があるため、クライアントに届く指示文の全体（`build_instructions()` の戻り値。RULESの後ろに節を足す場合はその節も含み、リモートサーバー向けに頼み方の注記を足した版も含む）がこのハードリミット以内に収まることを回帰テストで保証する。RULESだけでも安全マージン1,900字以内を保つ。RULESの後ろに常時の振る舞いを並べる節を足すなら、使えるのは2,048字からRULESを引いた残りだけで、常時の振る舞いのうち上位だけに絞る。先頭にコンテキスト取得原則・アクティビティ運用・記録の使い分け・タグ運用を置き、末尾に `calm:man` skillへの導線1行を置く |
