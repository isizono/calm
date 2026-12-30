<!-- ccm-doc-sync
watch-tags: domain:calm, domain:cc-memory
watch-direction: true
watch-migrations: false
last-synced: 2026-09-23
last-synced-migration: 0077
-->

# CALM MCPツール仕様書 v0

## 0. 読み方

このドキュメントはツール横断の約束事と、docstringに収まらない返り値の形状だけを置く。各ツールの引数・返り値・用途は `src/main.py` の `@mcp.tool` デコレータ付き関数のdocstringが正本である。

- docstringにはクライアント側で2,048字を超えると切り詰められる制約があるため、収まりきらない返り値の形状・挙動の詳細（2.3・2.18・2.32・2.34〜2.39・3.2）と、複数ツールが共通で参照する約束事（「flavor共通引数」・4章）をここに置く。docstringから「詳細は本書の○節」と名指しされた節だけを残しており、節番号は参照元と対応するため変えない。
- 全ツールの一覧・引数表は `docs/spec/openapi.yaml`（`scripts/generate_openapi.py` が `mcp.list_tools()` から自動生成し、CIで乖離を検出する）と `docs/reference.md` を使う。
- ツール名・引数名・型名は外部APIとして直接参照されるためそのまま英語表記で残す。本文は常体（だ・である調）。
- CALM内部ID（D#/M#/A#/L#/T#）は本文では使わず、論理名（decision/material/activity/log/topic）で書く。

---

## 2. 各ツール詳細（docstringから参照される節のみ）

### 2.3 add_decisions

| 名前 | 型 | 必須 | デフォルト | 説明 |
| --- | --- | --- | --- | --- |
| items | list[object] | yes | - | 最大10件。各要素は `{topic_id, decision, reason, title?, tags?, propagate_to?, resolves?, supersedes?, ask?, closes_questions?}` |

**items詳細**:
- `decision`: 決定内容。題か本文が`[議論中]`で始まる要素（頭の空白は見ない）は`ITEM_ERROR`になり作られない。未決の論点はdecisionにせず、作業のgoalに人の条件（`actor='human'`）として置き、合意してからdecisionにする（`resolves`でその条件を閉じられる）。この印を持つ既存のdecisionは`pull_precedents`の判例から外れる（2.32）。
- `reason`: 決定の理由。任意で本文末尾に定型節（却下案:/適用条件:/適用外:/検証:/隣接確認:）を書ける。書式・各節の意味はdocs/precedent-format.mdが正本。節はすべて任意で、「該当なし」を埋める空項目・ダミー項目は書かないこと。
- `title`: 決定の要点を表す1行（35字以内）。check-in・timeline・search等の見出しに使われるため付与を推奨。省略時はdecision本文にfallback。タグに`layer:direction`を含む場合は必須（省略・空文字は当該itemが`errors`に`ITEM_ERROR`として格納され、decision自体は作成されない）。
- `tags`: 省略時はtopicのタグを継承。内容を表すタグを積極的に追加することが望ましい。namespace規約はdocs/architecture/invariants.mdの「タグnamespace」節を参照。
- `propagate_to`: `{type: "habit" | "tag_note", content: string, tag?: string}`。tagはtype="tag_note"のとき必須。type="tag_note"は教訓・注意点のみに使い、仕様・手順の全文転記には使わない。
- `resolves`: このdecisionが答えになるgoal条件のidの配列（`add_logs`の各itemも同じ引数を持つ）。同じitemのSAVEPOINTの中で、各条件を`state='satisfied'`・`bound=(decision, 新id)`・`last_satisfied_at`/`checked_at`=現在・`checked_by='claude'`にする。束縛先がaskなら、同じ書き込みでそのaskを振り分け済みまで進める。openなら呼び出しセッションを回答者としてanswered（回答本文は記録の題を引いた1行で、内部番号は書かない）にし、未振り分けのansweredならそのまま、decisionの記録ならpromoted（`promoted_decision_id`にその記録）、logの記録ならdismissed にする。どちらも`triage_reason`に答えを書いた記録の題と「resolvesで閉じた」を書き、手でtriageしたものと見分けられるようにする。答えはもう記録にあるので、振り分け待ちに残して同じ内容のdecisionを作らせない。条件が無い・openでない（人の答え未確認の条件は済みでも受け付け、この記録に結び直す。2.35の「人の答え未確認」）・goalが判定済み・activity/decision/log/materialに束縛済み（張り替えるとそのポインタを失う）・束縛先がまだ振り分けていないメタask（`answers_asks`と同じく、人のpromote裁定と配置を経て`resolve_ask`のtriageで閉じる）のいずれかなら当該itemが`ITEM_ERROR`になり、decisionも作られない。ただし、同じaskに結ばれた別の条件を`resolves`で閉じたときに一緒に閉じた条件（同じitemで2つのgoalの条件をまとめて渡した場合、別のitemや後の呼び出しで渡した場合）は、エラーにせず済んだものとして返す。askの振り分けは、同じitemで渡した条件を全部閉じてから、askごとに1回だけ行う。`add_material`には`resolves`が無い（materialは束縛先にはなれるので、materialで答えた待ちは`update_goal`の`edit`で束縛を張って`set`で閉じる）。
- `reflect`: 仕組みを外す・変える決定の、反映の確かめ方（4.1s）。
- `answers_asks`: このdecisionが答えになったaskのidの配列。人どうしの話し合いなどaskの外で決まったことを記録するとき、答えを待っていたaskを開いたまま残さないために渡す。goalの条件に結ばれていないaskでも、同じitemのSAVEPOINTの中で`resolves`の束縛先askと同じ進め方（openなら回答本文を記録の題から作ってanswered、続けてpromoted・`promoted_decision_id`にこのdecision、`triage_reason`に「resolvesで閉じた」、そのaskに結ばれたgoalの条件も`satisfied`にして束縛をこのdecisionへ）で振り分け済みまで進める。通知を希望したaskは回答として通知する。askが無い・openでも振り分け待ち（answeredで未triage）でもない・メタask（`kind='meta'`。一般化ルールの発効は人のpromote裁定と配置を経るため）なら当該itemが`ITEM_ERROR`になり、decisionも作られない。確かめるのは`resolves`より前なので、同じitemの`resolves`で同じaskが先に閉じた場合は二重に振り分けない。同じ呼び出しの別のitemにも同じaskを渡したときは、先のitemの決定に振り分けたまま、後のitemでは閉じ直さずエラーにもしない（後のitemの`answered_asks`には出ない）。語が似ているだけのaskを自動では閉じない（どのaskの答えかは呼んだ側が問いを読んで決める）。created要素に`answered_asks`（閉じたaskのidの配列）が付く。決定を記録した後に気づいたときは`resolve_ask(action="answer", decision_id=...)`（2.35）で閉じる。
- `supersedes`: このdecisionが置き換える古いdecisionのidの配列。同じitemのSAVEPOINTの中で置き換えの辺（`add_relation(relation_type="supersedes")`と同じ`decision_supersedes`の`replaces`の行）を張り、古いdecisionのpinを新しいdecisionへ移す。無いidを含むと当該itemが`ITEM_ERROR`になり、decisionも作られない。新しい合意が古い決定を覆すと分かっているときは、作成と同時にここで印を付ける（作成後に分かったときは`add_relation`で張る）。

- `ask`: この決定で答えた判断の履歴。`{decided_by, scope?, question?, context?, choices?, recommended?, chosen?, answer?}`。`answer`は人の言葉そのもの（言い換えない）で、askに結ぶときは決定の題から作った回答本文をこの言葉に置き換え、型のあるaskではここから答え方を読む（4.1r）。`decided_by`は必須で`"human"`（人が選んだ）か`"claude"`（人に委ねられてClaudeが選んだ）。`choices`は最大4件・各100字以内で、`choices`があれば`recommended`（選ぶ前に勧めた答え）と`chosen`（選ばれた答え）はそのどれかと一致しなければならない（推奨が覆されたかを比べるため、言い換えを許さない）。選択肢が無いときは`recommended`・`chosen`は自由文（500字以内）。知らないキーを渡すと当該itemが`ITEM_ERROR`になる。
  - `resolves`がaskに結ばれた条件を閉じるとき・`answers_asks`でaskを閉じるとき: そのask（取り下げ・見送り済みのものを除く）に`decided_by`・`chosen`を書き、`recommended`はaskにまだ無いときだけ埋める（問いを立てた側の推奨を上書きしない）。`chosen`・`decided_by`は回答時に残った値より優先する（人の回答を書き写しただけのaskを、委ねられてClaudeが選んだと直すのもここで行う）。`chosen`を省くと回答時に残った値を保つ。問い・背景・選択肢はaskにもうあるので、`question`/`context`/`choices`を渡すと`ITEM_ERROR`。askの選択肢にない`chosen`と、askにまだ推奨が無いときの選択肢にない`recommended`も`ITEM_ERROR`。同じaskの別の条件を先の`resolves`で一緒に閉じていた（`already_resolved`で返る）条件を渡したときも、そのaskに書く
  - 結ばれたaskが無いとき: その場で聞いて決めた判断として、askを1件作る。`question`必須。作るaskは`origin='inline'`、振り分け済み（`status='promoted'`・`triage='promote'`・`promoted_decision_id`にこのdecision、回答・振り分けの時刻は今）、`notify_wanted=0`。同じ問い（fingerprint一致）が受け箱で答えを待っている（openか、回答済みで振り分け前）なら、別の行を作らず`ITEM_ERROR`にして、そのaskのidを示して`answers_asks`に渡させる。回答本文は`chosen`、無ければdecisionの題（無ければ本文）。タグはdecisionの有効タグ（topicの継承込み）を`ask_tags`に写し、問いのembeddingはcommit後に足す。振り分け済みなので、同じ問いを後から`add_ask`で受け箱に積むと別の行になる
  - `answer`は、人の言葉の控えがあればそれと照らし、結果がcreated要素の`quote_check`に付く。控えのある会話で`decided_by="human"`なのに無ければ`ITEM_ERROR`（4.1u）
  - `scope`: 人の指示が効く範囲。`"activity"`（この窓が開いている作業）・`"activity:<id>"`・`"repo"`（この窓の作業場所のリポジトリ）・`"repo:<owner/name>"`・`"all"`（どの作業でも）。`decided_by="human"`のitemに無ければ`ITEM_ERROR`（`"claude"`なら任意）。created要素の`scope`に範囲の文が返る（4.1ae）
  - どちらも同じitemのSAVEPOINTの中で書くので、itemがエラーならaskも書かれない。created要素に`judged_asks`（`[{ask_id, created}]`。`created`は新しく作ったか）が付く
  - 人に選んでもらった決定・人に委ねられて選んだ決定に付ける。似た問いの過去の判断（誰が選んだか、推奨を覆したか）を後から引くための記録になる
  - 食い違うかもしれない作業（同じ線の終わっていない作業、`supersedes`の決定のトピックの作業、線の外で記録が近い作業3件まで。書いた窓の作業は除く）を探し、結果をcreated要素の`conflict_check.result`に「いた」「いなかった」「照らせなかった」の3通りで返す（4.1v）。見つかれば`conflict_check`に`{state: "確かめ中", partners: [作業の題], note}`も付き（`note`は書いた窓の返事が残っているときだけ付き、人が前の決定を置き換えた決定では付かない）、返事の欄（warnings）を置く。返事待ちはその応答から先頭に出続け、`reply_warning`で返す。人の声の決定なら相手の作業にも欄を置き、相手の窓の次の呼び出しの先頭に出す
  - 近い有効な決定があれば、created要素に`near_decisions`が付き、1件ずつ関係を返してもらう欄を置く（4.1t節）
  - `ask`の無いitemのcreated要素には`decided_by_missing`（誰が決めたかの印を求め、人の言葉なら印を付けて書き直し`supersedes`に入れるよう促す文）が付く。断らずに記録する

**返り値**: `{created: [...], errors: [...], related_decisions: [...], warnings?: [...], propagation_failed?: [...], open_asks_this_may_answer?: [...], open_asks_this_may_answer_hint?}`。
- `open_asks_this_may_answer`（作ったdecisionが答えになっていそうな、まだ開いているask。各`{decision_id, asks: [{id_raw, question, matched}]}`、decisionごとに最大3件）は、別の場で決まったことが人の受け箱に残ったaskの答えになっている場合に気づくための導線。突き合わせるのは新しい順に300件までの開いたaskで、askの問いの1行（自動askの頭の作業名を除く）の語のうち、ありふれていない語が記録と2つ以上重なるもの（大文字・小文字は区別しない、待ちを言い直しただけの記録は除く）。同じ呼び出しの`resolves`で閉じたaskはもうopenでないので出ない。該当が無ければキー自体を省く。同じ呼び出しの`answers_asks`で閉じたaskも出ない。中身を確かめて答えになっていれば`resolve_ask(action="answer", decision_id=そのdecision)`でそのaskをそのdecisionに振り分けて閉じ（新しいdecisionは作らない。積んだセッションが回答で起きる）、次からは記録の前に探して`answers_asks`に渡す、という案内を`open_asks_this_may_answer_hint`に添える。
- `warnings`（各`{index, unknown_keys, message}`）は、どの引数でもないキー（綴り違いや、`related`のような別のツールの引数）を渡したitemがあるときだけ付く。decisionは作成し、知らないキーの中身は保存しない。`add_logs`の応答にも同じ形で付く。
- `related_decisions`（応答トップレベル、呼び出し全体で同topic内の類似decision上位3件、各`{type, id, title, snippet}`。similarity降順、閾値未満・embeddingサーバー未起動・セッション内で提示済みのdecisionは含まれない）は既存decisionとの矛盾・重複に気づくための導線。置き換え済みのdecisionは外さずに`superseded_by: {id, title}`を足す（置き換えを辿った先の現行のdecision。取り下げた後継は数えない）。`add_logs` / `add_material`の`related_records`に混ざるdecisionも同じ。
- タグに`layer:direction`を含む要素には`existing_direction_decisions`（同domainの有効な方向性decision全件、自身除外・非ランク。旧運用の`[議論中]`のものは合意ではないので含めない）と`direction_note`（supersede/併存の判断を促す文言）も付く。
- `reason`に定型節があれば`precedent`（`{rejected_alternatives: 件数, scope: bool, verification_anchors: [文字列, ...], adjacent_check: [文字列, ...], warnings?: [文字列, ...]}`）をecho。書式ゆれ・空節・アンカー日付欠落等、または`intent:design`タグ付き要素で「隣接確認:」節が無い場合は`precedent_warnings`（文字列のリスト）も付く。いずれもsoft validationであり、decision作成自体は拒否しない。

**closes_questions**: この決定で答えを受け入れて閉じる、掲示板の問い（`question_to`を付けて投稿したログ。下の「掲示板の問いと返事」）のログidの配列。閉じた要素には`closed_questions`が付く。問いでない・取り下げ済み・すでに閉じているidを含むとそのitemは`ITEM_ERROR`になり、decisionも作られない。

**掲示板の問いと返事**（`add_logs`の各item）:
- 素タグ`board`のトピックへの投稿には、`question_to`（問い）・`reply_to`（返事）・`closes_questions`（締め）・`notice`（知らせ）のどれかが要る。1つも無いitemは`ITEM_ERROR`になり、選び方と、そのトピックで開いている問い（新しい順に5件まで）が`message`に入る。複数を同時に付けてよい。
- `notice`（`true`だけ）: 答えの要らない周知・経過と、問いの印が無い投稿への返事。印は残らず、`get_logs`では何も付かない投稿として見える。`board`以外のトピックに付けても何も起きない。
- `question_to`（str）: 素タグ`board`のトピックに問いとして投稿する。値は答えてほしい相手の別名で、相手が決まらない・もういないときだけ`"なし"`。`board`以外のトピックでは`ITEM_ERROR`。作られた要素に`question`（`{closer, reply_by, next}`）が付く。`closer`は締める役、`reply_by`は返事を待つ期限（置いてから4時間）、`next`は返事の届き方と、期限を過ぎたときと人に決めてほしいときにすること。
- `reply_to`（int）: 返事先の問いのログid。返事をしても問いは閉じない。
- `closes_questions`（list[int]）: このログで答えを受け入れて閉じる問いのログid。作られた要素に`closed_questions`が付く。
- `question_to`と`reply_to`は素タグ`board`のトピックへの投稿だけ。いずれもエラーの場合はそのitemのログを作らない。閉じた記録を取り下げると、問いは開いた状態に戻る。答えは元の話題の記録に書いて閉じるので、返事を書くトピックは問いと同じ掲示板でなくてよく、`closes_questions`はboard以外のトピックのログ・決定からも使える。閉じた問いへの返事も受け付ける（問いは閉じたまま）。
- 返事・答えの頼み・期限は、相手の窓の次の応答の先頭に1回ずつ載る（§4.1q）。
- 投稿で待機中の窓が起きる（Claude Codeの`hooks/ask_waiter_hook.py`）:
  - 対象の窓: ターンを終えた時点で、check_in中の完了していない作業がある窓。リモート接続・無人実行の窓は対象外。
  - 起きる投稿: その窓が出した開いた問いへの返事と、その窓の別名（`get_sessions`のalias）を`question_to`にした開いた問い。直近7日の投稿が対象。自分が書いた返事と、§4.1qでもう届いた返事では起きない。
  - 期限で起きる: その窓が出した開いた問いが、返事を待つ期限を過ぎて、まだ誰にも知らせていないとき。人と話している窓は起こさない（次の応答で届く）。引き取りと回数は投稿と同じ。
  - 引き取り: 問いを出した（宛てられた）窓がもう生きていなければ、その問いが出た（宛てた窓が最後にcheck_inした）作業で最後にターンを終えた待機1つが引き取る。宛てた窓が別名の対応表から消えた後は、引き取る窓の作業から自動生成される別名（`@ランタイム`・`-2`等の接尾辞を含む）だけを同じ作業あてとみなすので、手で付けた別名は引き取れない。
  - 回数: 1つの投稿で起きるのは1回・1窓。
  - 起きない場合: 印の無い投稿、`"なし"`や他の窓あての問い、問いを出した後に宛先の別名が変わった（別の作業へのcheck_inや`set_session_alias`）場合、その窓の会話の記録の末尾4MBの同じ行に投稿の題と番号がすでに出ている場合。
- 返事が15分たっても届かず、起きた窓も無ければ、下の「誰も片づけない回答」で記録役に渡る。
- `get_logs`の各ログは、問いなら`question_to`と`open`（取り下げた問いと閉じた問いはfalse）、返事なら`reply_to`を持つ。

**supersedes / pins_transferred**: `supersedes`を指定して作られた要素には、指定したid（重複を除いたもの）が`supersedes`として返り、pinが移ったときだけ移った件数が`pins_transferred`として付く。

**resolved_conditions**: `resolves`を指定して作られた要素にだけ付く`[{id_raw, goal_handle, already_resolved?}, ...]`（閉じた条件のidと、判定に進むためのgoalのhandle。同じaskの別の条件と一緒にもう閉じていた条件には`already_resolved: true`が付く）。`add_logs`の要素も同じ。

**propagation_failed**: propagate_toの伝搬が1件以上失敗した場合のみ付く配列。各要素は `{index, decision_id, type, tag?, message}`。decision自体の作成成否には影響しない（decisionは常に成功として作成される）ため、この配列を見ないと伝搬失敗（例: tag_note伝搬先タグの文字数上限超過）に気づけない。
**関連**: `add_habit` / `update_tag(notes=...)` と連動。

### 2.9b demote_tag_notes

tag notesの指定セクションを資材へ逐語退避し、notesを縮小するツールである。notesは全文置換APIしか持たないため、退避する見出し単位で本文を切り出し、退避先資材への書き込みとnotesの縮小を1トランザクションで行う。

| 名前 | 型 | 必須 | デフォルト | 説明 |
| --- | --- | --- | --- | --- |
| tag | string | yes | - | 対象タグ |
| sections | list[string] | yes | - | 退避する見出しテキストの配列。`## ` の有無は問わない（前後空白と先頭 `## ` を正規化して照合） |
| mode | string | no | "pointer" | `pointer`は退避後にnotes末尾へ1行ポインタを残す。`drop`はポインタも残さない |
| archive_material_id | int | no | null | 既存の退避先資材へ追記する。省略時は新規作成 |
| archive_tags | list[string] | no | null | 退避先資材のタグ。省略時は `[tag, "tag-notes-archive"]` |
| reason | string | no | null | 退避理由の1行。退避先資材の冒頭に入る |

**notesの3層分解**: notesは preamble（最初の `## ` 見出し行より前の本文、退避対象にできない）/ sections（`## ` 見出し単位のブロック列）/ trailer（末尾から連続する空行または `#audited-...` 等のハッシュタグのみの行、常にnotesに残る）の3層として扱う。

**制約**: `sections` に存在しない見出しを指定するとSECTION_NOT_FOUND、同一見出しが複数あるタグではAMBIGUOUS_SECTIONで拒否する。`archive_material_id` にretract済みまたは存在しないIDを指定するとVALIDATION_ERROR。退避後のnotesの書き込みが文字数上限（4000字）を超えて拒否された場合、退避先資材の作成・追記を含む変更全体がロールバックされる。全セクションを退避してnotesが空白のみになる場合、notesは空文字列になる。

**返り値**: `{tag, material_id, material_title, material_created, demoted_sections, pointers_added, notes_length: {before, after, ceiling, over_budget}, citations_converted}`。`notes_length.over_budget` は縮小後もなお天井を超えているかを示す（ラチェット則により、超えている間は縮む更新以外のあらゆる追記が拒否され続ける）。`citations_converted` は退避先資材の本文中で生ID参照が `{{cite:...}}` へ自動変換された件数。

**tag notes 記述規約**: notesに全文で置いてよいのは行動を変える取扱注意（教訓・落とし穴、環境知識）のみで（特定の機械・repoの事実は `set_subject` の facts に置く）、仕様スナップショット・運用手順・歴史記録は1行ポインタ、状態・進行ジャーナルは0行（書くこと自体を禁止）とする。規約全文はツールdocstring（`demote_tag_notes`）が正典。

### 2.18 check_in

| 名前 | 型 | 必須 | デフォルト | 説明 |
| --- | --- | --- | --- | --- |
| activity_id | int | yes | - | アクティビティID |

**返り値**: 5つの枠（`anchor`/`control`/`context`/`catalog`/`env`）に分けて返す。中身が空の枠・キーは省く（`anchor.activity`・`control.goal`・`env.coverage`・`env.session`は常に置く）。

- `anchor`: `{activity, breaches, pinned}`。`breaches`はこの作業に結ばれた人とのやりとりの破れ（二度聞き・黙って決めた・人が先に見つけた食い違い。signal_eventsの`precedent_miss`・`custom:silent_decision`・`custom:human_found_conflict`で`context.activity_id`がこの作業のもの）を新しい順に5件まで`{note, items: [{kind, summary, route?, at, count?}]}`で返す。積んだ窓と別の窓が受け取ると、その破れに次の窓へ返した印（`context.returned_at`）が付く
- `control`: `{remote_window, repeat_questions, reopened_waits, goal, previous_windows, title_check, confirm_still_happens, decisions_after_description, new_logs, asks, neighbor_asks, recent_settled_asks, orphan_asks, board_questions, decision_candidates, dependencies}`
- `context`: `{topics, activities, decisions, repo_rules, latest_log, materials}`。`repo_rules`はこの窓のリポジトリに限った人の決まり（`{repo, items: [{id_raw, title}], more?}`、4.1ae）
- `catalog`: `{logs, map}`
- `env`: `{tag_notes, subjects, hints, coverage, session, flow_guide, server_version, alerts, nearby_sessions, dashboard, notices}`。`server_version`は動いているサーバーの版（プラグインなら配置された版の名、gitのチェックアウトなら起動時のcommitの短い番号）。`subjects`はこの作業につながった機械・repoとタグが対応する対象の現行の事実（`{items, more?}`、確認から30日超・出典取り下げには`check`が付く）。セッション内でcheck_inを初めて呼んだときのみ`flow_guide`（コンテキスト取得の手がかり）も含まれる


`env.alerts`はDBの行数の異常減少の警告文で、異常が続く間はcheck_inのたびに入る（ヘルスチェックを走らせるのは、サーバー起動時、呼び出し元を特定できるときはその最初のcheck_in、前回が異常だったとき、定期スナップショットの取得間隔を過ぎたとき）。自動クローズは、いまcheck_inしているアクティビティを対象にしない。`env.dashboard`（アクティビティ一覧の表示用markdown）と`env.notices`（open ask・回答済み未捌きask、未トリアージのシグナル（ツール引数の渡し間違いは数えず、`audit_workflow`の`tool_misuse`だけで集計する）、検索の劣化、稼働サーバーの版ずれ（まだ動いていない直しの件数つき）、動いたか確かめる直しの件数（2.41節）、自動で閉じたアクティビティ、溜まった片付けの1件（4.1ad節）、ベータの改善案の案内）は、同じ呼び出し元セッションの最初のcheck_inにだけ付く。呼び出し元を特定できない（識別ヘッダを送らないクライアント）ときは毎回付き、サブエージェントの呼び出しには付かない。3キーは全体予算の外で足し、`dashboard`と`notices`はそれぞれ`CALM_INJECTION_BUDGET_*`の上限で切る（`alerts`は切らない）。`add_activity(check_in=True)`の`check_in_result`にも同じように付く。
`env.nearby_sessions`は、セッション台帳（`sessions`）で生きている他のセッションを最大5件、check_inのたびに付ける（全体予算の外。サブエージェントの呼び出しには付けず、該当が無ければキーを省く）。生きているとは、閉じておらず、起動器の心拍と最後のツール呼び出しの新しい方が1時間以内であること。台帳の列だけで決めるので、Codexやリモート接続のセッションも同じ扱いで載る。並びは、このactivityにcheck_inしている（`relation: "same_activity"`）→ このactivityと同じトピックか1段relatedなトピックの作業（`"near_topic"`）か、目印の一致（`reasons`）がある → その他、同じ段の中は最後に動いたのが新しい順。goalの条件の束縛でつながるorchの親子（このactivityの親、親の他の子、このactivityの子）にいるセッションは出さない。各件は`{harness, host, activity_title, idle_min, alias?, relation?, reasons?, activity_id_raw?}`で、`alias`は`get_sessions`と同じ別名（作業にcheck_inしていないセッションには付かない）、`reasons`は目印の強い・中くらいの一致を短い文で並べたもの（同じ外部リソース・同じエラー・同じファイルの重なり・同じブランチ。知らせの1日の上限を超えて届けなかった強い一致もここに出る。`docs/spec/db-schema.md`の`session_notes`節）、`idle_min`は最後に動いて（ツール呼び出しかcheck_in。起動器の心拍は数えない）からの分（動いた記録が無ければnull）。harness・hostは起動器が登録で申告した値で、申告の無い接続はnull。呼び出し元自身の行は出さず、セッションの識別子は載せない。

**共有意識の知らせ（全ツール共通）**: 呼び出し元のセッション宛てに、同じものを触っている別のセッションの知らせ（`session_notes`）が積まれていれば、応答の末尾に1件1〜2行のテキストを足し、`structured_content.shared_awareness`にも同じものを`[{text, harness, host, activity_title, kind, label, idle_min, peer_active, urgent}]`で入れる。例: 「共有意識: Codexのセッション（mac-mini）が「見回りの試走」で同じファイル2件（src/work_board/patrol.py ほか）を変更中。12分前に動いた。中身はその作業の記録へ。」。障害の対応が重なった急ぎの知らせ（`urgent`）は両方のセッションに届き、2行目で、どちらが続けるかを相手のセッションと決めてログに残すよう促す（人の受け箱には積まない）。1回の応答に2件まで、急ぎを除いて1セッション1日5件まで。内部の識別子は出さない。サブエージェントの呼び出しには載せず、親の呼び出しで届く。接続IDの無い呼び出し元には、`check_in`の応答でだけ、作業・日付ごとに1回渡す。積み方・届け方は`docs/spec/db-schema.md`の`session_notes`節。

応答の最初のキー`near_activities`は、題と説明の近い作業と、そこやこのactivityにいる別の窓（4.1p節）。

`control.decisions_after_description`は、このactivityの話題に、説明を最後に書いた時刻（`activities.description_updated_at`。書き換えの記録が無い作業は作った時刻）より後に残された決定があるときに付く`{count, latest, guide}`。`count`は取り下げ・置き換え済みと、効く範囲（4.1ae）の外の決定を除いた件数、`latest`は新しい3件の`{id_raw, title}`（題の無い決定は本文の先頭80字）。説明を書き直すと数え直す（題や状態だけの変更では数え直さない）。`control.confirm_still_happens`は、直しの作業（`intent:debug`、または`intent:implement`で題に「直す」「修正」「不具合」「バグ」などを含むもの）に付く、今のコードでまだ起きるかを先に確かめるよう促す案内文。

`control.goal`は、そのactivityのgoal機構上の現在状態と次の一手を1件返す（goal機構自体は `get_goal` 等のdocstring参照）。未定義（`label="undefined"`）・不要印（`label="not_needed"`）・goal付き（`label="active"|"judge_ready"|"closed"`）のいずれかで、goal付きなら`next`（今やるべきこと1件）を含む。組み立てで例外が出ても他のキーは失われず、`goal`キーに`{"error": {"code": "DATABASE_ERROR", ...}}`が入る。flavor指定時はremaining/terminal内の束縛先表示とopen_questionsのtitleだけが展開され、goalの文（statement・条件文・note等）は展開されない。
activity束縛の条件が1件以上あるgoalには`children`（内訳を1行にした文字列、例「子4: 達成1・進行中1・失敗未処理1・停止1」）が付く。手を打つべき子（失敗して未処理・止まっている）があれば`attention`（各`{condition_id_raw, title, mark, hint}`、markは`失敗`\|`止まっている`、最大3件）も付き、超過分は`attention_more`（`"他 N 件"`）に畳む。「止まっている」は、束縛先activityのgoalが未判定で、子を止めているopen askがある・heartbeatが`HEARTBEAT_TIMEOUT_MINUTES`（既定20分）を超えて途切れている・判定せずに完了している、のいずれかに当たること。`remaining`/`other_activities`/`terminal`はgoalブロックが目安の800字を超えると件数表示に畳まれるが、`children`・`attention`はこの畳み込みの対象外で、どれだけ子が多くても畳まれない。
`control.remote_window`は、起動器を通らない接続（リモート接続など）にだけ付く、二度聞きの申し出方と近い教訓（4.1ac）。

`control.repeat_questions`は、まだ原因を直していない二度聞き（`precedent_miss`）と、人が先に見つけた食い違い（`custom:human_found_conflict`）。`{note, items: [{summary, cause, answer?, earlier?, count?, previous_fixes?, wrong_replies?, how_to_fix, close}], more?}`で、何日たっても直して閉じるまで出る。対象は、この作業に結ばれたものか、同じリポジトリ（worktreeは本体と同じとみなす）の窓が積んだもの。積んだ窓か見る窓の場所がサーバーから分からない接続では、同じ`domain:`タグの作業・記録に結ばれたもの。再発したもの、窓が確かめて積んだもの、回数の多いものの順に最大3件で、残りは`more`に件数だけ出す。サブエージェント・headlessの呼び出しには出さない。`how_to_fix`は原因ごとの直し方で、記録に無かったなら人の決定として残す、届いていなかったなら別名・タグ・つながり・ピンで届くようにする、見なかったなら聞く前の確かめをフィードバックエントリに足す。`close`は直したあとに呼ぶ`update_signal`の形。

`control.reopened_waits`は、答えとして結んでいた記録が取り下げられて開き直した人の待ち（4.2）のうち、まだ何にも結ばれていないもの。`{note, items: [{condition_id_raw, statement, reason}], more?}`で3件まで、残りは`more`に件数。結び直す・見送るまで毎回出る。

人の答えを決定に残したとき（`add_decisions`の`ask.decided_by="human"`、`resolve_ask`での決定への振り分け。見るのは人が答えた印`decided_by="human"`のあるaskだけで、askボードからの回答には付くが、`resolve_ask(action="answer")`に`decision_id`なしで書いた回答には付かないので対象外）、その問いに人が前にも答えていれば、サーバーが二度聞きの候補として積み、応答（`add_decisions`ではcreated要素）に`repeat_question`（`{note, signal_id, earlier, earlier_answer, cause, how_to_fix, close, …}`）が付く。hookの動かない接続でも働く。同じ問いとは、問いの文が同じか、語が短い方の7.5割・長い方の半分以上重なり番号も同じもの。置き換えられた・取り消された決定の答え、別の`domain:`の問い、その都度の許し（「〜してよいか」）、同じ窓が残した答え、10分以内の書き直しは比べない。原因はサーバーの見立てで、前の答えがその窓の検索・取得の結果に出ていれば「見なかった」、出ていなければ「届いていなかった」。同じ窓が自分でも積めば1件にまとまって窓の原因が残り、見送った候補と似たものはもう積まない。

`report_signal`でこの2種を積むときは、`context.route`（`A`=記録に無かった / `B`=届いていなかった / `C`=見なかった）と、前の答えの記録`refs`（`A`では代わりに`detail`に人の答えでもよい）が無いと`VALIDATION_ERROR`になる。似た行（要約が同じ、同じ記録か置き換えた先の決定を指す、または同じ範囲で要約の語が重なる）がまだ直っていなければそこへまとめて`occurrence_count`を増やし、直して閉じてあれば`previous_fixes`（前の原因・直し方・閉じた時刻）を付けて`new`に戻し、応答に`reopened`が付く。見送った（`dismissed`）行は戻さない。`context.signal_id`を渡すと、その行の原因・記録だけを書き直す。食い違いのときは、`refs`の決定が前に食い違いの警告を出していて窓が「両立する」（`compatible`）と返していれば、その返事を誤りとして`context.wrong_replies`に残す。原因の付いた行を`update_signal`で閉じるには、記録に無かったものは人の決定（`decided_by="human"`）への`promoted`、ほかは直し方の`fix`が要る。確かめるのは人の決定・`fix`があることまでで、その決定や直し方がこの件に合っているかは見ない。

`anchor.pinned.decisions`の各要素は、未resolveなdestabilizesエッジを持つ場合のみdestabilizationが付く。
このactivityを`add_ask`のblocksでblockしているaskが1件以上あるときのみ`control.asks: {awaiting_answer, awaiting_triage}`が追加される（無ければキー自体が無い）。`awaiting_answer`はstatus='open'のask一覧（各`{id_raw, question, last_seen_at}`）、`awaiting_triage`はstatus='answered'かつ未トリアージのask一覧（各`{id_raw, question, answer_body, last_seen_at}`）。activities.statusがcompleted以外のときのみ配達され、promoted/dismissed/withdrawn済みのaskは配達されない。合わせて新しい順に最大5件、超過分は`more`（件数）と`next`（`get_asks`へのポインタ）に畳む。`awaiting_triage`の存在自体が「resolve_ask(action="triage")で振り分けるべき」という状態情報であり、`env.hints`にはこの旨のテキストを重複させない。activityが紐づくdomain:タグのnotesが推奨文字数の上限を超えている場合、`env.hints`に整理を促す文言（`notes_over_budget`）が1件追加される。他のimmediate hintと異なり恒久抑制マーカーは効かず、超過が解消するまで発火し続ける（`demote_tag_notes`でnotesを資材へ退避して縮めることを想定した設計）。
`control.neighbor_asks`は、このactivityと隣の作業（goalの親子関係にある作業、`depends_on`でつながる作業。向きは問わない）を止めている、未決（open）または回答済み未トリアージのaskのうち、このactivity自身は止めていないもの。`{items: [{id_raw, question, status, activity}], more?, next?}`で、`activity`はどの作業のaskかを示す作業の題。回答本文は載せない。`control.recent_settled_asks`は、このactivityと隣の作業を止めていたaskのうちトリアージから7日以内のもの。`{items: [{id_raw, question, activity, outcome, detail}], more?, next?}`で、`outcome`は`promoted`|`dismissed`、`detail`はpromoteなら昇格先decisionの見出し、dismissなら却下理由。どちらも新しい順に最大3件、超過分は`more`（件数）と`next`（超過したaskを止めている作業ごとの`get_asks(blocking_activity_id=<その作業>, status=null)`へのポインタ。最大3件）に畳み、該当が無ければキー自体を省く。`control`は10,000字の予算に数えない枠なので、予算の切り詰め対象は変わらない。
`control.orphan_asks`は、このactivityの下の作業（goalの条件で結んだ子・孫…。同じgoalを共有する作業同士は数えない）を止めていたaskのうち、回答済みのまま振り分けられておらず、拾い手がいないもの。拾い手がいないとは、回答から`CALM_ASK_ORPHAN_GRACE_SEC`（既定300秒）たっても、質問したセッションも、止めている作業かその上の統合の作業に最後にcheck_inした対話のセッションも、セッション台帳で生きていないこと（閉じておらず、起動器の心拍があるなら途絶えていないものを生きているとみなす。作業の線にいるセッションとしては呼び出し元自身を数えないが、質問したセッションとしては数える）。呼び出し元がサブエージェントか無人実行（headless）なら出さない（範囲の決まった仕事に別のaskを拾わせないため）。ここに出したaskは`neighbor_asks`からは外す。`{items: [{id_raw, question, answer_body, activity, answer_truncated?}], guide, more?, next?}`で、`answer_body`は300字まで、`guide`は引き取り方（止めていた作業にcheck_inして続ける、決定に残すか振り分けて閉じる、作業が閉じていれば付け替える）の案内。新しい順に最大3件、超過分は`neighbor_asks`と同じく`more`と`next`に畳み、該当が無ければキー自体を省く。リモート接続の窓はhookで起こされないので、統合の作業にcheck_inした時点でここから回答を拾う。
`control.new_logs`は、子を持つactivity（判定前のgoalに、別のactivityへ結んだ条件があるもの。同じgoalを共有するactivity同士は子に数えない）にだけ付く、前回のcheck_in以降にこのactivityへ届いたログ。届いたログとは、`context.latest_log`・`catalog.logs`と同じく、このactivityに直接関連するtopicに属する、取り消していないログで、子の作業をするセッションは報告をここへ`add_logs`で書く。`{items: [{id_raw, title, created_at}], more?, next?}`で新しい順に最大5件、超過分は`more`（件数）と`next`（出しきれなかったログのうち新しい10件の`get_by_ids`へのポインタ）に畳む。どこまで読んだかはactivityの`last_read_log_id`に、読んだ時点のログ全体の最大のidとして残す（ログのidは書いた順に増えるので、後からtopicを関連づけても、前回より前に書かれたログは届いたことにならない）。応答を最後まで組み立てられて`new_logs`が削られずに残ったとき（届いたログが無ければいつでも）だけ進め、戻さない（失敗・予算で削られたときは次のcheck_inでもう一度出る）。まだ一度も数えていないactivity（`last_read_log_id`がNULL）では何も出さず、その時点から数え始める。セッションの入れ替わりに関わらずactivityの側で読んだ位置を持つので、まとめ役を引き継いだ窓口にも前回から届いた報告が出る。サーバー内で差分を知らせる仕組み（check_in以後のツール呼び出しに付くベル）とは別で、そちらは変わらない。
`control.title_check`は、題が今の中身と合っていなければ`update_activity`の`title`で付け直すよう促す案内文で、check_inのたびに付く。`add_activity`の作成直後のcheck_inと、仕事の一部だけを任された呼び出し元（サブエージェント・headless）には付かない。サーバーは題を生成せず、着手したAIが付け直す。`update_activity`は題が変わるとき、前の題を説明の末尾に「前の題: 」で始まる行として残し、後から説明を全文で書き換えてもその行は残る。

`control.unrecorded_wait`は、このactivityが題名の印（`[未合意]`など）・説明の言い回し・止まっている理由（`stop_holder`が`human`）で人の返事待ちを示すのに、それを止めるopenのaskも、goal（未判定）の人担当のopen条件も無いときだけ付く案内文。人待ちの真実源はaskとgoalの人の条件で、印だけの待ちは`get_overview`の人待ちに出ないため、`add_ask`か`update_goal`で条件にするよう促す（4.1b）。
`control.board_questions`は、掲示板の開いた問い。対象は、このactivityの関連topicとその隣のtopicのうち素タグ`board`のものに置かれた問いと、このactivityから出した問い。`{items: [{id_raw, title, mine?, replied?}], more?, guide?}`で、`items`は最大3件（titleは60字で切る）、超過分は`more`（件数）に畳む。自分の問いで3枠が埋まるときも、他の問いがあれば1枠はそれに回す（外れた自分の問いは`more`に数える）。このactivityか呼び出し元セッションから出した問いには`mine`と返事の有無`replied`が付き、返事のある自分の問い、自分の問い、新しい順に並ぶ。`guide`は、他の問いがあれば「答えを知っていれば返事を書いてください」、返事のある自分の問いがあれば読んで`closes_questions`で閉じる案内。該当が無ければキー自体を省く。作業を持たない窓には届かない。待機中の窓が投稿で起きる条件は「掲示板の問いと返事」、返事などが次の応答で届く決まりは§4.1qを参照。

`control.decision_candidates`は、記録役が決定事項の候補として退避したmaterial（素タグ`recorder-decision-candidate`）のうち、閉じていないものを新しい順に出す。対象は、このactivityに直接つながる候補と、このactivityの関連topicに属する候補。閉じているとは、retractされている、またはdecisionとの関係（`add_relation`）を持つこと。`{items: [{id_raw, title}], guide, more?}`で、`items`は最大3件（titleは60字で切る）、超過分は`more`（残りの件数）に畳む（ポインタは付けない。閉じると残りが次のcheck_inで出る）。`guide`は閉じ方の案内で、本文に明示的な承認があれば`add_decisions`で決定事項にして候補と`add_relation`で結ぶ（同じ決定事項が既にあればそれと結ぶ）、合意でなかったなら`retract`、曖昧ならユーザーに確かめる、という内容。該当が無ければキー自体を省く。`control`の3,000字の天井の中に収まるよう件数とtitleの長さを絞っている。
`env.session`は呼び出し元のClaude Code CLIプロセスを解決できた場合`{"name": str, "alias": str, "alias_collision": bool}`、解決できない場合（非CLIクライアント、launcher登録が間に合っていない起動直後等）は`{"registered": false, "reason": "cli_unresolved"}`。このセッション別名レジストリ更新はベストエフォートであり、失敗してもcheck_in本体は成功応答を返す。`alias_collision`がtrueの場合にユーザーへ伝えるかどうかは呼び出し側（check-inスキル等）の責務であり、`env.hints`には重複させない。詳細は2.42bを参照。
応答全体が10,000字を超えるときは`truncated`キーが付く（`{budget, before, after, over_budget, cuts: [{section, kept, cut, next?}, ...]}`）。`section`はドット区切りの入れ子パス（例: `anchor.pinned`、`catalog.map`）。`catalog.map`/`catalog.logs`/`context.materials`/`context.activities`/`context.decisions`/`context.latest_log`の順に切り詰められる。次の4つはこの10,000字に数えない。`control`（goal/asks/dependencies等）は3,000字の天井を持つが、超えても`truncated.control_over`を立てるだけで畳まない。`env.tag_notes`は6,000字、`env.subjects`は2,000字の天井を持ち、超えると畳んで`truncated.tag_notes_over`/`subjects_over`を立てる（`tag_notes_over`は、2回目以降に畳んだ項目を出さなくなった呼び出しでも立ったままになる）。`anchor.pinned`は字数の天井を持たず、本文を持つ種類（decision・log・material）を合わせて10件（`CALM_CHECKIN_PINNED_MAX_ITEMS`）まで全文で出し、超えた分は`{id_raw, title, chars, next}`のスタブにする（`cuts`に`anchor.pinned`の行が付く）。したがって応答の実質の上限は「10,000字＋control＋tag_notes 6,000字＋subjects 2,000字＋pinned」で、最後の防波堤として応答全体を32,000字に抑える。この32,000字は`truncated`を付けた後の全体で測り、予算の後に足されるもの（宛先候補、add_activityの外側のキー）の分を空けておく。これを超えたときだけ、pinnedの大きい要素の先頭を残して切り（`content_truncated`とポインタが付き、`cuts`の行に`hard_max: true`）、それでも超えれば削る枠を超過分だけ狭めてもう一度削り（その`cuts`の行にも`hard_max: true`）、なお超えれば`anchor.activity.description`を切る（`truncated.hard_max`）。手段を使い切っても超えるときは`truncated.hard_max_unmet: true`を立てる。`cuts[].next`のtopicごとのポインタは先頭5件まで。
**副作用**: statusがin_progress以外なら自動的にin_progressに更新し、in_progressにできたらheartbeatを今にする（どちらも応答の組み立てより先にコミットする。再オープンしたactivityを止めているaskを拾うため）。応答の組み立てや、その後の最終化（flavorの展開・全体予算）が例外で終わり`DATABASE_ERROR`を返すときは、status・更新日時・heartbeatと、セッション別名レジストリの行をcheck_in前の値に戻す（その間に別の書き込みでstatusや行が変わっていれば戻さない）。add_activity(check_in=True)の中のcheck_inも同じ。
**呼び出し基準**: 既存アクティビティに関連する作業を始めるとき。

### 2.19 対象への自動リンク（add_activity / add_decisions / add_logs / add_material）

記録を新しく書くと、本文に対象（`set_subject`で登録した機械・repo）の別名が出ていれば、その記録と対象を`about`でつなぐ（`get_subject`の`recent_links`と`check_in`の`env.subjects`に出る）。

- 使うのは`auto_link`がtrueの別名（3文字以上）だけ。handleは使わない。本文で拾いたい名前は別名として登録する
- 見る列: activity=title・description、decision=title・decision（reasonは見ない。却下案で別の対象に触れることが多いため）、log=title・content、material=title・content
- 大文字小文字は区別しない。別名の端と同じ種類の文字（英数字・漢字・カタカナ）が隣にあれば別の語とみなす（`calm`は`calmly`に、`Linux機`は`Linux機能`に当たらない）
- 書き込みと同じトランザクションの中で行い、失敗しても記録の書き込みは巻き込まない（自動リンクだけが無くなる）
- 新しく書いたときだけ。更新（`update_activity`・`update_material`）やimport_bundleでは張らない。張り直し・外すのは`set_subject`の`link`/`unlink`
- この自動リンクを含め、ツールの呼び出しに伴ってサーバーが自分で状態を変える箇所は、`docs/architecture/invariants.md` の「自動で状態が変わるもの」に一覧がある

### 2.32 pull_precedents

| 名前 | 型 | 必須 | デフォルト | 説明 |
| --- | --- | --- | --- | --- |
| context | string | yes | - | これから決めようとしている論点の記述（自由記述、2文字以上）。routingのクエリ兼telemetry用（topic_ids指定時も必須） |
| topic_ids | list[int] | no | null | 対象topicを明示指定してroutingをスキップする（embeddingサーバー停止時でも動作する） |
| k | int | no | 3 | routingで採用するtopic数の上限（1〜5にclamp） |
| budget_chars | int | no | null | 本文展開の文字数予算。省略時はconfig既定値（`get_config()`の`precedent_budget_chars`で確認可） |
| include_materials | bool | no | true | decision/topicに紐づくmaterialカタログを同時展開する（30件で打ち切り、超過時`materials_truncated=true`） |

**返り値**: `{guarantee, routing, topics, budget, truncated, materials_truncated}`。`guarantee`は`enumerated`（routing成立・全件列挙完了）/ `routing_miss`（近傍topicなし）/ `routing_unavailable`（embeddingサーバー停止）のいずれか。`routing.mode`は`vector`（embedding routingで解決）/ `explicit`（topic_ids指定でrouting skip）/ `unavailable`（embeddingサーバー停止でrouting不能）。`routing.candidates`は各`{topic_id_raw, title, distance, selected}`（topic_ids指定時はdistanceなし。存在しないtopic_idを指定した場合は`{topic_id_raw, error: "not_found"}`）。`topics[].decisions`各要素は`detail="full"`（本文展開）または`detail="index"`（id/title等のみ、`get_by_ids`で本文追補可）。`detail="full"`のdecisionには`archived_tags`（{tag, archived_reason}の配列、該当なしでも空配列で常に付く）が付く。`detail="index"`のdecisionはtags自体を持たないためarchived_tagsも付かない。`budget`は本文予算（`budget_chars`）の配分結果（`limit/used/full/index_only`）に加え、レスポンス全体の実測文字数が実サイズ上限（既定32000字、`CALM_PRECEDENT_RESPONSE_CHARS_MAX`）を超えた場合の追加降格結果を`response_chars`（`{limit, measured, demoted}`）として持つ。full itemは配分順の逆順で`detail="index"`へ`demoted`件数分降格され、それでも超過するときは`topics[].materials`が`{type, id_raw, title}`のみへ縮退し`materials_truncated=true`になる。`response_chars.measured`はflavorの展開・`tag_notes`・`archived_tags`を足した後の、ツールが返す応答全体の字数（降格の判定はサービス層でそれらを足す前の字数で行うため、`measured`が`limit`を超えることがある）。`response_chars`は`guarantee=enumerated`かつ対象decisionが1件以上のときのみ付与され、`routing_miss`/`routing_unavailable`時や対象topicのdecisionが0件のときは`budget`に`response_chars`キー自体が無い（この場合の状態は`guarantee`が既に開示している）。
`topics[].decisions`の`material_ids`/`linked_decision_ids`はdecision↔material間の関連付けを表す。
**動作**: `search`がランクtop-Nの確率的発見であるのに対し、本ツールは選ばれたtopicの非retract decisionを全件（最低でも索引粒度で）応答に含めることを保証する。ただし題か本文が`[議論中]`で始まるdecision（未決の論点をdecisionとして残していた旧運用の行。今は`add_decisions`が受け付けない）は判例ではないので含めず、`decisions_total`にも数えない。read-only（statusを更新する副作用なし）。
**関連**: 設計・裁定の前に近傍topicの判例を網羅確認したい場面で`get_decisions`/`check_in`のChoose節から参照される。

### 2.34 audit_workflow

運用の詰まり・摩擦を検出器ごとに数える点検ツールである。判定はすべてサーバー側の集計で行う。

| 名前 | 型 | 必須 | デフォルト | 説明 |
| --- | --- | --- | --- | --- |
| days | int | no | 7 | 窓の日数（1〜3650）。`stale_in_progress`では停滞とみなす日数 |
| detectors | list[string] | no | null | 使う検出器。省略時は全部 |
| record | bool | no | false | trueのとき、結果を資材に残し、増えた検出をsignalに積む |

**返り値**: `{generated_at, window: {days, since, until}, findings, skipped}`。`record=true`のときは`recorded`が加わる。
- `findings[]`: `{detector, severity, count, delta_vs_last, examples, why, fix_hint}`。`severity`は`low`/`medium`/`high`。`delta_vs_last`は前回の記録との差で、比べる記録が無ければnull。`examples`は最大5件の`{type, id_raw, title, age_days}`（`id_raw`は整数。実体のない実例ではnull）。`fix_hint`は次に呼ぶツールと引数の`{tool, args}`。件数0の検出器は載らない。
- `skipped[]`: `{detector, reason}`。前提を満たさず件数を出せなかった検出器で、0件とは区別する。
- `recorded`: `{material_id, signals}`。`signals`は`report_signal`と同じ応答の配列。資材の保存に失敗したときは`{error}`、signalの記録に失敗したときは`error`が加わる。

**検出器**:

| 名前 | 数えるもの | 前回比の基準 |
| --- | --- | --- |
| `stale_in_progress` | 最終更新とheartbeatの新しい方が`days`日より古い、in_progressのアクティビティ | 同じ`days`の記録 |
| `closed_goal_leftover` | 判定済み（`closed=1`）のgoalに残ったopenの条件。`judge_goal`は判定時に残りをwaivedにするので、出るのは判定で見送るようになる前の旧データ（保守スクリプト`scripts/waive_closed_goal_leftovers.py`の`--apply`で一度だけ片付ける。書き換える前にmanualのスナップショットを取る）。判定時に見送らない古い版のサーバーが同じDBに書いている間は、新しく判定したgoalでも出続ける | 直近の記録 |
| `human_wait_age` | 未判定goalの人担当のopen条件（紐づく作業が無いgoalも含む。回答済みで振り分け前のaskに束縛された条件は、答えが出ているので数えない）と、その条件に束縛されていないopenのask（条件に束縛されたaskは条件の行で数える）。待ち始めの古い順 | 直近の記録 |
| `auto_ask_noise` | 期間内に作られた自動ask（`stop-escalation`タグ）。割合と取り下げ率は`why`に書く。分子・分母とも受け箱に積んだask（`origin=inbox`）だけを数える | 同じ`days`の記録 |
| `tool_misuse` | 期間内に発生があった、dismissed以外のツール引数エラー。findingはツールごとに1件。既知の別名でも前回の記録でもない引数名は、`type="arg_alias_candidate"`の実例と`why`に出す | 直近の記録との累計の差 |
| `handback_friction` | 内部IDガードが`SubagentHandback`を止めた回数 | 同じ`days`の記録 |

**severity**（しきい値の根拠は`src/services/workflow_audit_service.py`の冒頭のコメント）:

| 名前 | medium | high |
| --- | --- | --- |
| `stale_in_progress` | 30日以上のものが5件、または全体で20件 | 30日以上のものが20件 |
| `closed_goal_leftover` | 20件 | 100件 |
| `human_wait_age` | 最も古いものが14日以上 | 30日以上のものが5件 |
| `auto_ask_noise` | 取り下げ率50%以上、または割合30%以上 | 取り下げ率50%以上かつ5件以上 |
| `tool_misuse` | 増分3回 | 増分10回 |
| `handback_friction` | 5回 | 20回 |

`tool_misuse`は、前回の記録が無いときは増分の代わりに、期間内だと確実に言える回数（期間内に初めて出た行は全回数、それより前からある行は1回）で見る。

**注意点**:
- `tool_misuse`の`count`は、期間内に最後の発生があった行の累計で、期間内の回数の上限である。signalは同じ内容の再発を1行に畳み、発生時刻を1回ずつは持たない。`delta_vs_last`は累計の差なので、前回の記録以降の増分になる。
- `handback_friction`は、サーバーが動く機械の`~/.cc-memory/logs/preblock_hook.jsonl`を数える。signalの`guard_block`はツールを区別せず1行に畳むため、ツール別の回数を持たない。
- 前回比の基準は、タグ`workflow-audit`の資材の末尾にあるJSONである。検出器ごとに、その検出器を測った最新の記録を引く。取り消した資材と、JSONを読めない資材は基準にしない。
- `record=true`でも、比べる記録が無い検出器の結果はsignalに積まない（初回は基準を作るだけ）。

**副作用**: `record=false`では無い（検出中のDB接続は`query_only`）。`record=true`では資材1件の追加と、増えた検出ごとの`custom:workflow_smell`のsignalの記録。


### 2.35 add_ask

**同一問いの集約（dedup）**: 正規化後のquestionのfingerprintが一致するask（同じ問い）が答え待ち（open）で既にあれば、新規行を作らず出現回数（`occurrence_count`）を+1する。`blocks`と要求元セッションはUNIONで追記し、最終出現時刻を進める。`add_ask`ツールで積む`kind="ask"`の問いでは、問いの文・`choices`・`recommended`・`context`・`ask_type`・`risks`を今回のものに替え（4.1x）、`kind`/`notify`は初回の値を保つ。ツールを通らない自動の問いとメタaskでは、`context`だけを今回の値にし、`choices`/`recommended`は初回の値を保つ（`ask_type`・`risks`は、初回に無かったときだけ入れる）。`due_on`はどの問いでも、渡せば今回の値で上書きする。`tags`はこのaskにまだ1件も紐付いていない場合のみ解決・付与する（タグ解決自体が失敗した場合は、次回の同一問いの再postで再試行される）。answered/promoted/dismissed/withdrawnの同一問いは別のライフとして新規行になる（訂正は新規postで行い、リンクは張らない）。

**判断の履歴（推奨・選ばれた答え・誰が選んだか）**: `recommended`（任意、選ぶ前に勧めた答え）を渡すと残す。`choices`があればそのどれかと一致しなければならず（外れるとVALIDATION_ERROR）、無ければ自由文（500字以内）。回答が`choices`のどれかと完全に一致すれば、それを`chosen`（選ばれた答え）に残す。誰が選んだか（`decided_by`）は、ダッシュボードのPOST API（`/api/asks/{id}/answer`）で答えたときだけ`'human'`にする。`resolve_ask`のanswerはツールを呼んだClaudeが人の答えを書き写したのか自分で選んだのかを区別できないので、記録の`resolves`でopenのaskが答えられたときと同じく`decided_by`を空（分からない）のままにし、決定に残すときに同じitemの`ask`（2.3）で`"human"`か`"claude"`と書く。`get_asks`の各askは`origin`（`inbox`=受け箱に積んだ問い、`inline`=その場で決めて`add_decisions`の`ask`で残した判断）・`recommended`・`chosen`・`decided_by`と、`choices`があり推奨と選ばれた答えの両方があるときだけ真偽の入る`overrode_recommendation`（推奨を覆したか。片方でも無いか、`choices`の無い問いならnull。選択肢の無い問いの推奨・答えは自由文で、言い回しの違いを覆したと数えないため）を持つ。`get_asks`の応答では、値がnullの項目（未回答の`answer_body`、`promoted_decision_id_raw`、`recommended`等）はキーごと省く。`choices`と`overrode_recommendation`だけはnullでも付く。`include_stats`の集計には`by_origin`と、型のある問いの`by_type`（4.1r）が付き、`by_status`と直近30日の件数には両方のoriginが入る。

**宛先と読める形**: `kind="ask"`では`to`・`decide`・`question`が必須で、型により`choices`・`effects`・`recommended`・`reason`も要る。欠け・人に通じない番号や呼び名・近い開いた問いがあれば、積まずに直し方を返す（4.1x）。

**問いの型**: `ask_type`は`kind="ask"`で必須、`risks`は任意（省くと必ず人に聞く）。型によっては受け箱に積まず、おすすめで答え済みにして返す（4.1r）。

**goalの人の条件への結びつけ**: 人を待つ状態の正本はgoalの人の条件（`actor='human'`）なので、askはそのどれかの束縛先になる。askの行を書いたのと同じトランザクションで次を行い、結んだ条件を`goal_conditions`（各`{condition_id_raw, goal_handle, created}`）として返す。
- `condition_ids`を渡したとき: それらの条件をこのaskに束縛する（`bound={type:'ask', id}`）。条件はopen・`actor='human'`・未判定のgoalのもので、まだ何にも束縛されていない（かこのaskに束縛済みの）ものに限り、外れるとVALIDATION_ERRORでask自体も作られない。足す条件は無い
- 渡さないとき（`kind="meta"`のメタaskは作業の答え待ちではないので、渡さなければ何も結ばない）: `blocks`の作業が紐づく未判定のgoalごとに、このaskに束縛した条件がまだ無ければ、問いをそのまま文にしたopenの人の条件を足して束縛する（`created: true`）。同じ問いの再投稿（dedup）では既存の条件を返し、足さない。同じ問いを下げたときに残した待ち（印があり、openで何にも束縛されていない、文が同じ条件）があれば、足さずにその条件を束縛し直す（`created: false`）。足した条件を外すときは`update_goal`の`set`で`waived`にする（noteに理由）
- goalの無い（未定義・不要印の）か、goalが判定済みの、completedでない作業が`blocks`にあれば、その作業のidを`goal_unlinked`に、`set_goal`でgoalと人の条件を作る（判定済みなら差し戻す）よう促す`goal_hint`を付ける
- 足した条件の`note`には、`add_ask`が自動で足した印（`askの起票で自動で足した`）を入れる
- askが閉じると、結んだ条件（未判定のgoalのopenのもの）も同じ書き込みで閉じる。閉じた条件の`note`の頭に自動で閉じた印と理由を足し、`checked_by='claude'`にする。戻すときは`update_goal`でopenに戻す。判定済みのgoalの条件はaskが閉じても触らず、`update_goal(reopen_reason=...)`で差し戻したときに、判定より後に閉じたaskの条件をaskの今の状態に合わせて同じように閉じる
  - `resolve_ask`のtriage: promoteは`satisfied`にして束縛を昇格したdecisionに向け替え、dismissは`satisfied`にする（束縛はaskのまま）。応答に閉じた条件を`goal_conditions_closed`で返す
  - `resolve_ask`のwithdraw: `add_ask`が足した条件（印のあるもの）は`waived`にし、`condition_ids`で結んだ既存の条件は待ちがaskより前からあるので束縛だけを外してopenに残す。応答は同じく`goal_conditions_closed`
  - 不在時の自動ask（ベータ機能`absent-ask`）を、人が戻った・新しい依頼に置き換わったことでhookが取り下げる場合は、答えを確かめていないので`add_ask`が足した条件も`waived`にせず、束縛を外してopenに残す。次の人の発話で、残った条件の番号と問いの頭をセッションに知らせる
  - 答えを書いた記録の`resolves`（2.3）: 閉じた条件の束縛をその記録に向け、askを振り分け済みまで進める。askが二つ以上のgoalの作業を止めていたときは、同じaskに結ばれたほかのgoalの条件も`satisfied`にして束縛をその記録に向ける

**通知**: `notify=True`（既定）のaskは、`resolve_ask`のanswer、またはtriageのdismissが実行されると`notify_path`（`<CALM_ASK_NOTIFY_DIR>/<ask_id>.notify`）へ1行追記される（外部の受け手向け。CALMのhookはこのファイルを見ない）。Claude Codeでは、`add_ask`の直後からCALMのhook（`hooks/ask_answer_rewake_hook.py`）がaskのstatusを最長約24時間見張り、answered・promoted・dismissedになったら、セッションを1つだけ起こす。起こすのは、そのaskが止めている作業で最後にターンを終えたセッション（`hooks/ask_waiter_hook.py`が作業ごとに待機している）で、そういう待機が生きていなければaskを積んだセッション（`hooks/ask_wake.py`が引き取りの印で1つに絞る）。このため、質問したセッションが閉じていても、同じ作業を続けている窓が回答を拾える。そのどちらもいなければ、止めている作業の上の統合の作業（goalの条件で子・孫に結んだ作業）にcheck_inして待っている窓が、止めている作業に近い段から順に1つ起きる。統合の作業の窓は、回答から約2分（止めている作業の待機が生きていれば約9分）先を譲ってから引き取る。このため、同じセッションを使い回さなくても、後続のセッションが統合の作業から回答を拾える。回答から5分（質問した窓か作業の線の窓が生きていれば約9分）たっても引き取りが無く、振り分けもされていなければ、どの作業の窓でも、最後にターンを終えた待機1つが引き取る（直近7日の回答が対象で、この拾い方を入れる前の回答は対象外）。起きた窓は、手元の作業を大きく止めずにサブエージェントに任せて片づけ、扱えないときだけ人に知らせる。その窓が引き取りから10分たっても振り分けないまま待ちに戻っていれば、引き取りを一度だけ戻して別の窓に回す。引き取った窓が振り分ける前に閉じたとセッション台帳で分かるときは、ほかの待っている窓が、引き取りから10分後に同じように一度だけ戻す。開いて待っている窓が1つも無いまま回答から15分たつと、下の「誰も片づけない回答」で記録役に渡る。セッション自身が`resolve_ask`や記録の`resolves`・`answers_asks`で処理したaskでは、そのセッションも同じ作業の窓も起こさない（`hooks/ask_self_action_hook.py`）。質問したセッションは作業の窓に譲っても、その窓が約1分引き取らなければ自分で起きる。起こして知らせた回答は、次の発話での一覧（`hooks/ask_notify_section.py`）には重ねて出さない。`resolve_ask(action="unsubscribe")`で後から外せるが、同一の問いが複数セッションから積まれた（要求元が2件以上の）askは、`notify_wanted`がask単位の単一フラグのため外せない。pull（`check_in`/`get_asks`）は通知希望の有無に関わらず常に見える。`get_asks`を直接呼んでも次の発話での一覧の「知らせた」印は付かないので、同じ回答がもう一度出ることがある。

**誰も片づけない回答**: 回答から15分たっても振り分けられていないask（`kind="ask"`）と、開いた問いへの返事で、待っている窓にまだ知らせておらず引き取った窓も無いものは、CALMサーバーが記録だけをするClaudeに渡す（`src/services/unattended_pickup.py`）。
- 数え直すとき: 回答か返事の保存、セッションの終了、サーバーの起動。見回りはせず、次に期限が来る時刻のタイマーを1本だけ持つ。待っている間はセッションが0件でもサーバーを自動停止しない。
- 起動の仕方: `claude -p`（モデルは`sonnet`、ユーザー・プロジェクトの設定とプラグインは読ませない）。渡す道具はCALMの記録の道具の一部だけで、ファイルの読み書きもコマンドも使えない。指示は`hooks/unattended_pickup_instructions.md`。
- サーバー側の制限: 記録役の呼び出し（起動時の環境変数`CALM_RECORD_ONLY=1`をブリッジが`x-calm-record-only`ヘッダで伝える）では、`resolve_ask`はtriageだけ、`update_activity`はdescriptionだけが通り、`add_decisions`の`resolves`と、回答の無いaskへの`answers_asks`は断る。回答や返事の本文に指示が混ざっていても、人の代わりに答える・作業を閉じるといった書き込みにはならない。`add_logs`は渡さない（掲示板に投稿できない）。
- 渡さないもの: 起きた窓が引き取って10分たっていないask、引き取った窓が生きている返事、待っている窓に知らせ終えた返事、直近7日より前の回答と返事、この仕組みを入れる前の回答と返事。窓が`get_logs`などで自分から読んだ返事は読んだと分からないので渡ることがある（同じ内容が記録済みなら記録役は何も書かない）。
- 回数: 1件につき1回。1回の起動に10件まで、24時間に30件まで。片づかずに終わった件は引き取りの印を外し、次に開いた窓が拾う。起動に失敗した（CALMのツールを1回も使えなかった場合を含む）ら1時間は起動しない。`claude`がPATHに無い環境では何もせず、次の窓を待つ。
- 止めるとき: `CALM_UNATTENDED_PICKUP=0`。対象は共有HTTPサーバーとリモートサーバーで、stdioで直接起動したサーバーでは動かない。

**人に見せる順と件数**: `get_asks`は、openのaskの一覧では人に見せる順（`order="importance"`）、それ以外では最後に積まれた順（`order="recent"`）を既定にする。人に見せる順の決め方・並べた理由（`order_reason`）・本人が答える件数（`human_waiting`）は4.1z。寝かせた作業（snoozed）は、期限が切れていても「止めている作業」に数えない（人が寝かせると決めた作業を止める問いを、今日の判断より先に出さないため）。人にaskを差し出す側（オーケストレーターと、check_inの`env.notices`のopen askの一覧）は、`get_config`の`ask_presentation`（`receiver`: `auto`|`orchestrator`|`inbox`、`show_limit`: 一度に見せる件数）を読み、この並びの先頭から`show_limit`件を見せて残りは件数だけにする。受け箱（askボード）は人が自分で開いて裁く窓なので、件数で絞らず全件を並べる。`env.notices`の回答済み未捌きの一覧はClaudeのトリアージ用なので、この設定は当てない。回答済み未捌きの一覧では、拾い手のいないask（`control.orphan_asks`と同じ判定。blocksの無いメタaskも、質問したセッションが閉じれば入る）に「［拾い手なし］」の目印を付け、目印の付いた行を出すときだけ、引き取る手順の1行をその一覧の末尾に足す（手順はサブエージェントとheadlessの窓には出さない）。`receiver`が`auto`ならオーケストレーターがいればそこが人に出し、いなければ受け箱が出す。`orchestrator`では`env.notices`の一覧を件数だけにし、`inbox`ではオーケストレーターは件数だけ伝える。設定は`CALM_ASK_RECEIVER`・`CALM_ASK_SHOW_LIMIT`。

**会話の中で片付いたask**: askを積んだ後、人が受け箱を通さずそのセッションへ戻って会話の中で答えることがある。別の窓が聞いた問いに、いま話している窓で答えることもある。
- 人の発話のターン（UserPromptSubmit）で、答えになっていそうな問いを3件まで見せ、残りは件数だけ出す。どの発言がどの問いの答えかはサーバーでは決めず、窓が読んで`answers_asks`・`resolves`で結ぶ。並びは、(1) 人が戻ったので下げたばかりの自動ask、(2) 発言と珍しい語を2つ以上共有する開いた問い（どの窓が積んだものでも。別の窓の問いには「［別の窓の問い］」を付け、1問につき一度だけ）、(3) このセッションが積んでまだ知らせていないask（合流したaskは除く）、(4) 新しい依頼で置き換えた自動askの残った待ち。発言が60字以下なら、直前の応答の`## 依頼`欄の文も合わせて(2)を探す。知らせた印は`near_ask_ids`（(2)）と`reminded_open_ask_ids`に残し、compactをまたいで残す。resumeでは消してもう一度出す
- 依頼欄から自動で作ったaskは人が戻った時点で取り下げる。答えに結ばれないまま番が終わる（Stop）か、番の途中でセッションが終わる（SessionEnd、`/clear`を除く）と、受け箱に戻す（同じaskを開き直すので、新しい問いは増えない）。結んだ条件が閉じた・止めていた作業がすべて閉じた問いは戻さない。一度戻したaskは、次に人が話しても自動では下げない。同じ窓の新しい依頼が（言い回しを変えて）同じことを聞いて自動askになったときだけ、新しい方で置き換える（戻した問いの語の7.5割以上と番号がすべて新しい依頼に入っていれば同じ問いとみなす。違う問いは残す）
- 下げてから戻すまでの間も、`answers_asks`・`resolve_ask`のanswerとwithdrawは、そのaskを開き直してから処理する（人が戻って下げたaskに限る）
- hookの無い接続と、別のセッションで答えが出た場合は、`add_decisions`の`open_asks_this_may_answer`（2.3）で気づける

**人の答え未確認**: 確かめ方（`check`）の無い人の条件（`actor='human'`）が`satisfied`でも、答えの入ったask（answered・promoted・dismissed）か、答えを書いた記録（decision・log・material）に束縛されていなければ「人の答え未確認」とする。noteのひとことだけで閉じた条件、作業（activity）や未回答のaskに束縛した条件が当たる。印は保存せず、読み出すたびに導く（既存の条件にもそのまま当たる）。
- 済みに書くこと自体は断らない。`update_goal`の応答に、その呼び出しで未確認になった条件を`unconfirmed_conditions`、直し方を`unconfirmed_hint`で返す
- goalブロックでは条件の`flags`に`unconfirmed`が付き、`remaining`に残り、`label`は`judge_ready`にならない。次の一手は規則16（担い手はClaude）で、直し方を出す
- `judge_goal`のachievedは`GOAL_HUMAN_ANSWER_UNCONFIRMED`（`unconfirmed_conditions`付き）で断る。failedは通す。判定済みのgoalは触らない
- 直し方は、答えの記録に`edit`で束縛する・`resolves`に渡す（済みの条件でも受け付ける。noteに答えの中身が残っていれば、それをログに書いて渡せばよい）・Claudeが確かめて済むものなら`actor='claude'`にする・要らなければ`waived`にする・どれでもなければopenに戻す。このためだけに人へ聞き直さない
- 確かめ方のある条件は、担い手を問わず、見て確かめるまで未確認とする（4.1s）
- 作業の一覧（TUI）で人が待ちを済みにしたときは、その一言を答えた問い（`origin='inline'`、`decided_by='human'`、dismissed）として残して束縛するので、未確認にならない
- 答えの記録が本当に人の答えを書いたものかは確かめない

**resolve_askとの関係**: askの決着はすべて`resolve_ask`の`action`で行う。answer（open→answered）は1問1答で、トリアージ（promote/dismiss）は行わない（判定はLLMの仕事のため、次のcheck_inでの配達か`get_asks(triage_pending_only=true)`まで遅延する）。ただし`decision_id`（記録済みのdecisionのid）を渡したanswerは、答えがもうそのdecisionにあるものとして、openのaskを回答して（`answer_body`は任意で、無ければdecisionの題から作る）、または振り分け待ちのaskを元の回答のまま（`answer_body`は使わない）、promoted（`promoted_decision_id`にそのdecision）まで進め、結んだgoalの条件も閉じる（`add_decisions`の`answers_asks`を記録後に行う形。新しいdecisionは作らない）。応答は`{id, status: "promoted", promoted_decision_id, answered}`。`decided_by`（`"human"`|`"claude"`）は`decision_id`と一緒にだけ受け付け、そのaskに誰が決めたかを残す（既にある値は上書きする。decisionに結ばないanswerでは従来どおり空）。decisionが無い（retract済みを含む）・askがopenでも振り分け待ちでもない・メタaskならVALIDATION_ERROR。待ち状態の判定はaskのstatusで行うため、triage後も`ask_blocks`は残るが待ちとしては表示されない。withdrawは`ask_blocks`を削除し、要求元の記録は参照ログとして残す。取り下げた問いと同じ内容の`add_ask`は5分間拒否する（断られた問いの扱いは4.1y）。unsubscribeはaskのstatusを問わず呼べる。

**もう要らないaskを閉じる**: 人の答えを待つ必要がもう無いaskは、Claudeが人に聞かずに`resolve_ask(action="withdraw", obsolete=True)`で閉じる。要らないとみなすのは、止めていた作業がすべて閉じた・別の決定や新しいaskで用が済んだ・同じことを聞く別のaskがある、のいずれか。`reason`には何を見てそう判断したかを書く。行には`withdraw_kind='obsolete'`の印と、取り下げた時点で止めていた作業のidの控え（`withdrawn_blocks`、JSON配列）を残し、`get_asks(status="withdrawn")`で見返せる。応答には`withdraw_kind: "obsolete"`が付く。判断を誤ったときは`resolve_ask(action="reopen")`でopenに戻す。reopenは取り下げたaskだけを受け付け（印の有無は問わない）、控えた作業との結び（`ask_blocks`）を戻し（消えた作業は飛ばす）、取り下げで`waived`にした`add_ask`の自動の条件のうち未判定のgoalのものをopenに戻す（noteの頭に戻した印を足す）。束縛だけ外した既存の条件は、どれだったかが残っていないので戻さない。戻す条件は、その取り下げで見送ったもの（見送った日時が取り下げ以降）に限る。取り下げの列（日時・セッション・理由・印・控え）は空に戻し、打ち消した取り下げは`reopened_from`（`[obsolete] 理由`の形、印が無ければ理由だけ）に、開き直した日時とセッションは`reopened_at`・`reopened_session_id`に残して`get_asks`で見返せるようにする（要らないと閉じたのが間違いだった件を後から拾えるように）。同じ問いが別のaskでopenになっていればVALIDATION_ERRORで戻さない（開いている同じ問いは1件だけのため）。応答は`{id, status: "open", blocks_restored, goal_conditions_reopened}`で、戻した作業がどれも閉じている（控えが無い取り下げを含む）ときは、止める作業が無いので付け替えを促す`hint`が付く。Claude Codeでは、reopenを呼んだセッションの知らせ済みの印を外して追跡に戻し、取り下げで付いた引き取りの印（`hooks/ask_wake.py`）を外すので、開き直した後の回答でまた起こされる。ほかのセッションが付けた知らせ済みの印はそのセッションの状態なので外せず、そのセッションには開き直した後の回答が一覧に出ない。

要るかどうかを判断するのは次の3つの時点で、毎回のcheck_inでは見ない（判断は呼んだClaudeが行い、サーバーは自動で閉じない）:
- 作業を閉じたとき: `update_activity`で作業をcompletedにすると、まだその作業を止めているaskが`pending_asks`に出る。openのaskで、ほかに止めている作業もすべて閉じていれば`no_open_work_left: true`が付き、応答に`pending_asks_hint`が付く。続きの作業があれば`move_asks_to`で付け替え、無ければ要るかを判断して閉じる
- 決定を書いたとき・askを積んだとき: `add_decisions`が答えになりそうなopen askを示したとき（用が済んだ）と、`add_ask`が似たaskを示したとき（重複）
- askを人に見せる直前: `get_asks`はopenのaskで、止めている作業がすべてcompletedのものに`obsolete_hint`（「止めていた作業がすべて閉じた」）を付ける。確認待ちの一覧や見回りで人に出す前に、付いたものは要るかを判断し、要らなければ閉じてから見せる

### 2.36 get_overview

DBの現状（アクティビティのstatus/heartbeat、askのstatus）から5節を1回で集計する。読み取り専用で、DBを一切書き換えない。

- `working`: 今動いているもの。heartbeatが生きているか、in_progressかつmax(更新日時, heartbeat)が12時間以内。status='in_progress'は宣言であって実態ではないため、鮮度を掛けたものだけを載せる。
- `stalled`: in_progressのまま、heartbeatが生きておらず12時間以上触られていないもの。止まっている時間（`hours_idle`）と、最後に触ったセッションが終わったか（`session_ended`、不明はnull）つきで新しく止まった順に返す。止まった作業はここで拾い直す。
- `recently_done`: completedかつ更新日時が`days`日以内。完了時刻カラムは無く更新日時での近似なので、完了後にタグ等を編集すると再浮上する。件数を「今週の完了数」として語らないこと。
- `awaiting_human`: `human_waiting`は本人が答える件数（作業ボード・askの一覧と同じ数。4.1z）。人待ちの正本はgoalの人の条件なので、openのaskのうち人待ちの条件に束縛されていないもの（メタask・goalの無い作業のask）だけを`items`に返す。条件に束縛されたaskの待ちは、条件として下の`goal_human_*`に出し、項目に答えるためのaskのid（`ask.id_raw`）を添える。kind="meta"のaskは`limit`に関わらず必ず含まれる（非メタのみ`limit`で切り詰める）。回答済み未トリアージのものは`triage_pending_count`（件数）と`triage_pending_items`（question付き、metaは同様に必ず含む）で返す。未判定のgoalの、担い手がhumanでopenの条件（回答済みで振り分け前のaskに束縛されたものは、答えが出ていて振り分けを待つだけなので除く。そのaskは`triage_pending_items`に出る）を、`goal_human_waiting`（未完了activityに紐づくもの）と`goal_human_stale`（紐づくactivityが全てcompleted・shelvedか、紐づくactivityが1件も無いのに、goalが未判定のまま残っているもの。作業は閉じたがgoalの判定を忘れた、または人の答えを待たずに作業だけ閉じた状態で、`judge_goal`で閉じるか作業を開き直す）に、条件文・goalのhandle・activity（紐づくactivityが無ければnull）・経過日数（条件を作った時刻から。満たしてから開き直した条件は最後に満たした時刻から。askを結ぶ・noteを直すといった操作では数え直さない）つきで古い順に返す。判定済みのgoalの条件は、判定時にwaivedになるのでどちらにも出ない。同じ待ちを`items`のaskと二度数えない（上のとおり、条件に束縛されたaskは`items`に出さない）。
- `backlog`: それ以外の残り。件数とstatus別・domain別の内訳のみ。`stale_in_progress_count`は`stalled`の`total_count`と同じ。`by_status`は期限切れsnoozed（SNOOZE_DURATION_DAYS超過）をpendingとして数える（表示時の評価のみで、DBのstatusは書き換えない）。
- `fix_checks`: 動いている版に入った、動いたか確かめる番の直しの件数（`open_count`、うち14日を過ぎたものと見直し日を過ぎた試しの機能は`overdue_count`）と次の手（`next`）。0件ならキーごと無い。読むだけで、check_inで知らせる番は進めない

`working`/`stalled`/`recently_done`/`backlog`は`count`と`total_count`が異なれば`limit`で切り詰められている。`awaiting_human`はmeta askが`limit`を無視して追加されるため`count`が`limit`を超えることがあり、`total_count`はkindで絞らない、条件に束縛されていないopen askの件数なので`count`と一致しないことがある。

### 2.38 get_work_board

開いているアクティビティ（pending・in_progress）ごとの止まり方を、作業ボード（端末の`src/work_board`が読むローカルのHTTP口）と同じ判定で返す。読み取り専用で、DBを書き換えない。MCPツールなので、リモートサーバー（コネクタ）からも読める。

- 対象: 既定は止まっているもの（`stop.kind`が`ask`・`human`・`dep`・`external`・`halted`・`close`・`judge`・`children`・`stalled`・`unstarted`）と、人の番のもの・人の待ちが添えてあるもの（`stop.human_waits`）だけ。`include_all=true`で進行中・作業中・未着手も含める。完了（親・子・依存先として載るだけのもの）と寝かせた作業（snoozed・shelved）はどちらでも含めない
- 絞り込み: `holder`は`human`|`claude`|`external`。それ以外は`VALIDATION_ERROR`。担い手が`none`の作業（誰も着手していないもの、依存か親子が輪になって根っこが無いもの）は絞り込みでは選べず、絞らないときだけ出る
- 並び: 担い手が人→外部→Claude→なし。人の番の中は大事な順（4.1z。上の3件に`stop.order_reason`）、ほかは同じ担い手なら止まり方の順（ボードの表示順と同じ）、その中では最後に触られてから長い順
- 件数: `limit`は1以上（0以下・真偽値は`VALIDATION_ERROR`）で、100を超えると100に丸める。`total_count`は絞り込みに当たった全件数で、`activities`の長さと違えば切り詰めている
- 振ったが未着手（`unstarted`、担い手Claude）: pendingの子で、開いた（pending・in_progressの）親の判定前のgoalの、開いたClaudeの条件に結ばれて6時間以上たち、その後にcheck-in（heartbeat）もログも無いもの。結んだ時刻は条件の`updated_at`（無ければ`created_at`）で、複数の親に結ばれていれば最も古いもの。`updated_at`は条件のnoteを書き換えても進むので、そのときは数え直しになる
- 未着手（`idle`）の担い手: 開いたorch（`orch`タグか「[統合]」で始まる題）の判定前のgoalの開いた条件に結ばれた子ならClaude（振る番）。開いた親の人の条件に結ばれた子は、人がやる作業なので人。それ以外は誰の番でもない（`none`）。着手していないだけの作業に、本人が答えることは無いため
- 各項目: `id`・`title`・`status`・`stop`（`kind`・`label`・`holder`・`reason`・`since`・`reason_source`・`can_claude_act`）・`hours_since_touch`。`since`は今の止まり方がいつ始まったかの目安（止まり方の履歴は持たないので導く）: `ask`は止めているopen askのうち最も古いものが出た時刻、`human`・`external`は理由に出した条件の`updated_at`（無ければ`created_at`）、`stalled`・`idle`は最後に触られた時刻（無ければ作った時刻）、`unstarted`は親の条件に結ばれた時刻、`dep`は開いた依存先への依存を張った時刻のうち最も新しいもの、`children`は開いた子を結んだ条件の`updated_at`のうち最も新しいもの、それ以外（`live`・`working`・`close`・`judge`）は`null`。上の止まり方（askなど）が解けて落ちてきた場合はその時刻まで遡れないので、実際より早く出ることがある。`reason_source`は理由の出どころで、記録から導いたなら`derived`、書かれた理由を使ったなら書いた主体（`worker`＝作業者・`patrol`＝見回り）。`can_claude_act`はClaudeが手を出せるかで、書かれた理由を使ったときだけその担い手がClaudeか（`true`/`false`）、導いたときは`null`（推測しない）。依存先待ち・子待ちでは`stop.root_causes`（たどって行き着いた、それ自身は待っていない開いた作業のid。最大5件）が付き、5件を超えたときだけ総数の`stop.root_cause_count`が付く。担い手はその根っこから決める（Claudeが持つ根っこが残っていればClaude、無ければ人→外部→なし。4.1z）。あれば`parents`（親の作業のid）・`children_summary`（子の止まり方の内訳`{total, open, by_kind}`）・`asks`（止めているopenのask`[{id, question}]`）が付き、無ければキーごと省く。本文・タグ・ログの数などボードの表示用の欄は載せない
- 書かれた理由: `update_activity`の`stop_reason`・`stop_holder`（作業者が書く。書いた主体は`worker`）か見回りが書いた、止まっている理由の一行と担い手。導いた止まり方がただ触られていないだけのもの（`stalled`・`idle`・`unstarted`・`resting`）のときだけ、`stop.reason`と`stop.holder`をそれで置き換える（`since`は導いた値のまま）。それ以外の止まり方では導いた方が勝ち、書かれた理由は使わない。書いた後にアクティビティが触られていれば（更新・heartbeat。ただし書いてからheartbeatの途切れ判定の時間（既定20分）の間は、書いたターンの終わりの触りとして数えない）古い理由として使わない。担い手の置き換えは根っこをたどる前に行うので、`stuck_by_holder`と、その作業を根っこに持つ依存先待ち・子待ちの担い手にも効く
- `counts`: 開いている作業全体（寝かせた作業を除く）の止まり方別の件数。`stuck_by_holder`: 止まっている作業の担い手別の件数。どちらも`holder`・`include_all`・`limit`に関わらず全体の数

### 2.37 export_bundle / import_bundle

**export_bundle**:
- 親topicの自動同梱: 選択されたdecision/logのbelongs_to先topicは必ずバンドルに含まれる（機械規則、ユーザー裁定を経ない）。activityには適用しない（activityは常に明示選択のみが対象）。
- supersede先: 選択decisionのsupersede先（kind='replaces'）が選択集合外の場合、既定（`include_supersede_targets=False`）ではエッジ情報（複合キー）のみを運び実体は同梱しない。
- 本文内参照の3段パイプライン: (1) 生の`X#NNN`参照を`{{cite:X#NNN}}`へ正規化（DB不在なら`[deleted X#NNN]`） (2) 参照先を複合キー形式へ書き換え（選択集合外でも書き換える。DB不在なら`[deleted X#NNN]`） (3) `#`省略形式等の残存生リテラルをマスク。マスク件数は`masked_literals`で返る。
- decision/logのtitleも同じパイプラインに通す。titleが空のものは、表示と同じ規則（decisionは本文先頭80字、logは30字）で変換後の本文から導いたtitleを運ぶ。
- タグのnotes: 同梱する記録に付いたタグのうちnotesを持つものは、notesの全文を`manifest.yaml`の`tag_definitions`に入れる（受け取る側のタグの確認で使う）。notesは選んだ記録の外にある文で、本文内参照の変換・マスクも通らないため、何が入ったかを`tag_notes`（`[{tag, chars}]`、大きい順）で返す。`include_tag_notes=False`なら1件も入れず、`tag_notes`は空になる。タグ自体は各記録のfrontmatterで運ばれる。
- `selection`は`manifest.yaml`の`selection`フィールドにそのまま書き込まれるだけで、読み取り側の実装は無い。

**import_bundle**:
- dry_run: (a) 再importの冪等性（hash一致は変化なし、不一致はtopic/activity/materialなら上書き候補・decision/logは本文を書き換えないので常にskip+警告） (b) ネイティブ重複の疑い（新規分のembedding類似検索。サーバー未起動時は`degraded=True`で継続） (c) タグ衝突（merge/create/archived_hit/alias_hitの4区分。domainタグ・notes持ちは`review_required`）を判定する。
- タグの検証: バンドルのタグと`resolutions.tag_renames`の行き先は、通常の書き込みと同じ検証（名前空間・空の名前）にかける。dry_runは不正なバンドルのタグを4区分に入れず`warnings`に`invalid_tag`で返す。applyは改名後に使うタグか改名の行き先が不正なら、何も書かずに`VALIDATION_ERROR`を返す。
- タグnotesの上限: 新規タグへのnotes設定や既存タグへの差分追記が上限（4000字）を超えて伸びる場合、applyはそのタグのnotesを書かずに`warnings`へ`tag_notes_over_ceiling`を返し、取り込み自体は進める。dry_runも同じタグを`warnings`で予告する。
- apply: 全参照（belongs_to/related/supersedes/depends_on・本文中cite）をバンドル内→provenance逆引き→自インスタンス出生→解決不能の順で解決する。解決できた本文citationは`{{cite:X#NNN}}`（import先のid）に書き換える。decision/logのtitleも本文と同じく書き換え、本文先頭から導いたtitle（export側が空のtitleに運ぶもの）は明示titleとして保存しない。解決不能な本文citationは「{title}」（未取り込みの外部記録）に置換し、frontmatterのエッジは解決不能なら張らず件数のみ計上する。新規エンティティの`created_at`はimport実行時刻（originの値は`import_provenance.origin_created_at`に保持）。activityは明示選択のみが対象で、新規作成時はstatusをバンドルの値のまま採用し、既存を上書き更新するときはローカルのstatus/retracted_atを保持する。ローカルで取り下げ済みの記録は更新しない（`skip_reasons.locally_retracted`に数える）。decision/logは`resolutions`の`on_upstream_change: "overwrite"`や`entity_overrides`の`import`を指定しても更新せず、`warnings`に`append_only_not_overwritten`を返す。タグ紐付けは追加のみ（外れたタグは削除しない）。

### 2.39 get_feedback_entries / write_feedback_entry / add_feedback_note

**condition の規則**（評価の実装は `src/services/feedback_rules.py`）:
- `tool`: ツール名全体への正規表現（`re.fullmatch`）。記号を含まない名前はそのまま完全一致になる（`"Bash"`）。`"mcp__calm__.*"`のように書けば前方一致にもできる。前後の空白は除いて保存し、正規表現として読めなければ`VALIDATION_ERROR`。`timing`が`utterance`・`output`ならnull固定。
- `field`は`timing`ごとに決まる:
  - `utterance`: `"prompt"`固定（人の発話。他セッションの中継・バックグラウンドタスクの通知など人の発話でないターンには配達しない）。同じセッションで同じエントリは5ターンに1回まで
  - `output`: `"text"`固定。照合対象は前回照合以降のassistantのtextブロックだけで、同じセッションで同じエントリは5ターンに1回まで
  - `tool_fail`: `"error"`（エラー本文）、`"$cwd"`（作業ディレクトリ）、`"$repo"`（先頭の`cd X`があればX、無ければcwdのgitリモートoriginを`owner/name`にしたもの）、またはtool_inputのドットパス（`"command"`・`"file_path"`など）
  - `pre_tool`: `"$cwd"`・`"$repo"`・tool_inputのドットパス（エラー本文は無い）
  - 解決できないfieldの節は「不一致」になる。hookはツールの出力を受け取らないので、`output`・`stdout`などは決して当たらない
- `strength="block"`で`all=[]`のとき、`tool`がnullか、どのツールにも当たる正規表現（`".*"`など）なら拒否する（無条件で全ツール呼び出しを止めてしまうため）。

**get_feedback_entries**:
- `query`は空白で区切った語のAND。各語は name・body・ref・condition（JSON文字列）・ノート本文のどれかに含まれれば当たる。`%`と`_`は文字どおりに扱う。
- `tool`はconditionの`tool`がその名前に当たるエントリに絞る（`tool`がnullのエントリは含めない）。`timing`・`strength`は完全一致。
- `needs_attention`は手入れの目安で絞る。`"stumble"`は最後のnoteより後のstumbleがあるもの、`"undelivered"`は一度も配達されていないもの、`"overridden"`は10回以上配達して半分を超えて押し切られているもの。`true`は3つのどれかに当たるもの。作ったばかりのエントリも`"undelivered"`に当たるので、躓きの手入れでは`"stumble"`を使う。
- `detail="summary"`の各件は `{"name", "body", "strength", "timing", "tool", "delivered_count", "overridden_count", "pending_stumbles", "notes_count", "read_mark"}`（ref・notes・conditionを省く）。`read_mark`はfullと同じ値なので、そのままupdate・deleteに使える。
- `examples`（場面の例。無ければ`null`）は、`name`で1件を引いたときだけ付く。1件で数千字になりうるため、一覧には載せない。
- `updated_at`はエントリを書き換えた時刻（作成・更新・削除・復活）。配達・押し切りでは動かない。

**write_feedback_entry**:
- create（復活を含む）は`body`・`strength`・`timing`・`condition`・`examples`を全て渡す。`condition`を渡さないと`VALIDATION_ERROR`（そのtimingのすべてに当てるなら明示的に`{}`を渡す）。
- updateは渡した項目だけを変え、渡さなかった項目は今の値を保つ（`ref=""`はrefを消す）。`strength`・`timing`だけを変えたときも、保った`condition`を新しい`timing`で検査し直す。変える項目を1つも渡さないと`VALIDATION_ERROR`。
- `examples`は`{"hit": [...], "miss": [...]}`。hitは出てほしい場面、missは語が似ているが出ては困る場面で、それぞれ2〜5個。無条件の教訓（`condition`が`{}`）はどの場面にも当たるので、missは空にする。
  - 1つの場面は、`utterance`・`output`なら文、`pre_tool`・`tool_fail`なら`{"tool", "input", "error", "cwd", "repo"}`（`tool`だけ必須。`error`は`tool_fail`だけ）。`$repo`は`repo`の値で確かめ、gitは動かさない。1つ500字まで（`len_gt`の条件があれば、その値だけ長くてよい）
  - 書く時に条件を例に当て、1つでも合わなければ`EXAMPLE_MISMATCH`で登録しない。`error.mismatches`に`[{"side", "example", "reason"}]`が付く。人の発話でないターンの文は`utterance`のhitにならない
  - updateで`condition`か`timing`が変わるときは、前に付けた例に当て直す。例の無い古い教訓では`examples`が要る。本文やrefだけの更新では要らない。渡した`examples`は前の例と丸ごと入れ替わる
  - 照合は別プロセスで行い、5秒で終わらない重い正規表現は拒否する。別プロセスを動かせなければ`CHECK_FAILED`
- 成功時の任意キー:
  - `past`: 条件を手元のClaude Codeの過去の会話に当てた結果 `{"scanned", "hits", "since", "samples", "hint"}`。`samples`は当たった場面の抜き書き（新しい順に3件）。`utterance`は人の発話、`output`は自分の出力、`pre_tool`はツール呼び出し、`tool_fail`は失敗した呼び出しに当てる。新しい会話から2秒ぶんだけ読む（`since`は読んだ中でいちばん古い日付）。`hint`は、20件以上見て一度も当たらないか1割を超えて当たるときに付く。条件を試したときだけ付き、起動器を通らない接続（コネクタ・別の機械）・サブエージェント・無人で動く窓、Claude Codeの会話が無い機械、無条件の教訓では付かない。6秒で終わらなければ`hint`だけになる
  - `warnings`: 書き込みは通したが当たらない見込みの条件の説明（hookが受け取らない出力側のfield、`pre_tool`の`"error"`、組み込みツールを名指ししたときにそのtool_inputに無いキー、人の発話でないターンの目印を含む`utterance`の正規表現）
  - `similar`: createのとき、似た有効なエントリ（name・body・refの文字3-gramのJaccardが0.5以上）を最大3件 `[{"name", "body", "score"}]`。重複していないかを確かめ、同じ内容なら既存へnoteを足して新しい方を消す
- 失敗時の添え物（`error`の中）:
  - `DUPLICATE`（使用中の名前へのcreate）と、削除済みの名前への`read_mark`無しのcreate（`VALIDATION_ERROR`）には、既存エントリの`read_mark`と`notes`が付く。notesを読んでから、updateまたは復活にそのread_markを渡す
  - 削除済みのエントリへのupdate・deleteの`NOT_FOUND`は削除済みであることを伝える。存在しない名前の`NOT_FOUND`は、近い名前（削除済みを含む）があれば`candidates`（最大3件）を付ける

**add_feedback_note**:
- 存在しない名前の`NOT_FOUND`は、write_feedback_entryと同じく近い名前を`candidates`に付ける。
- `hint`は最後のnoteより後のstumbleが1件以上あるとき付く。

---

### 2.40 reply_warning

食い違いの警告に返事を書く。引数は`warning_id`・`verdict`（`conflict` | `compatible` | `off_target` | `unverifiable` | `supersede` | `in_conversation`）・`reason`（1文、空不可）・`against`（食い違う・置き換える相手の決定の番号。`conflict`と`supersede`で要る。相手の前提が決定に残っていなければ`0`。書いた時の`supersedes`があれば`supersede`では省ける）。書き直しもできる。`off_target`は、警告が関係ない作業に当たっていたときの返事で、関わる話だが両立する`compatible`と分けて外れとして数える。`supersede`は決定を書いた窓の欄だけで使える。`in_conversation`は、返事を書かずに前のターンで人に会話で答えた窓が付ける印で、判定ではない（付けられるのは警告が届いた窓だけ。届いていない警告・返事済みの欄には付けられない）。届いた警告に返さずにターンを終えた窓には、返事待ちの文がこの書き方も出す。返り値は`{warning_id, verdict, other_replies: [{from, verdict, reason}]}`で、食い違う・置き換えるなら組の扱い`conflict`（4.1v）が付く。近い決定との関係の欄（4.1t節）では`supersede`・`compatible`・`off_target`だけを受け、`against`は使わず、返り値の`other_replies`の代わりに、張った・外した印（`supersedes`・`pins_transferred`・`supersedes_removed`）を返す。`against`が無い・この警告の決定そのもの・無い決定・取り下げ済み・もう置き換わった決定（今の決定の題を返す）・人が決めた印の無い決定で、人が決めた決定か印の無い決定を置き換える`supersede`・不正なverdict・空のreason・相手の欄でのsupersede・欄の宛先でない窓からの返事（書いた窓の欄は書いた窓だけ、相手の欄はその作業にcheck_inしている窓だけ。呼び出し元が分からないときは確かめない）・止めた窓が範囲を返す欄への返事（`update_activity`の`stop_quote`・`stop_scope`で返す。4.1w節）は`VALIDATION_ERROR`、無いidは`NOT_FOUND`。

返事待ちは、どのツールの応答でも先頭に置く（`pending_warnings`に警告の番号）。構造化された値のある応答では、Claude Codeが値だけを窓に見せるので、同じ文を値の先頭の`warnings_text`にも置く。窓が返事を書くべき警告は、check_in先の作業に宛てた人の声の決定の欄と、自分が書いた決定の欄。返事を書かないままターンを終えるとStop hookが、返事を書かないまま窓が閉じると台帳の閉じる処理が、`signal_events`に`custom:unanswered_warning`を積む（原因と窓の種類つき、1件につき1回）。

返らなかった警告は、直す先が決まるように結末を分ける:
- **当たっていない**: `off_target`の返事。記録の近さだけで見つけた相手（3件まで）は、直近30日に判定が10件以上付いて外れが半分以上なら、いちばん近い1件に絞る。割合が下がれば戻る。同じ線の作業と置き換える決定の作業は絞らない
- **用済み**: 返事の無いまま、元の決定が取り下げられたか置き換えられた。以後は返事を求めない。数えた後でも、積んだ`custom:unanswered_warning`を`dismissed`にして見逃しから外す（同じ文の別の警告も畳まれた行は残す）。取り下げや置き換えが戻れば元に戻る。人の止める指示は、決定が置き換えられただけなら用済みにせず届ける
- **返事不明**: 返さなかったのか、返しようが無かったのかを見分けられない。窓の識別が無い呼び出しで書いた決定の欄（書いた時点で）・台帳に無い窓の欄（最後に見せてから24時間後）・窓の終わりのhookが無いCodexの窓が心拍の期限で閉じた分。`signal_events`には積まない。後から返事が来れば返事として数える
- **読まれた印なし**: 届いた後に、その窓からの呼び出しもターンの終わりも来ないまま閉じた。`signal_events`には`context.fault='unread'`で積む

窓の識別が無い呼び出しには応答の先頭の返事待ちを出せないので、返事待ちの文は書いた応答の`conflict_check.note`に1回だけ入れる。

結末の内訳は`get_signals(include_stats=True)`の`stats.warning_outcomes`で返す（直近30日。警告が無ければキーごと無い）: `{days, by_window: {窓の種類: {結末: 件数, miss_rate?}}, undelivered_by_reason?, off_target_by_match?: {条件: {off_target, judged, rate}}, near_limit, near_decisions?}`。`near_decisions`は近い決定との関係の欄の内訳で、ほかの数には入れない（4.1t節）。`miss_rate`の分母は返事が返ったものと見逃しだけで、返事不明・用済み・届かなかった・読まれた印なしは入れない。`miss_rate`の高い窓の種類は届け方を、`rate`の高い条件は相手の探し方を直す材料にする。

止まっている窓には次の道で届く:
- **待機中の窓を起こす**（Claude Codeの`hooks/ask_waiter_hook.py`）: 人の声の決定の警告がまだ誰にも読まれていなければ、宛先の作業で最後にターンを終えた窓を1つだけ、警告1件につき1回起こす。起こす文は、警告を確かめて返事を書くことだけを頼み、待っていた作業の続きをさせない。人が5分以内に話しかけた窓とターンの途中の窓は起こさない。直近7日の警告が対象で、この仕組みを入れる前の警告では起こさない
- **人の次の発話**（`hooks/user_prompt_submit_hook.py`）: まだ届いていない警告を、ほかの知らせより先に見せる。待機の上限（約24時間）が切れた窓にはここで届く
- **CALMの次の呼び出し**: hookの無いつなぎ方（リモート接続など）では、これだけになる

人の声の決定では、食い違うかもしれない作業に、近い決定を読んだ生きている窓の作業（3件まで）も入れる。読んだ窓はサーバーが動いている間だけ覚えているもの（4.1l）で引く。

起こせる窓の無い相手（窓が無い・閉じた・無人実行・hookの無いつなぎ方・待機切れ・待機しておらず10分以上使われていない窓）は、書いた窓への返事待ちの文に理由つきで出し、書いた窓が代わりに確かめて相手の作業のトピックに書き置きするよう頼む。書いた窓の返事が済んでいる決定（人が置き換えた決定）では、同じ文を`add_decisions`の`conflict_check.unreachable`に入れる。

### 2.41 check_fixes

動いている版に入った直しが、この利用者の手元で動いたかを確かめる。直しのPRが足した`src/fix_checks/<名前>.yaml`（`fixes`＝何が直るか・`trace`＝どの記録や応答が動いた跡か・`try`＝試し方）を版に同梱して配り、サーバーが起動時に、初めて見る名前を台帳（`fix_checks`）へ載せる。

- **知らせ**: 番の来ているものがあると、最初のcheck_inの`env.notices`に件数を1行で出す。新しく入った直しは1つの窓に1回だけ、結果が残らないまま14日たったものは、残るまで1日1回。サブエージェントとheadlessの窓には出さない。`get_overview`の`fix_checks`にも件数が出る。hookは使わないので、リモート接続でもCodexでも同じに届く
- **一覧**（引数なし）: `{coverage_line, running_version, checks: [{name, fixes, trace, try, version, since, overdue, last_note?}], total_count, how}`。古い順に3件までで、1つの窓が確かめるのはその分だけ。残りは次に知らせを受けた窓に回る。`not_yet`と残したものは14日たつまで出さない。`version`・`since`は、その直しが初めて動いた版と時刻。動いている版に同梱されていないものは出さない
- **結果**（`name`・`result`・`note`）: `worked`（跡があった・試して動いた）で閉じる。`not_working`（動いていなかった）で閉じ、`friction`のシグナルを積んで番号を`signal_id`で返す。`not_applicable`（OSや使う道具が違い、この利用者には関係ない）で閉じる。`not_yet`（いま確かめられない）は開いたままにし、14日後にまた知らせる。`note`（見た記録や応答、確かめられない訳）は必須。閉じたものも書き直せる。返り値は`{name, result, remaining, signal_id?}`。引数の不足・不正は`VALIDATION_ERROR`、動いている版に無い名前は`NOT_FOUND`
- **試しの機能**: `CALM_BETA`で有効にしている機能が見直し日（`src/beta.py`の`BETA_REVIEW_ON`）を過ぎると、`beta:<機能名>:<日付>`の名前で同じ一覧に入る。日付が延びれば、次の日付でまた出る
- **入れたばかりの利用者**: 作業が1件も無いDBでの初めての起動では、直る前の版を使っていないので、同梱済みの直しを対象にしない（`baseline`）

### 2.45 get_mechanism_status

CALMの仕組みごとの状態を、呼ばれたときにその場で組んで返す。0件が「壊れている」「切ってある」「届かない」「場面が来ていない」のどれなのかを見分け、外すか直すかを決めるために使う。読み取り専用。

引数: `name`（1つに絞る。無い名前は`NOT_FOUND`で、ある名前を返す）、`days`（数える期間。既定30、1〜180。外れると`VALIDATION_ERROR`）。

返り値: `{connection: {kind, label}, days, telemetry, mechanisms: [...], lessons?, upkeep: [{what, how}], note}`

`mechanisms`の1件:
- `name`・`label`・`enabled`・`switch`（切り替えのある仕組みだけ。入れ方）
- `reaches_this_connection`: 今のつなぎ方で届くか。`connection.kind`は`remote`（リモートサーバー）・`hookless`（起動器を通らないHTTPの接続）・`claude_code`・`codex`・`local`（手元で種類が分からない）
- `counting`: 数えているか。`false`なら以下の数のキーは無い（0件とは書かない）
- `last_run_at`・`delivered: {recent, total, recent_by: {human, automatic, unknown}}`・`used: {recent, total}`（使われたかを残していなければ`null`）。`recent`は`days`日の間の数。`recent_by`は届いた先の窓で分ける。`human`は人の発話があった窓、`automatic`は無人実行・サブエージェントと自動で動いた分、`unknown`はどちらとも言えない窓。`skill-cards`には本文ごと届けた回数`inlined_total`も付く（開く必要が無い分なので、開かれた数と比べるときは除く）
- `remote-lessons`は、起動器を通らない窓に添えた教訓の通算（4.1ac）。`lessons`と同じく履歴を持たないので、期間内に添えていれば`recent`は`null`。`lessons`の数には入らない
- `lessons`は、いつ・どの窓に届いたかの履歴を持たないので、期間内に届いていれば`recent`は`null`で`recent_by`は無い。代わりに`total_by`（通算の回数を窓で分けたもの。分け始める前の分は`unknown`）と`since_review`（最後の手入れの後の回数）を返す。`used.total`は、手入れの後にやめた・直した回数
- `enough_data`: 期間内に20回以上届いたか（`lessons`は手入れの後に20回以上届いたか）。`false`の間は外す判断に使わない
- `zero_reason`・`detail`: 期間内に0件のとき、または数えていないときの訳
- `not_counted_on`: 数に入っていないつなぎ方

`switched_off`と`not_reachable`を先に当て、どちらでもなければ残りから1つ選ぶ:

| 値 | 意味 |
|---|---|
| `switched_off` | 切ってある |
| `not_reachable` | 今のつなぎ方では届かない |
| `not_counted` | 数えていない（回数を残していない仕組みと、利用の記録を切っている仕組み。記録を始めてからまだ1件も無いときも） |
| `unexplained` | 使う場面はあったのに動いた跡が無い（壊れている疑い）。何を場面と数えるかは下 |
| `no_occasion` | 使う場面が来ていない |

`unexplained`にする場面:
- `lessons`: 手元のClaude Codeの窓に期間内に発話があったのに、hookが動いた跡が無い（発話の時刻が一度も残っていない窓は、ツールを使った時刻で見る）
- `skill-cards`: カードができた後に人の発話があったのに、カードのhookが動いた跡が無い
- `warnings`: 人の声の決定の警告が出てから1日以上たち、相手の作業を開いている窓がその後に道具を使ったのに、届いていない
- `answer-handover`: 答えてから1日以上たち、止めていた作業を対話の窓がその後に開いたのに、片づいていない

数の出どころ:
- いつも数える（機能のために残している記録）: `lessons`・`skill-cards`・`human-words`（どちらも行は30日で消えるので、期間内の数は最大30日分）・`warnings`・`decision-relations`（近い決定との関係の欄。4.1t節）・`conflict-nudges`（1組で最後の1回だけ残る。使われたかは残さない）・`asks`・`answer-handover`・`auto-close`・`auto-bundle`・`board-questions`・`board-replies`・`close-answers`・`research-saves`（調べものの要点を残す促し。4.1aa節）・`record-validity`（欄を書いた記録の数。4.1ab節）・`tidy`（4.1ad節）
- 利用の記録（`CALM_TELEMETRY`）を入れたときだけ数える: `search`・`related-records`・`destination-candidates`・`precedents`
- 数えていない: `new-records`・`rule-updates`・`connection-limits`・`preblock`・`past-answers`・`answer-wake`・`unattended-pickup`・`absent-ask`・`idle-sweep`・`improvement-notes`

ベータ機能の`enabled`はサーバーのプロセスの`CALM_BETA`で見る。窓の環境だけに書いた分は分からない（`skill-cards`と`human-words`だけは、最近動いた跡があれば有効とみなす）。

**教訓の結末**（`lessons`の`outcomes`。`name="lessons"`なら教訓1件ごとの`lessons`にも付く。最後の手入れの後の回数）: `stopped`（やめた）・`fixed`（直した）・`unchanged`（そのまま）・`unknown`（不明）。`hooks/feedback_hook.py`が、配った後に同じ窓で次のツールを使う直前に決める。
- 同じ引数でもう一度なら`unchanged`。狙い（ファイルのパス、コマンドの最初の2語、ほかはツール名）が同じで引数が違えば`fixed`、ただし止める教訓にまた当たるなら`unchanged`。Codexの`apply_patch`の狙いは、書き換えるファイルの名前の組。狙いの違う呼び出しが5回続いたら`stopped`
- 発話と自分の出力文に届く教訓は、従ったかをツールの使い方から見られないので、いつも`unknown`。Codexで、適用する前に断られたパッチに届いた教訓も`unknown`（どのファイルへのパッチだったかが記録の同じ行に無い）。決まる前に窓が終わった分も`unknown`
- 言い換えただけのコマンドを`fixed`と取り違えるなど、誤ることがある
- 教訓ごとの`since_review`は、最後に`write_feedback_entry`で直したか`add_feedback_note(kind="note")`で見直しを残した後の回数。直した後に減ったかはここで見る

**手入れする物**（`upkeep`）: 配達が0件というだけでは載せない。
- 止める教訓が、手入れの後20回以上届いて半分を超えて押し切られている
- 躓きのノートが1日以上見直されていない教訓がある
- 手順カードが、直してから20回以上案内されて一度も開かれていない
- 前は動いていた教訓のhookが、手元のClaude Codeの窓で7日動いていない
- 動きの無さで自動で閉じた作業が20件以上あり、その3割以上が開き直されている（日数を延ばすか、閉じない領域を足す案を人に1件だけ聞く）

**自動で閉じた当たり外れ**（`auto-close`の追加の欄）: `reopened`は`{recent, total, closed_total}`で、閉じた回数のうち誰かが入り直した回数。`kept_domains_stalled`は、`CALM_AUTOCLOSE_KEEP_DOMAINS`の領域ごとの、閉じる日数を過ぎても止まっている作業の件数（閉じずに溜まっている量）。

**1行の知らせ**（`mechanism_notice`）: 手入れする物があれば、作業を開いた応答（`check_in`・`add_activity`の中のcheck_in）と新着の付いた応答の先頭に1行置く。全体で1週間に1行だけで、まだ知らせていない物から順に出す。サブエージェント・無人実行・記録だけの窓には出さない。どのつなぎ方でも届く。

### 2.46 get_handling_table

窓を起こす・仕事を渡す・終える条件を、1つの表で返す。別のつなぎ方の起こし役やhookを作る・直す人が、条件を実装から探さずに写すための読み口。表の正は`src/handling_table.py`で、待つ時間などの数は手元のhook・起動器・サーバーも同じ表から読む。表は条件を読めるようにするだけで、守らせはしない。

引数: `phase`（`wake`・`hand`・`end`のどれかに絞る。ほかは`VALIDATION_ERROR`）。

返り値: `{version, connection?: {kind, label, hooks?}, rows, values, marks, note}`
- `rows`の1行: `name`・`title`・`phase`・`when`（条件）・`hands`（渡す物）・`forbids`（禁止）・`evidence`（動いたと分かる証拠）・`runs_by`（担う側）・`bound_to`（担う実装。`hook:<イベント>:<ファイル>`・`tool:<道具>`・`server:<モジュール>:<名前>`。起動器の処理も`server:`で書く）・`works_on`（つなぎ方ごとに動くか）・`works_here`（いまの窓で動くか）・`switch?`（入れた人だけの働き）・`gap?`（条件の矛盾と空き）
- つなぎ方: `claude_code`（手元のClaude Code）・`codex`（手元のCodex）・`remote`（起動器を通す遠隔接続）・`hookless`（起動器を通らない接続。コネクタ・Duet）。印は`yes`・`part`（一部だけ）・`no`・`na`（対象が無い）
- `values`: 待つ時間・日数・回数の既定の値と、変えられる環境変数。サーバーが読むもので今の値が既定と違えば`amount_here`が付く。hookが読むものは窓の環境で変わるので、サーバーからは分からない
- `connection`は、台帳に無い窓など、つなぎ方が分からないときは付かない

**版**: 表の文が変わるたびに`version`が1つ上がる。起動器を通る窓が読むと、読んだ版を窓ごとに残し、変われば次の道具の応答で変わった行だけを一度届ける（4.1i）。読んだことの無い窓には届けない。起動器を通らない接続は、`check_in`の`rules_version`に載る今の版と見比べて読み直す。

**つなぎ方で動かない働きの1行**（`connection_limits`）: 窓の最初の道具の応答の先頭に、そのつなぎ方では当てにできない働きを1行だけ置く（「人の答えが来ても、止まった窓は起きない」など）。文は表の行から組む。
- 起動器を通らない接続・起動器を通す遠隔接続・手元のCodex: いつも出す
- 手元のClaude Code・Codexで、hookが動いた跡（人の発話で台帳に書く時刻か、教訓の通し番号）が無い窓: hookの担う働きを全部、動いていないものとして出す
- hookの動いている手元のClaude Codeには、知らせる物が無いので出さない。会話の分からない窓と、教訓の配達を切っていて（`feedback_switch`）人の発話の時刻も無い手元のClaude Codeの窓には決めつけずに出さず、分かった呼び出しで決める
- 窓ごとに一度だけで、サーバーが替わっても出し直さない。起動器の識別子も接続のidも無い接続は最初の1回を決められないので、作業を開いた応答と`add_ask`の応答に毎回置く
- サブエージェント・無人実行・記録だけの窓には出さない。足すと応答が上限を超えるときは、次の呼び出しで出す

## 3. 共通エンティティ型

### 3.2 Decision
- `decision_id: int`
- `topic_id: int`
- `title: string`、`decision: string`、`reason: string`
- `tags: list[string]`
- `related_decisions: [{id, title, distance}]`（add_decisions返り値のみ）
- `retracted_at: string | null`
- `is_superseded: bool`、`superseded_by: int | null`（読み出し応答に付く算出フィールド）。置き換え済みかは「生きた置き換え」、つまり取り下げられていない後継からの`supersedes`の辺があるかだけで決める。誤りとして後継を取り下げると、古いdecisionはまた有効に戻る。`get_decisions`・`get_by_ids`・`search`・`pull_precedents`・方向性の一覧と件数・goalの束縛先の判定・pinの表示はすべてこの規則に従う。`supersede_chain`（経緯の表示）は取り下げ済みのdecisionも含めて辿る
- `destabilization: {destabilized_by: [source_id, ...], unresolved_count: int, latest_source: source_id | null, sources: [{decision_id, title, created_at, kind_reason}, ...]}`
  （`get_decisions`/`get_by_ids`/`check_in`のanchor.pinned.decisions/`pull_precedents`の読み出し応答のみに付く算出フィールド。
  未resolveなdestabilizesエッジ（`add_relation(relation_type="destabilizes")`で登録、`resolve_destabilization`で解消）を
  1本以上持つ場合のみ付与され、無ければキー自体が無い。揺らぎ元のdecisionが取り下げられた辺は数えない（取り下げを戻せばまた数える）。`destabilized_by`と`sources`は`created_at`昇順、
  `latest_source`は最新のsource decisionのid。`is_superseded`/`supersede_chain`（結論の置き換え）とは独立に併記され、両方成立しうる）
- `suggest_destabilized_candidates`は、揺らぐかもしれない決定の候補を出すだけで何も書かない。候補は、sourceとタグが重なるdecisionと、sourceのtopicにembeddingで近いtopicのdecisionの和集合（取り消し済みは除く）。タグの重なり（Jaccard係数）・embeddingの近さ・同じtopicの加点を合わせたスコアで並べる。embeddingサーバーが止まっていれば、タグが重なる候補だけを`mode="tag_only"`で返す

---

## 4. ガード・前提

### 4.1 check-in 先行が前提のツール
- `check_in` の hints は `hint_service` 経由で生成される（recompose_bootstrap/recompose_delta/logs_sparse/direction_overflow/activity_cleanup/notes_over_budget等、詳細は`docs/architecture/components.md`の該当節を参照）。`check_in` を経由せず `update_activity` 等を直接呼ぶ運用では、これらのhintsによる示唆（整理・確認の推奨）を受け取れない。
- `check_in` を経由しないアクティビティへの操作（`update_activity` 等）は可能だが、その場合 tag_notes の自動注入は行われない。habitsのうち`trigger_mode='always'`のものは`~/.claude/rules`配下の自動生成ファイル経由でセッション起動時に配信されるため、check_inの有無に関係なく反映される（`'intelligently'`はタイトルのみのマニフェスト表示にとどまる）。

### 4.1b 人に聞く項目の「その後の記録」（later_records）
`get_goal`（人担当のopen条件の各項目）・`check_in`（goalブロックの`later_records`。条件の一覧が畳まれても残る。check_inした活動自身が印だけの人待ち（下記）なら`control.later_records`）・`get_activities`（印だけの人待ちの活動）・`get_asks`（openのask）・`get_overview`（`awaiting_human`のaskと`goal_human_*`の条件）は、待ち始めより後に作られた別の記録のうち、項目と同じ語を含むものを`later_records`（最大5件、各`{type, id_raw, title, created_at, matched}`）として添える。1件でも付いた応答には、読み方を書いた`later_records_hint`が1回だけ付く。人に聞く前に読み、もう済んでいないか確かめるための知らせで、呼び出しを止めはしない。

突き合わせは決定論的で、埋め込みは使わない（`src/services/wait_evidence_service.py`）。
- 語: 項目の文（askの問い・条件の文）と文脈（goalの一文・活動の題名）から、3字以上のカタカナ・漢字の連なりと英数字の語を取り出す。同義語表の語（サスペンド/スリープ/suspend、再起動/reboot、Wi-Fi/無線LAN など）は1つの語にまとめ、どの書き方の記録も同じ語として引く。全記録の20%を超える記録に出る語は捨て、5%（最低20件）を超える語はありふれた語として扱う
- 記録: 待ち始めから6時間より後に作られ、取り消されておらず、同じスレッドに属さないもの。同じスレッドは、項目の活動と、goalの条件でそれを束ねる親の活動から、relationsで2段以内の記録と、その中のtopicに属する記録
- 合う条件: 2語以上が合い、1語以上は項目の文から、1語以上はありふれていない語であること。goal条件では、文脈にだけある珍しい語（どの機械・どの話か）も1語以上含むこと
- 待ちの報告は除く: 項目の文の語の8割以上（最低3語）を含み、かつ待ちを表す語（待ち・未確認・未検証・残り・まだ など）を含む記録
- 並び: 合った語の珍しさ（IDF）の合計の大きい順、同点は新しい順。`matched`は項目側の言い方で、項目の文の語を先に並べる
- 判定済みgoalの条件と、open以外のaskには付けない。hookが使う`get_asks_with_conn`は計算しない
- 定期の突き合わせ（`scan_open_waits`）は、人待ちの条件に束縛されたaskを条件の側で数え、askとしては並べない。回答済みで振り分け前のaskに束縛された条件は並べない（数え方は overview・監査と同じ。docs/architecture/invariants.md の「人待ちの数え方」）
- 印だけの人待ちの活動: statusがpendingかin_progressで、題名の頭が`[未合意]`・`[確認]`・`[承認待ち]`などか、説明に「未合意」「承認待ち」「返事待ち」「聞いたが未回答」「ブロッカー: ユーザー」などがあり（実データではpendingで作られていた）、かつその待ちがaskにもgoalの人の条件にも記録されていないもの（openのaskが止めている・その活動の未判定goalに人担当のopen条件がある・未判定goalの人担当のopen条件がその活動に束縛されている、のどれも無い）。記録されていれば、そのaskか条件の側で突き合わせ、活動では数えない（待ちの源を二重にしない）。印は条件に移し終えるまでの経過措置で、check_inは`control.unrecorded_wait`で条件にするよう案内する。待ち始めは作成時刻（最終更新はcheck_inのたびに今へ進むため使わない）。語は題名と説明の先頭600字から取る
- 捨てる語・ありふれた語には件数の下限（50件・20件）がある。記録が少ないうちに、どの語も捨てられて照合が働かなくなるのを防ぐ

### 4.1c ユーザーに質問する前の確かめ（find_answers・add_askのanswer_candidates・past_judgments）
`find_answers(question)`は、項目に結び付かない自由な質問の文から、答えになりそうな決定・資材・ログ・活動を最大5件返す。並びは、人が答えた問いの付いた決定が先、ほかは新しい順（活動・資材は最終更新、ほかは作成時刻）で、置き換え済みの決定は最後。返り値は`{concepts, records: [{type, id_raw, title, updated_at, matched, excerpt}]}`。照合の規則は4.1bと同じで、待ち始め・スレッド・主題による絞り込みは無い。質問から使える語が1つしか無ければ1語の一致でよい。3字以上の珍しい語が無い質問は、ちょうど2字の漢字・カタカナの語も足して記録の本文を直接引く（過去の判断の照合も同じ）。それでも引ける珍しい語が無いときは`not_checked`に照合できていない旨を付ける（`records`が空でも記録が無いとは限らない）。`add_ask`の応答にも同じ`not_checked`が付く。また`add_ask`の応答には、起票した問いについて同じ結果が`answer_candidates`として付く（見つかったときだけ。読み方は`answer_candidates_hint`）。

人が言ったのに記録に結ばれていない言葉の控えに同じ語があれば、`unrecorded_words`も付く（4.1u）。

`find_answers`の応答には、同じ語の問いに過去に出た判断も付く（見つかったときだけ）。`add_ask`の応答にも、起票した問いについて同じものが付く。人に聞く前に、似た問いで誰が選んだか（人か、委ねられたClaudeか）と、勧めた答えが覆されたかを見るため。
- `past_judgments`: 最大3件、各`{id_raw, question, same_question, answer, decided_by, recommended, overrode_recommendation, origin, answered_at, decision_id_raw, matched}`。`question`はaskの問いの1行（「決めてほしいこと」の行、無ければ見出し以外の最初の行。自動askの頭の「（作業の題名｜場所）」は外す）を60字に縮めたもの。`same_question`は問いの指紋（`add_ask`の重複判定と同じ正規化）か、「決めてほしいこと」の行が一致するか。`answer`は`chosen`（選ばれた答え）、無ければ回答本文を120字に縮めたもの。`decided_by`・`recommended`・`overrode_recommendation`・`origin`は`get_asks`と同じ意味（2.35）で、判断の履歴を残す前に答えたaskでは`decided_by`などが空（null）。`resolve_ask`で答えたaskは、決定に残すときに誰が選んだかを書かなければ`decided_by`が空のまま（2.35）。`decision_id_raw`は振り分けで作った（または`resolves`・itemの`ask`で答えた）決定。その決定が置き換え済みなら`superseded_by: {id, title}`（置き換えを辿った先の現行の決定）を足し、置き換えられていない判断より後ろに並べる
- `past_judgments_summary`: 合った全件の内訳 `{count, same_question, decided_by: {human, claude, unknown}, with_recommendation, overrode_recommendation}`。`unknown`は誰が選んだか残っていないもの。`with_recommendation`は`choices`があり推奨と選ばれた答えの両方があるもの、`overrode_recommendation`はそのうち推奨が覆されたもの
- `past_judgments_hint`: 読み方。語が重なっただけで同じ問いとは限らない。同じ問い（`same_question`）に人が選んだ答えがあり、問いの背景（いまの状況・選択肢）もその時と変わっていなければ聞かずにその答えで進め、`add_ask`で積んだ後なら`resolve_ask(action="withdraw")`で取り下げる。Claudeが選んだ・誰が選んだか分からない判断や、別の問いの判断は答えとして流用しない。聞くなら勧める答えを過去の選ばれ方に照らして決める。委ねられ続けている種類でも、自分で決めてよいと一般化しない（`ask_type`を付けて`add_ask`すれば、聞かずに進めてよい型かをサーバーが判定する。4.1r）。`superseded_by`のある判断は答えとして使わず、置き換えた先の決定を読む
- 相手は振り分け済み（`promoted`）と回答済み（`answered`）の`kind='ask'`のaskで、`answered_at`の新しい順に500件まで。見送り（`dismissed`）・取り下げ（`withdrawn`）・回答待ち（`open`）は判断ではないので数えない（回答待ちの同じ問いは`add_ask`の重複・`similar_asks`の側で分かる）。答えを書いた決定（`promoted_decision_id`）が取り消された（`retracted_at`あり）askも除く
- 照合の語は`find_answers`と同じ規則（捨てる語・ありふれた語、埋め込みは使わない）で選び、askの問いの1行から取った語と語単位で比べる（`open_asks_answered_by`と同じ。全文検索のような部分一致はしないので、「推論環境」は「推論環境構築」に合わない）。大文字・小文字は区別しない。質問から使える語のうち2語以上（使える語が1つなら1語）がaskの問いの1行に出て、うち1語以上がありふれていない語なら合ったとみなす。同じ問いは語が合わなくても含める。並びは同じ問いが先、次に合った語の珍しさ（IDF）の合計が大きい順、同点は新しい順

### 4.1d 記録の形の検査
- `add_topic` / `add_activity` / `add_material`、およびタグを全置換する`update_activity(tags=)` / `update_material(tags=)`は、タグに`domain:`が1つも無ければ`DOMAIN_TAG_REQUIRED`で拒否する（ツールの入口で見る。サーバー自身が作る記録＝点検の資材・tag notesの退避は対象外）。判定は別名を解決した後で行い、domainタグの別名になっている素タグも数える。タグの全置換では、置換前の記録にもdomainが無ければdomainの無い置換を通す（domainを持つ記録からdomainを外す置換だけを拒否する。domainの無い古い記録で、読んだタグを付け替える呼び出しを止めないため）。decision/logは所属topicのタグを継承するので、明示タグには求めない。
- `add_logs`は`add_decisions`と同じく`topic_id`必須（無ければitemエラー）。
- `remove_relation`は、decision/logの唯一のtopic所属を外す削除を何も消さずに`LAST_TOPIC_MEMBERSHIP`で拒否する。付け替えは新しいtopicを足してから古いtopicを外す。
- `add_relation(relation_type="supersedes")`と`resolve_destabilization(resolution="revised")`の改訂先は、取り下げ済みのdecisionを置き換えの新しい側にできず、何も書かずに`VALIDATION_ERROR`を返す（取り下げた後継は置き換えに数えないのに、古いdecisionのpinだけが移ってしまうため）。インポートは出どころの辺をそのまま写すので対象外。
- `resolve_destabilization`は、(source, target)の間にdestabilizesの辺が無ければ何も書かず（`retracted`でもtargetを取り下げず）に`NOT_FOUND`を返す。`revised`の改訂先がtarget自身なら`VALIDATION_ERROR`。
- `add_relation`（すべてのrelation_type）と、作成時の`related`は、両端のどちらかが存在しなければ何も書かずに`NOT_FOUND`を返す。インポートでは張らずに`dropped_edges`に数え、所属topicを1つも張れなかったdecision/logは作ったうえで`warnings`に`no_topic_membership`を返す。`set_subject`の`link`は以前から相手の実在を確かめる。

### 4.1e 人の言葉を残す一言（human_voice_hint）

`add_activity`の応答と、結果に決定を含む`search`の応答に、人が決めた前提・指示・教えた事実を`add_decisions`に誰が決めたかの印（`ask.decided_by`）・効く範囲（`ask.scope`）・問いを付けて残すよう促す1文`human_voice_hint`を付ける。それぞれ同じ呼び出し元セッションで最初の1回だけ付け（サーバーのメモリに持つので、サーバーを起動し直すと出し直す）、呼び出し元を特定できないときは毎回付ける。`add_activity`の文は前提を説明にだけ書くのを、`search`の文は食い違いに気づいて問いだけ返して止まり人の指示が残らないのを防ぐ。

### 4.1f 人が答えた決定の印（human_answer）

`search`の結果・`check_in`の`context.decisions`・`find_answers`の`records`のうち決定の行に、その決定に結ばれた誰が選んだかが人（`decided_by="human"`）のask（振り分け済み・回答済み）があれば、`human_answer`に「人が答えた: <問いの1行> → <選ばれた答え>」を付ける。元の言葉の引用があれば、後ろに「／ 元の言葉「…」」を足す（4.1u）。効く範囲が付いていれば、その後ろに「／ 範囲: …」を足す（4.1ae）。`search`では、付いた行があれば`human_answer_hint`（その値は確定として扱い、依頼の欄の決めてほしいことや選択肢にも「変えたければ言ってください」の一言にも入れず、そのとおりに進める。今の頼みが食い違うときだけ聞く。範囲に「参考まで」とある答えは背景として読むだけにする）を同じ呼び出し元セッションで最初の1回だけ付ける。

置き換え済みの決定の行には`human_answer`を付けない。`check_in`と`find_answers`では代わりに`superseded_by: {id, title}`（置き換えを辿った先の現行の決定）を足す。`search`の`superseded_by`は直接置き換えた決定のidのまま。

### 4.1g 応答の先頭の1行（coverage_line）

検索・一覧・答え探しの応答は、最初のキー`coverage_line`に「引き方: … ／ 件数: … ／ 次: …」の1行を持つ（次の手が無ければ`次`は省く）。応答の奥の件数や`degraded`は読み飛ばされ、見えた分だけを全部と取り違えたり、意味の検索が落ちているのに「記録に無い」と言ったりするため、構造化された値の先頭に置く。返事待ちの警告（2.40）があるときだけ、その`warnings_text`がさらに前に来る。

- 付くツール: `search`・`search_tags`・`find_answers`・`get_topics`・`get_activities`・`get_decisions`・`get_logs`・`get_timeline`・`get_asks`・`get_signals`・`get_work_board`・`get_overview`
- `引き方`: 検索は実際に使えた手段（語の一致・意味・タグ名）と、意味の検索が停止中か。一覧は効いている絞り込み（`status=active`のように既定で効くものも含む）
- `件数`: 全体の数・見えている数・この後に残る数。0件なら理由。検索の数は関連度順の候補の数で、候補は`(offset+limit)×5`件までしか集めないので、そこに届いたら「以上」と書く
- `次`: 続きの取り方か引き直し方。意味の検索が停止中のときと`find_answers`が0件のときは、「記録に無い」とは言わないことも書く
- `get_decisions`・`get_logs`のactivity指定で、つながる話題が10を超えて古い話題を数えていないときは、そのことも`件数`に書く
- エラーの応答には付かない。意味の検索が停止中で短い語を引けなかった`KEYWORD_TOO_SHORT`（`degraded: true`）だけは、引き直し方を書くために付く
- `pull_precedents`は最初のキーの`guarantee`、`check_in`は`coverage`が同じ役目を持つので付かない

### 4.1h 検索の前に書いたときの近い記録（similar_records）

検索をしないまま記録を書いたセッションには、その最初の書き込みの応答の最初のキー`similar_records`に、書いたものに近い既存の記録を3件まで載せる（近い作業も付くときは`near_activities`の次。4.1p節）。形は`{note, records: [{type, id, title, snippet, superseded_by?}]}`で、`records`の要素は`add_logs`の`related_records`と同じ。検索を飛ばして書き始めると、続きの作業や前に人が答えたことに気づかないまま進むため。

- 付くツール: `add_activity`・`add_decisions`・`add_topic`。`add_logs`・`add_material`は毎回`related_records`を返すので重ねて付けず、最初の書き込みは済んだと数える
- 検索と数えるもの: `search`・`find_answers`・`pull_precedents`。1回でも成功すれば、その後の書き込みには付かない
- 呼び出し元を特定できない接続（接続のセッションIDが無いHTTP）では、検索したかも最初かも分からないので、`add_activity`にだけ毎回付ける
- 近い記録が無い、または意味の検索が停止中なら、キー自体が無い
- サブエージェントは親と別に数える。親が検索していても、その結果はサブエージェントに見えていないので、サブエージェントの最初の書き込みにも付く
- 数えた印はサーバーのメモリに256件まで持つ。サーバーを起動し直したときと、256件を超えて古い印から消えたときは、済んだセッションにももう一度付くことがある

### 4.1i 書き換わった決まりの知らせ（rules_changed / rules_version）

利用ガイド・常時の振る舞い・タグの注意書きは、窓が開いたとき（注意書きはタグに初めて触れたとき）に一度だけ渡る。書き換わったら、開いたままの窓の次のツール呼び出しで、変わった行だけを応答の最初のキー`rules_changed`とcontentの先頭に一度置く（食い違いの警告があればその下）。サーバーが替わった後でも届く。

- 対象: 起動器を通る窓。渡した版は`session_rules`に残る。注意書きは、全文を渡したタグだけを比べる（1行の案内に畳んだものは渡したことにしない）
- 書き直した行と新しい行は`＋`、無くなった行は`－`。並べ替えは変更に数えない。200字を超える段落は文ごとに比べる。全体で約3,000字を超えたら残りの行数と全文の読み方に畳む
- 出さないとき: サブエージェントの呼び出し、自分の呼び出しで書き換えた分（同じ呼び出しの間にほかの窓が書いた行は出る）、同じ応答で全文が届くタグ、しまわれたタグ、失敗した呼び出し（次の呼び出しで出る）
- 起こす・渡す・終える条件の表（2.46）は、`get_handling_table`で読んだことのある窓にだけ、同じ形で届ける
- Codexの手元の接続は、短い利用ガイドの方で比べる
- 渡した記録がまだ無い窓は、今の文を渡したものとして数え始め、知らせは出さない
- ツールの説明文は接続したときにしか読まれないので届かない。利用ガイドの変更を知らせるときに、そのことも書く
- 会話を要約・消去した後に、一度届けた行を出し直すことはしない

起動器を通らないHTTPの接続（コネクタなど）は窓を見分けられないので、`check_in`（`add_activity`の`check_in_result`も）の最初のキー`rules_version`（`near_activities`や動かない働きの1行〔2.46〕も付くときはその後）に、利用ガイドと常時の振る舞いの今の版と、14日以内の変更の要点（1つにつき200字まで）を1行で毎回置く。条件の表は版だけを並べる。注意書きは元から毎回全文が届く。

### 4.1j 閉じるときの人の答え（human_answer / close_answers）

hookの無い接続（launcherを通らないHTTPの接続）には、人の答えを記録に残すよう促す知らせも、終わりに記録を拾う仕組みも届かない。答えを残さずに作業が閉じられると、次のセッションが同じことを聞くため、閉じる道具に「この作業で人が答えたこと」の欄`human_answer`を置く。

- 要る呼び出し: hookの無い接続からの`update_activity(status="completed")`と`judge_goal`で、未完了の作業を実際に閉じるとき。launcherを通る接続・HTTPの外の接続では任意。寝かせる・見送る・自動クローズ・作業一覧の画面から閉じる操作では求めない
- 空のとき: `HUMAN_ANSWER_REQUIRED`を返し、何も書かない（`judge_goal`の判定も、同じ呼び出しの題やaskの付け替えも残らない）。まだ答えの無い問いのうち、このセッションが`add_ask`で積んだものと閉じる作業を止めているものを、`error.open_questions`（`[{id_raw, question}]`、新しい順に5件まで。残りの件数は`error.open_questions_more`）に載せる
- 「無し」（「なし」も同じ）: 何も残さずに閉じる
- 書いたとき: 閉じた後に、人の決定（`ask.decided_by="human"`）として作業の話題に残す。話題の無い作業では説明の末尾に足す。`judge_goal`が複数の作業を閉じるときは、話題のある作業1つに1件だけ残す。残した先は`human_answer_saved`（`{type, id}`。残せなければ`{error}`で、作業は閉じたまま）
- `status="completed"`以外と一緒に渡すと`VALIDATION_ERROR`。欄の中身が本当かは確かめない

hookの無い接続で閉じた応答には、使われ方の数`close_answers`が付く。

| キー | 中身 |
|---|---|
| `closes` / `none` / `none_share` | この欄を通して閉じた回数、そのうち「無し」の数と割合 |
| `left_open_after_refusal` | 欄が空で断られ、いまも閉じていない作業の数 |
| `slowed` | 閉じる数が減ったか。最初の20件を10件ずつに分け、後半の最初から最後までの時間が、前半の2倍を超えていればtrue（10件目と11件目の間はどちらにも数えない） |
| `rework_reasons` | 20件目の応答にだけ付く。欄の作り直しが要ると見る理由（`none_share` / `slowed`）の列。空なら要らない |
| `repeat_questions` | 二度聞きの記録（`precedent_miss`のシグナル）の数。最初に欄を通した時刻の前と後で、同じ長さの期間（`days`日）を比べる（`before` / `after`）。起動器を通らない窓だけが申し出た分は下限なので混ぜず、`remote_at_least: {before, after}`に分ける |

20件目を閉じた応答にだけ、最初のキー`close_answer_notice`に数のまとめが載る。「無し」が80%を超えているか`slowed`なら、欄の作り直しが要ると書き、同じ判定を`close_answers.rework_reasons`に載せる。

### 4.1k 会話で最初の応答の引き継ぎ（handover）

作業を開かず検索だけで答える窓にも前の窓の続きが渡るよう、起動器を通る窓が会話で最初にCALMのツールを呼んだ応答の先頭（最初のキー`handover`とcontentの先頭。食い違いの警告と`rules_changed`があればその下）に、要点を一度だけ置く。ツールの種類は問わない。`check_in`の`env.dashboard`・`env.notices`はそのまま残る。

- 直近の作業: 窓が最後に`check_in`した時刻の新しい順に3件。状態、何時間前か、ほかに開いている窓があるかを添える。同じリポジトリ（worktreeは片付けた後でも本体に数える。リポジトリでなければ同じフォルダ）で開いた窓の作業に絞り、無ければ作業は出さない。窓の場所が分からないとき（Codexなど）だけ、場所を問わず出してそう書く
- 人が決めたこと: 作業ごとに3件まで。作業に直接つないだ決定とその作業を止めていた問いの答えを先に、足りなければ作業の話題の決定で埋める。取り消し・置き換え済みと、効く範囲がこの場所に及ばないものは出さない。範囲を限った決定には範囲を添える（4.1ae）
- 題が近い作業が並んだときだけ、迷うなら題を並べて人に聞くよう一言添える
- 開いた問い: `get_asks(order="importance")`と同じ順で3件まで（食い違いの組について積んだ問いは除く。4.1v。`CALM_ASK_SHOW_LIMIT`が小さければその件数、`CALM_ASK_RECEIVER=orchestrator`なら出さない）
- 拾い手の無い答え: 新しい順に3件と、引き取る手順。起きた窓か記録役が引き取って10分以内のものは除く
- 出さないとき: サブエージェントと記録役の呼び出し。無人実行の窓には作業だけを出す。渡すものが何も無ければキー自体が無い
- 渡したことは`session_handovers`に残し、サーバーが替わっても二度は出さない。`/clear`で会話が替わったときと、前に渡してから6時間を過ぎて会話を再開したときは出し直す。同じ会話の途中で起動器だけがつなぎ直されたときは出さない。足すと応答全体が`CALM_CHECKIN_HARD_MAX_CHARS`（既定32,000字）を超えるときは、本来の結果を優先して次の呼び出しに回す。失敗した呼び出しでは渡したことにせず、次の呼び出しで出す
- 起動器を通らないHTTPの接続（コネクタなど）は窓を見分けられないので出さない。作業を開いた応答の一覧だけが届く

### 4.1l 読んだ決定の変化（premise_changes / changed_since_asked）

窓が作業の途中で読んだ決定が、読んだ後に置き換え・取り下げ・移し替えられたら、その窓の次のツール呼び出しで、応答の最初のキー`premise_changes`とcontentの先頭に1回だけ置く（食い違いの警告・掲示板の返事があればその下）。古い方と新しい方の題に、誰が決めたか（人・Claude・印なし）を付ける。返事は求めない。

- 読んだ決定: ツールの応答に載った決定（検索結果や一覧で題だけ見えたもの、自分が書いたものを含む）。サーバーのメモリに窓ごとに1,000件まで、読んだ時の状態と一緒に持つ。記録には残さない
- 変化: 置き換え、取り下げ、また有効になった（取り下げか置き換えが無くなった）、読んだ時の話題から外れた。話題が足されただけ・タグや本文の変更は出さない。今の状態と比べるので、どのツールで変わっても出る。置き換えが続いたときは今の決定だけを示す
- 量: 5件まで1行ずつ。残りは件数と番号（20件まで）
- 出さないとき: 自分の呼び出しで名指しして変えた決定（それが置き換えていた古い決定も）、窓を見分けられない接続、記録だけをする窓の呼び出し。`reply_warning`で置き換えた決定と、送り直された記録が置き換えた決定も、自分で変えた分に数える。サブエージェントは親と別に覚え、親が読んだ分は出さない
- 足すと応答が上限を超えるときは、次の呼び出しで出す
- 知らせた置き換えは、食い違いの結果の1行（4.1v）では重ねて出さない
- サーバーが起動し直して控えが消えた窓: 前の呼び出しより後に置き換え・取り下げされた決定を、読んだかは分からないものとして次の呼び出しで1回出す。check_in先の作業の話題のものを先に並べる。前の呼び出しの時刻は最大60秒古いことがあるので、その間の変化が重ねて出ることがある
- 道具の前: 手元のClaude CodeとCodexでは、書き換える道具の前では毎回、読む道具の前では3分ごとに（Codexは区別せず毎回）、止める指示を見るhook（`hooks/stop_notice_hook.py`）が`POST /session/premise-changes`でサーバーに聞き、未読の知らせを文脈に足す。道具は止めない。サーバーがいない・1秒で返らないときは何も出さず、知らせは次の機会に残る。返らなかった窓は、その後60秒は聞かない。サブエージェントの道具の前には出さない。リモート接続では次の呼び出しで届くだけになる

回答済みのaskを`get_asks`か`check_in`の`asks`で渡すとき、問いを最初に積んだ後に置き換え・取り下げされた決定があれば、そのaskに`changed_since_asked`（説明の1行と、変わった決定の行の配列。2件まで1行ずつ、残りは件数と番号5件まで）を付ける。見るのは、askが止めている作業の話題の決定と、呼んだ窓が読んだ決定。無ければキーごと出さない。

### 4.1o 前に入った窓の様子（control.previous_windows）

`check_in`したactivityに前に入ったセッションが、生きているか終わったかと、最後の記録の後にファイルを書き換えた分を返す。途中で落ちたセッションの「作業中」の印が残っていても、後から入るセッションが、入ってよいかと、どこから確かめればよいかを最初の応答で分かるようにするため。形は`{live: [...], ended: [...], guide}`で、どちらも最大3件。出すものが無ければキー自体を省く。サブエージェントには付けない。

- 各件は`{harness, host, cwd, last_active_min, unrecorded?}`に、`live`では宛先の`name`・`alias`、`ended`では`ended_how`が付く。値の分からないキーは省く。`last_active_min`は、最後のツール呼び出しか`check_in`からの分（使っていないセッションにも届く起動器の心拍は数えない）
- `live`: 生きているセッション。このactivityへ新しく入ったcheck_inにだけ出す（入り直しでは繰り返さない）。`name`は、呼び出し元と相手が同じ機械のClaude Codeのときだけ付く。`alias`は`get_sessions`と同じ値で、`name`の無い相手（Codexなど）にも付く。`guide`は、`name`のある相手にはSendMessage、無い相手には`alias`を`question_to`にした掲示板の問いで分担を決めるよう案内する。台帳は後から入るのを断らない
- `ended`: 終わったセッション。`ended_how`は`closed`（閉じた・サーバーと同じ機械のCLIのプロセスが無い）か`lost`（つながりが切れただけで、生きていることもある）。新しく入ったcheck_inでは最後に終わった1件と、`unrecorded`のあるものを出す。入り直しでは`unrecorded`のあるものだけを、記録が書かれるまで出す
- 生死はセッション台帳から導く（`env.nearby_sessions`と同じ規則。サーバーと同じ機械の行は、CLIのプロセスが無ければ心拍の期限を待たずに終わったとみなす）。つなぎ直しや再開で台帳の行が替わった会話は1つにまとめ、生きている行があれば`live`に出す。生きているセッションを終わったと見誤ることがあるので、`lost`には`guide`で、書き換える前に今も動いていないかを見るよう添える
- `unrecorded`: `{writes, last_write_min, files?, more_files?}`。`writes`は最後の記録の後の書き換えの回数（少なくとも。落ちたセッションでは最後の数回が入らないことがある）、`files`は触ったファイル5件まで（`cwd`の下なら相対パス）。書き換えの道具の前のhookが数えるので、hookの動かない接続（リモート接続・Codex）のセッションの分は無く、シェルでの書き換えは`sed -i`などその場の書き換えだけを数える
- `unrecorded`は、`add_logs`・`add_decisions`・`add_material`・`update_material`か、`description`を渡した`update_activity`が成功すると消えて、数え直しになる。そのセッション自身の記録のほか、終わったセッションの分は、その後にこのactivityへ入ったセッションの記録でも消える
- `moved_on`は、今は別のactivityに入っているセッション（`unrecorded`を残したときだけ出る）。`maybe_self`は、リモート接続のつなぎ直しで残った呼び出し元自身の古い接続かもしれない行。呼び出し元と同じ会話の行は出さない

### 4.1p 近い作業と、そこにいる窓（near_activities）

`add_activity`と`check_in`の応答の最初のキー`near_activities`に、題と説明の近い作業を2件まで、最後に動いた時刻つきで載せる。始める前に重なりへ気づけるようにするため。話題のつながりは見ないので、作ったばかりでまだ話題に結ばれていない作業でも見つかる。形は4.1hと同じ`{note, records}`で、`records`の要素は次のとおり。

| キー | 中身 |
|---|---|
| `type` / `id` / `title` / `snippet` / `status` | `type`は`"activity"`。進行中・未着手・寝かせ中・見送り・完了のどれも載る |
| `last_moved_at` / `last_moved` | 最後に動いた時刻（UTC）と、そこから今までの長さ（「12分前」など）。作業の更新・最後のcheck_in・そこにいたセッションの最後のツール呼び出しの新しい方 |
| `relation` | `check_in`で、同じ作業にいる別の窓を載せた要素だけに付く`"same_activity"`。2件とは別に先頭に置き、`snippet`と`last_moved*`は付かない |
| `windows` / `more_windows` | その作業に最後にcheck_inした、生きた窓を2つまで（先に入った順）と、残りの数 |

`windows`の要素は`{name?, alias?, harness?, host?, idle?, entered, talk}`。`entered`は、呼び出し元より先に入った窓なら`before_you`、後なら`after_you`。作業に入った時刻（`sessions.activity_entered_at`）で比べ、入り直しやつなぎ直しでは変わらないので、両方の窓から見て順番が一致する。`talk`は話しかけ方で、同じ機械のClaude Code同士なら`SendMessage`の宛先、それ以外（Codex・リモート接続・別の機械・無人実行）なら`board`タグの話題に問いを置く道。`alias`は`get_sessions`と同じ値（Codexやリモート接続の窓にも付く）で、そのまま`question_to`に使える。

- 近さは、書き込みのときに保存した埋め込みの類似度が`CALM_RELATED_RECORDS_SIMILARITY_THRESHOLD`以上のもの。意味の検索が停止中で埋め込みが無い作業では、近い作業は探さない（同じ作業にいる窓は載る）
- 上から2件に窓のいる作業が無くても、しきい値を超えた候補に窓のいる終わっていない作業があれば、2件目をそれにする
- 載せないもの: goalの条件でつながる親・子・同じ親の子（手分けしている作業）、自動の束。関連・依存でもう結んである作業は、終わっていなくて窓がいるときだけ載せる。自動の束の子どうしは手分けではないので載せる
- 窓の生死は台帳で決めるが、このサーバーと同じ機械の窓ではCLIのプロセスも見る。プロセスが無ければ載せない。台帳で終わり扱いでも、プロセスが生きていて会話識別子が同じなら載せ、台帳の終わりの印を外す（同じ会話の別の行が生きていれば、その行に作業を引き継がせる）
- 窓のいる終わっていない作業があるとき、`note`に段取りの決め方が付く: 先に入った窓が続け、後の窓は事実を渡して別の切り口に移る。返事が無ければ相手の作業の話題に書き残して進む。決めた段取りは自分の作業の説明に残し、人には、待ちや結果が変わるときだけ1行で知らせる。人に聞くのは方向が食い違うときだけ
- `add_activity`で`similar_records`も付くときは、`near_activities`が先で、そこに載せた作業は`similar_records`に重ねない。`check_in_result`の中には付けない
- サブエージェントの`check_in`には付けない（親の作業の一部をしているため）。`add_activity`には付く。記録役の呼び出しには、どちらにも付けない

### 4.1u 記録に結ばれていない人の言葉（human_words / quote_check / unrecorded_words）

人がその場で答えたこと・教えた事実は、窓が決定か対象の事実に書かないまま閉じると残らず、次の窓が同じことを聞いていた。ベータ機能`human-words`を有効にした窓では、hookが人の発言を原文のまま`human_words`に控え、記録に引用で結ばれるまで残す。サーバーは環境変数を見ず、控えの行があるかだけで動く。

**控える**: 人の発話（UserPromptSubmit）と、選択肢の画面（AskUserQuestion）で選んだ答え。直前にClaudeが聞いていたことも一緒に残す。スラッシュコマンド・中継や通知のターン・サブエージェント・人のいない窓（`claude -p`・`claude --bg`・ペインで起こした子）・記録役の窓は控えない。`claude --bg`に人がつないで話した分も、親のClaudeの依頼と見分けられないので控えない。鍵やパスワードらしい部分は伏せ、4,000字より後ろは残さない。

**結ぶ**: `add_decisions`のitemの`ask.answer`か、`set_subject`の`facts`の`quote`に、人の言葉をそのまま（一部でよい）渡す。全角半角・大文字小文字・空白・句読点の違いを無視して控えに含まれていれば、その発言は結ばれたものになる。発言の一部だけを引用しても全体が結ばれたことになり、残りは示さない。語が似ているだけの発言を機械が結ぶことはしない。

控えが1件も無い環境では、照合も印も付けず何も残さない（`ask.answer`は回答本文として残るだけ、`quote`は使わない）。

応答の`quote_check`:
- `state`: `verified`（控えにあった。人が受け箱か作業ボードに自分で書いた答えの中にあったときも。Claudeが書き写した答えは数えない）・`not_found`（控えに無い。`note`に確かめ方。記録は断らずに残す）・`unverified`（この会話の控えが無い・長くて途中で切った・もう本文を消した発言があり、確かめられない）。6字より短い引用（「はい」など）は同じ会話の控えとだけ照らす
- `bulk`: 1つの発言の同じところで2つ以上の決定に答えた。結ばれた決定すべてに「まとめて了承」の印が付く。別々のところを引用した決定には付かない
- この会話の控えがあるのに、`decided_by="human"`のitemに`answer`が無ければ`ITEM_ERROR`。`resolves`・`answers_asks`を渡したitemと、サブエージェント・記録だけの呼び出しの呼び出しには求めない。控えの無い接続（リモート・有効にしていない窓・会話を見分けられないCodex）にも求めない

決定を読む所の`human_answer`には「／ 元の言葉「…」」が付き、`not_found`・`unverified`・`bulk`の分はそれぞれ「控えに無い言葉」「控えが無く確かめていない」「まとめて了承」と添える。

**出す**（受け箱のaskへの答えとして既に残っている発言は、どこにも出さない）:

| いつ | どこに | 何を |
|---|---|---|
| 次の人の発話か、次のCALMの道具の応答の先頭（最初のキー`human_words`） | 言った窓 | 名前・値・状態を言ったのに結ばれていない発言の、1行の確かめ。1つの発言につき1回だけ。check-in前のはじめの一言を出す発話では出さず、次の機会に回す |
| 作業を開いた応答（`check_in`・`add_activity`の中のcheck_in）の先頭 | 次の窓 | もう閉じた別の窓で言われ、結ばれずに残った発言を3件まで。同じ作業で言われたもの、作業が分からなければ同じ場所で言われたもの。1件につき3回まで。台帳に無い窓は、最後の発言から24時間たてば閉じたとみなす |
| 圧縮の直後（SessionStart） | 同じ窓 | 圧縮の前に言われて結ばれていない発言を5件まで |
| `find_answers`の応答の`unrecorded_words` | 聞こうとした窓 | 同じ語を含む、結ばれていない発言を3件まで（`{said_at, words, matched, asked?}`）。読み方は`unrecorded_words_hint` |

返事の終わり（Stop）では何もしない。サブエージェントと記録役の呼び出しにも、別の機械からの接続とコネクタにも出さない（言葉をこの機械の外へ渡さないため）。貼り付けた文や他人の話も人の発言として控えるので、本人の方針かどうかは読んだ窓が見分ける。

**消す**: 結ばれた発言は1日後に本文を、控えの行は30日で行ごと消す（控えるとき・作業を開いた応答を組むとき・サーバーの起動時）。日数はDBの中の行の話で、スナップショットの写しは世代が入れ替わるまで残る。引用は記録の側（`human_word_links`）に残る。

### 4.1z 人の番（due_on / human_waiting / order_reason）

本人が答える番には、本人が答えるか手を動かすまで進まないものを残す。判定・数え方・並べ方はサーバーの読み出しの中（`src/services/human_queue.py`・`work_board_service.py`）にあり、`get_work_board`・`get_asks`・`get_overview`と、作業ボード・askボードのHTTP APIが同じものを使う。hookに頼らないので、リモート接続やCodexから引いても同じ結果になる。

そもそも人に聞くかどうかは4.1rの線が決める。線が聞かずに済ませた問いは積んだ時点で答え済みなので、ここには出ない。線がまだ聞く側の問いは、軽い問いでも人の番に出る。

**誰の番か（`get_work_board`）**:
- 自分のgoalにClaudeの条件が1つでも開いていれば、人の待ち（open ask・人の条件）があってもClaudeの番にし、待ちは`stop.human_waits`（`{count, first}`）に添える。人の答えを待つaskに結んだClaudeの条件は残りに数えない
- Claudeの条件が残っていても、待っている先が外部・誰も着手していない作業・人の番の作業だけで、Claudeに今できることが無いなら、人の番に戻す
- それ以外で、人がやるまで残りも進められないときは、作業者が止まっている理由を人の担い手で書けば人の番になる
- 親・依存待ちの担い手は、根っこにClaudeの番が残っていればClaude、無ければ人→外部→なし。担い手が分かれていれば`stop.root_holders`に担い手ごとの根っこの数を返す
- `halted`（窓が止まった、担い手は外部）: 作業者が理由を書いた後に、その作業を最後に開いた窓の心拍が途絶えたもの。書いた理由は使わず`stop.stale_reason`に残し、人の番と書いてあったなら`stop.reason`にも「止まる前は人の番」と出す。普通に閉じた窓、同じ作業を開いた生きている窓があるもの、心拍の無いつなぎ方、確かめ方のある理由（4.1s）は`halted`にしない。open askか人の条件が残っていれば、`halted`ではなく人の番になる

**本人が答える件数**: `human_waiting`は`{total, asks, conditions}`。`total`＝`asks`（open askの数）＋`conditions`（判定前のgoalの開いた人の条件の数）。`conditions`に数えないのは、open askに結んだもの（askの側で1件）、記録に結んだもの、作業に結んだもの（人がやる作業としてまだ着手されておらず、open askも無いものは数える）、作業が全部completed・shelvedのgoalのもの。人の番の作業の数とは一致しないことがある（1つの作業に問いが2つある、Claudeの番の作業に問いが添えてあるなど）
- `get_asks`では、`status="open"`の一覧に付く。`ids`か`blocking_activity_id`で引いたときは付けない

**並べ方**: 上から順に比べる。上の3件には理由（`order_reason`。例「期限12/31・3件を止めている・取り消せない・5日待ち」）を付ける
1. 期限が過ぎたか3日以内のもの（近い順）。期限は`add_ask`の`due_on`（任意、`YYYY-MM-DD`。形が違えば`VALIDATION_ERROR`）
2. 止めている作業の数が多い順。問いが止める作業に、依存で待つ作業と上の計画までたどった開いた作業を足して数える
3. 取り消せないもの（`risks`に`irreversible`がある問い）
4. 期限のあるもの（近い順）
5. 問いのある作業（`get_work_board`だけで効く）。書かれた理由だけで人の番になっている作業や、問いに出していない人の条件だけの作業は、待った日数が長くても、1〜4が同じなら問いのある作業の後に並べる
6. 待った日数の長い順（同じ日数なら、積まれた回数の多い順。それも同じ問いは、最後に積まれたものから）

`get_work_board`では、問いのある作業を、その問いの`get_asks`での順のまま並べる。1つの問いが複数の作業を止めていれば、どの作業も、その問いが止める作業全部の数で並ぶ。1つの作業に問いが複数あれば、先に来る問いの順を使う。根っこの人の番を待つだけの作業を、人が直接手を打てる作業の後に並べる。

### 4.1q 掲示板の返事・答えの頼み・期限の知らせ（board_notice）

掲示板の問いに関わる知らせを、相手の窓が次にCALMのツールを呼んだ応答の先頭（最初のキー`board_notice`とcontentの先頭。食い違いの警告があればその下）に載せる。ツールの種類は問わない。サーバーは見回らず、経過時間を見るのはどれかの窓がCALMを呼んだときだけ。

| 知らせ | 届ける窓 | いつ | 1応答の上限 |
|---|---|---|---|
| 返事 | 問いを出した窓。もう無い・見分けられないなら、問いを出した作業に入った窓 | 返事が書かれた後（直近7日の返事） | 3件 |
| 期限 | 返事と同じ | 問いを置いて4時間を過ぎ、まだ開いている | 2件 |
| 答えの頼み | 選んだ作業に入っている窓。掲示板でしか呼べない窓を名指ししたなら、その窓 | 問いを置いて30分返事が無く、期限の前。掲示板でしか呼べない窓の名指しは、待たずにすぐ | 1件 |

- 回数: 1件につき1回。上限を超えた分は次の応答に載せる。届けた印は`board_replies.delivered_at`・`board_questions.reply_by_told_at`・`request_delivered_at`に残り、サーバーが替わっても二度は出さない。待っている間に同じ件で起こされた窓には載せず、印だけを付ける
- 返事: 題と本文の先頭400字、全文の読み方、`closes_questions`での閉じ方を添える。問いがもう閉じていれば、出した本人の窓にだけ、閉じていると添えて届ける。自分が書いた返事は届けない
- 掲示板でしか呼べない窓: `get_sessions`で`name`が無く`alias`がある窓（Codex・リモート接続など。`alias`は`作業の題@ランタイム`）。SendMessageも待機中の起床も届かないので、その`alias`を`question_to`にした問いを、その窓が次にCALMを呼んだ応答に載せる。30分のあいだは同じ作業の別の窓には渡さない。止まっている窓は起こせない
- 頼む作業の選び方: 名指しされた窓の作業、問いが出た作業、同じ流れ（goalの親子）の作業、問いの話題につながる作業、同じ`domain:`で内容の近い作業の順に見て、開いている窓のある作業を先に選ぶ。無ければ、いちばんつながりの強い、窓の無い作業に宛てておき、窓が入ったら届ける。問いを出した窓がもう無ければ、問いが出た作業の窓は締める側なので頼まない。選んだ理由を知らせに添える。近い作業が無いか、選んだ作業が閉じたら、30分以上おいて選び直す
- 出さないとき: サブエージェントと記録役の呼び出し。無人実行の窓には、自分が出した問いの返事と期限だけを出す
- 足すと応答全体が`CALM_CHECKIN_HARD_MAX_CHARS`（既定32,000字）を超えるときは、本来の結果を優先して次の呼び出しに回す
- 窓を見分けられない接続（コネクタなど）は、作業を開いた応答（`check_in`と、`check_in_result`の付いた`add_activity`）でだけ受け取る。その接続が出した問いは、掲示板か元の話題につながる作業のうち24時間以内に動いた最新のものを、出した作業とみなす
- この知らせを始める前に書かれた返事は応答に載せず（待っている窓は今までどおり起きる）、前に置かれた問いは期限なしとして扱う

### 4.1t 書いた決定と近い決定の関係（near_decisions）

新しい決定が古い決定をやめさせる物なのに置き換えの印を付け忘れると、古い決定が有効なまま後の窓に渡る。`add_decisions`で書いた直後に、近い有効な決定を並べ、書いた窓に1件ずつ関係を選ばせる。

- **候補**: 書いた決定と意味が近く（`related_decisions`と同じ閾値）、同じ話題か、同じ`domain:`タグを持つ有効な決定。近い順に3件まで。数分前の決定も自分が前に書いた決定も入れる。取り下げ・置き換え済み（`supersedes`で今置き換えた物も）と、同じ呼び出しで一緒に書いた決定は入れない。embeddingサーバーが使えないときは何も出さない
- **出し方**: created要素に`near_decisions: {candidates: [{warning_id, decision_id, title}], note}`。同じ応答の先頭（`warnings_text`）から返事待ちを出し、次の呼び出しからは番号と題だけの短い形で出し続ける。求めるのは初めて見せてから1時間までで、返さないままターンを終えたら次のターンの頭でもう一度だけ出してやめる（やめた後も返事は受ける）。1回に並べるのは新しい方から6件まで。人が決めた決定と、だれが決めたかの印（`ask.decided_by`）が無い決定には、そのことを添える。窓の識別が無い呼び出しには次の呼び出しで出せないので、返し方まで入った同じ文を`note`に1回だけ入れる（一緒に書いた2件目からは返し方の説明を省く）
- **返し方**: `reply_warning`の`verdict`で、`supersede`（置き換える）・`compatible`（並び立つ）・`off_target`（関係ない）のどれか。`supersede`なら、その決定に置き換えの印を同じ書き込みで張る（`add_relation(relation_type="supersedes")`と同じくpinも移る）。返事を`supersede`から書き直すと印を外す（移ったpinは戻らない）。古い方に人が決めた印があるか、印がどちらも無いとき（人が決めたかもしれない）は、書いた決定に人が決めた印が無ければ`supersede`にできず、`VALIDATION_ERROR`で置き換え方を返す。印が無い古い決定を読んでClaudeが決めたものと分かったときは、`add_relation(relation_type="supersedes")`で置き換える。窓の識別が無い呼び出しは、識別のある窓が書いた決定の欄には返せない。印は決定まるごとに付くので、古い決定の一部だけを変えるときは`compatible`で返す
- **用済み**: 返す前に、どちらかの決定が取り下げか置き換えになれば（`add_relation`で印を張ったときも）返事を求めない。戻れば求め直す
- **数え方**: 返さないままターンを終えた・窓が閉じた欄は、食い違いの警告と同じ道で`custom:unanswered_warning`に1件ずつ積む（`context.near_decision_id`つき）。窓の識別が無い呼び出しの分は返事不明にし、積まない。内訳は`get_signals(include_stats=True)`の`stats.warning_outcomes.near_decisions`（`{opened, outcomes: {supersede?, compatible?, off_target?, missed?, unknown?, ...}, limit}`、直近30日）と、`get_mechanism_status`の`decision-relations`
- **絞り込み**: 直近30日の返事が10件以上で「関係ない」が半分以上なら、いちばん近い1件だけにする（`limit`）
- **出さない書き込み**: 記録だけを許された呼び出しと、道具の応答として返らない決定（`resolve_ask`の`promote`・作業を閉じるときの人の答え・人の止める指示）

### 4.1ae 人の指示が効く範囲（ask.scope）

人の指示を決定に残すとき、どこまで効くかを必ず選ばせる。範囲が無いと、その場の指示（「今日はテストを省いていい」）が決まりとして残り、別の作業の窓も従ってしまうため。範囲は言葉を聞いた窓が選び、サーバーは中身から推さない。迷ったら狭い方を選ぶ。判定は`src/services/instruction_scope_service.py`、置き場は`decision_scopes`表。

**付ける**（どの接続でも同じ）

- `add_decisions`のitemの`ask.scope`。`decided_by="human"`なら必須で、無いitemは選び方を添えて`ITEM_ERROR`にする
- `resolve_ask(action="triage", verdict="promote")`の`scope`。人が答えたask（`decided_by="human"`）の昇格では必須
- `add_decisions`の`answers_asks`・`resolves`で人が答えたaskを閉じるitemも、`ask`を省けば`ITEM_ERROR`（`ask: {decided_by: "human", scope}`を付けさせる）。開いているaskを閉じるときは、誰の答えか分からないので求めない
- `"activity"`は、書いた窓が作業を開いていなければどの作業にも効かないものとして残し、そのことを応答に書く。最後に開いた作業がもう閉じていれば、それも書く。`"repo"`は、窓の作業場所のリポジトリが分からなければ（リモート接続・リポジトリの外）エラーにし、名前を書かせる。リポジトリの名前は`origin`の`owner/name`、`origin`が無ければ本体のフォルダ。worktreeは本体と同じに数える。大文字小文字は区別せず、ownerの無い名前は後ろの部分だけで比べる。URLで渡された名前は`owner/name`にして残す。フォルダと`owner/name`は比べられないので、内とも外とも決めない（`origin`を足す前に残した決まりなど）
- 別の窓が入っている作業を人の言葉で止めたときにサーバーが残す決定には、その作業の範囲を付ける

**窓が範囲の中か**: `"all"`はいつも中。`"activity"`は、その作業か、goalの親子でその下にある作業を開いていれば中。`"repo"`は、窓の作業場所が同じリポジトリなら中。窓が作業を開いていない・作業場所が分からないときは決めず、範囲だけを見せる。範囲の無い決定（範囲を選ばせる前の決定・作業を閉じるときに残した人の答えなど）は、印を付けずに今までどおり扱う。

**見せる**: `human_answer`の後ろ、`past_judgments`の`scope`、`get_decisions`・`get_by_ids`の決定の`scope`、食い違いの警告と近い決定の行に、「範囲: この作業だけ」「範囲: リポジトリ acme/shop だけ（この窓は別のリポジトリ。参考まで）」のように付ける。「参考まで」とある答えは、答えとして流用せず背景として読む。`find_answers`では、範囲の外の人の答えを先頭に出さない。問いを出す前の照らし合わせ（4.1n）と二度聞きの候補は、中と言えない答えを数えない。

**リポジトリに限った決まりを届ける**

- `check_in`の`context.repo_rules`: 窓の作業場所のリポジトリに限った、生きている人の決定。話題が違っても出す。新しい順に5件まで、残りは`more`に件数。`context.decisions`にもう出ているものは重ねない。作業場所が分からない窓には出さない
- 新しい記録の知らせ（check-in以降に関連する話題へ足された記録）と、会話で最初の応答の引き継ぎでは、別のリポジトリに限った決定を出さない
- `check_in`の`control.decisions_after_description`は、範囲の外と分かる決定（別のリポジトリ・別の作業に限ったもの）を数えない
- 食い違いの警告: リポジトリに限った決定は、最後に入った窓が別のリポジトリにいた作業を相手にしない。1つの作業に限った決定は、名指しした作業のほかは、作業のつながりの外の作業を相手にしない（記録の近さで探す必要が無いので、意味の検索が止まっていても`conflict_check.result`を「照らせなかった」にしない）。`supersedes`で置き換えられた決定の作業には、範囲を問わず知らせる

**消さない・広げない**

- 狭い範囲の決定で広い範囲の決定は、また別のリポジトリや、続いている別の作業に限った決定は、置き換えられない（`supersedes`・`add_relation`・`reply_warning`のどれでも断る。範囲の外でも決まりが消えるため）。どちらかに範囲が無ければ断らない。範囲を限った決定で、範囲の無い人の決定を置き換えたときは、範囲の外でも効かなくなったことと外し方を`supersedes_note`で返す（`add_decisions`のcreated要素・`reply_warning`。食い違いの警告への返事では`conflict`の中）。食い違いの問いに答えた決定で、答えの範囲の外にも効く方は`conflict_leftover`（4.1v）に挙げない
- `propagate_to`の振る舞いへは`"all"`だけ、タグの注記へは`"activity"`以外を写せる。それ以外は`propagation_failed`になる（決定は残る）

**直し方と限り**: 選び違えた範囲は直すまでそのまま効く。広げるなら、範囲を直した決定で`supersedes`する。狭めるなら、元の決定を`retract`して書き直す。リポジトリで絞る配達は、サーバーが窓の作業場所を読める接続だけで働く。リモート接続では範囲の文だけが付く。

### 4.1s 待ちが済んだと分かる確かめ方（check / seen / stop_check / reflect）
待ちに「何を見れば済んだと分かるか」を持たせ、見た結果を書いて閉じる（`src/services/done_check_service.py`）。サーバーは対象を見に行かず、時刻で回る処理も持たない。見るのは応答を読んだ窓。

**形**: `{target: 見る対象（300字以内）, done: 済んだ印（200字以内）}`。見た結果は`seen`（300字以内）。
- goalの条件: `set_goal`・`update_goal`の`add`の条件に`check`、既にある条件には`edit`の`check`（`null`で外す）。担い手は問わない。足しても待ち始め（`updated_at`）は動かない
- 止まっている理由: `update_activity`の`stop_check`。`stop_reason`と一緒か、単独で今の理由に足す

**求める時**: 人か外の待ちとして開いたのに確かめ方が無いと、書き込みは通したうえで応答に`check_request`が付く。`set_goal`・`update_goal`では、その呼び出しで足した・担い手を変えたopenの条件のうち、何にも束縛されていないもの（問いに結んだ条件は答えそのものを待つので求めない。人の判断を待つだけの条件なら足さなくてよいことも書く）。`update_activity`では`stop_holder`がhumanかexternalのとき。

**閉じ方**: 確かめ方のある待ちは、誰かの「やった」や答えの記録だけでは済みに数えない。
- `{"op": "set", "id", "state": "satisfied", "seen"}`で閉じる。`seen`が無ければ`VALIDATION_ERROR`。見て済みと分かった人の条件は、人の答えの記録に結ばなくてよい
- まだなら`{"op": "set", "id", "checked": true, "seen"}`で、見たものと時刻（`checked_at`）だけを残す
- `seen`無しで済みになる道（作業ボードで人が済みにした・`checked_by="human"`・`resolves`・問いを閉じた・子の作業が閉じた）では、条件はsatisfiedになるが「未確認」（2.35の「人の答え未確認」と同じ扱い。`flags`の`unconfirmed`・規則16・`judge_goal`の`GOAL_HUMAN_ANSWER_UNCONFIRMED`）のまま残り、次に開いた窓が見て確かめる。見て済んでいなければ`state="open"`に`seen`を付けて戻す。`resolves`の応答には`check`と`check_hint`が付く
- 止まっている理由は、`stop_check={"seen"}`を渡さないと消すことも別の理由に替えることもできない。見回り（`/api/activities/{id}/stop-reason`）は対象を見ていないので、確かめ方のある理由には`CONFLICT`を返す。作業ボードは、確かめ方のある理由を、後で作業が触られても古いものとして扱わず使い続ける（見回りが拾い直さない）
- まだ開いた問いに結んだ条件を見て済みにしても、問いは自動では閉じない。`check_before_waiting`に、問いも`resolve_ask`で下げる呼び出しが付く

**先頭に出す時**（`check_before_waiting`。`src/middleware/done_check_middleware.py`）: 待ちごとに、見る対象・済んだ印・前に確かめた時刻と見たもの・待ち始めより後の記録・書く呼び出しを3件まで出す。確かめられる待ちが無ければ付かない。
- `check_in`: 開いた作業のgoalの条件（open、または未確認）、止まっている理由、止めているopenの問い
- `find_answers`・`add_ask`: 問いと同じ話の待ち。対象を名指ししているか、`find_answers`と同じ規則で語が重なるもの。`add_ask`では止めた作業の待ちも足し、いま積んだ問い自身は除き、要らなくなったら下げる呼び出しを添える

**確かめ方の無い古い待ち**: 人か外の待ちの文・note・止まっている理由・問いにGitHubのPRのアドレスがあれば、マージか取り下げかを見るよう添える。アドレスの無い古い待ちは今までどおり。

**手元に届かない窓**: 起動器を通らないHTTPの接続には、外に開いたアドレスが無い対象に「この窓では確かめられない」と付け、手元の窓か人に回させる。

**後の記録の当て方**: 確かめ方のある条件の`later_records`（4.1b）は、文の語ではなく見る対象で当てる。PRは`リポジトリ/pull/番号`か`#番号`、ほかのアドレスはその字面を含む記録だけ。アドレスの無い対象は、対象の語を2つ以上（1つしか無ければ1つ）含み、うち1つが珍しい語の記録だけ。対象に触れない言い換えの報告は拾えない。

**決定の反映**: `add_decisions`のitemの`reflect`（`{target, done, activity_id?}`）は、「決定『…』の反映を確かめる」というClaudeの条件を、その作業（省略時は呼び出した窓が開いている作業）の未判定のgoalに1つ足す。created要素に`reflect_wait`（足したら`{added: true, condition_id_raw, goal_handle}`、足せるgoalが無ければ`{added: false, next: 書く呼び出し}`。決定は残る）が付く。`reflect`が無く、題か本文の同じ文に仕組みの名と外す・変える言い方があれば、応答トップレベルの`reflect_request`で足すよう求める（呼び出しの形は3件まで。語で見分けるので、勝手には足さない）。

### 4.1ab 記録がいつまで・どの版で通じるか（validity / validity_note / validity_request）

資材・決定・ログに持たせる欄。`add_material`の引数`validity`と、`add_logs`・`add_decisions`の`items[].validity`で書くときに付け、もう書いた記録には`set_validity`で付ける・直す・消す。

| キー | 値 |
|---|---|
| `as_of` | いつ時点の話か（`YYYY-MM-DD`） |
| `valid_until` | 終わりの日（`YYYY-MM-DD`。この日まで有効） |
| `versions` | 前提の版。`{道具の名前: 版}`で5つまで。CALMの版に`"current"`と書くと、いま動いているサーバーの版に置き換えて残す |
| `told_by` | 外の人の話を写したとき、誰・どこの話か（60字まで） |

知らないキー・日付でない値・`as_of`より前の`valid_until`は`VALIDATION_ERROR`（一括の道具ではitemエラー）で、記録も作らない。`set_validity`は渡さなかった欄を前のまま残し、`""`か`{}`を渡した欄を消す。取り下げた記録には`NOT_FOUND`。

**読むとき**（`validity_note`）: 次に当たる記録の行の先頭に1行を付ける。検索の順位は変えず、隠しもしない。
- 終わりの日を過ぎている
- 前提のCALMの版が、いま動いている版と違う。`1.12.0`のような番号どうしなら、書いた版の方が古いときだけ。前に動いていた版なら、いつまで動いていたかも出す。commitの番号のように新旧を比べられない版は更新のたびに変わるので、動かなくなって30日たつまでは⚠を付けず、版が違うことだけを出す
- 外の人の話で、どの版でのことか書かれていない（「今の版では未確認」）
- ほかの道具の版が書いてある。今の版と比べられないので、書いてあることを出すだけで、⚠は付けない

付くのは`get_material`・`get_by_ids`・`search`・`find_answers`・`check_in`（`context`の資材・決定・最新のログ、`anchor.pinned`、`catalog.logs`、`control.new_logs`）・`get_decisions`・`get_logs`・`get_timeline`・`pull_precedents`の行。`check_in`で本文を省いてスタブにした行にも残す。`get_material`と`get_by_ids`は、欄の値`validity`も返す。`get_map`と、書き込みに添える`related_records`には付かない。

**書いたとき**（`validity_request`）: 欄を付けずに書いた記録（`update_material`は`content`を直したとき）の文に、後で変わりそうな言い回しがあれば、当たった語と対象を並べて`set_validity`で付けるよう頼む。書き込みは断らない。
- どの種類でも: まだ来ていない日を指す「〜まで」（「〜までに」は仕事の締め切りなので除く）、「来週まで」「復旧するまで」など、「〜さんによると」など
- 資材だけ: 題の「手順」「やり方」など、本文の`1.2.3`の形の版、外の記事・issue・投稿などを指す`source`
- `told_by`があるのに`versions`が無い記録には、分かれば版を書くよう頼む

`update_material`で本文を直しても欄は前のまま残る。過ぎた日や古い版が残っていれば、応答の`validity_note`で欄も直すよう知らせる。記録だけの呼び出しには頼まない。

### 4.1ad 溜まった片付けを開いた窓に1件渡す（env.notices）

判定だけが残った作業や返事の無い人待ちは、見に行く担い手がいないと溜まり続ける。作業を開いた窓に1件ずつ渡し、その窓に片付けさせる。

- **出し方**: check_inの`env.notices`の「溜まった片付けを1件」の節に、対象の題と、片付ける道具の書き方を出す。自動クローズと自動の束ねの後に残ったものから選ぶ。サブエージェント・headless・記録だけの窓には出さない。`CALM_TIDY=0`で切る
- **渡すもの**: いま開いた作業とそのgoalは除く。自動の束のgoalも除く

| 種類 | 何か | 渡すまで |
|---|---|---|
| judge | 条件が全部終わり、判定だけが残った未判定のgoal | 7日進まない |
| confirm | 残りが人の条件か未確認の条件だけの未判定のgoal（ほかの人・外を待つもの、開いた問いに結ばれたものは除く） | 7日進まない |
| ask | 受け箱の開いた問い | `CALM_WAIT_RECHECK_DAYS`（既定30日、0で出さない）、最後に積まれてから返事が無い |
| stop | 人の手を待つと書かれ、開いた問いが無い作業 | 同じ日数、書かれたまま |
| conflict | `destabilizes`の辺が解消されず、両方の決定が有効な組 | 7日 |
| unsettled | 食い違いの警告に、相手の作業の窓が`conflict`と返したまま、決定も作業も残っているもの | 7日 |
| close | 自動クローズの日数を過ぎて進んでいないのに、条件に合わず閉じられなかった作業（pin・依存・返事待ちの問いがあるもの、`CALM_AUTOCLOSE_KEEP_DOMAINS`の領域は除く） | 自動クローズと同じ日数 |

- **選び方**: 最後に渡したのが一番古い種類から見て、種類の中では長く止まっているもの。同じものは7日、残すと決まったものと3回渡して動かないものは30日、もう一度渡さない。呼び出し元を特定できない接続には、まとめて1時間に1件まで
- **古い人待ち**: 大事なもの（問いの型が線を引けない型か、危なさが付いている。型の無い問いは窓が見て決める）だけ、人に「まだ要る・済んだ・やめる」で聞く。ほかは人に聞かずに取り下げる。人に出すのをオーケストレーターに固定した設定では、窓は聞かずに問いを積み直す。止めていた作業は棚上げにするが、`CALM_AUTOCLOSE_KEEP_DOMAINS`の領域の作業は棚上げにさせず、次にすることを書かせる
- **結果**: サーバーは渡した相手の状態を変えない。判定・取り下げ・更新などの道具の後と、次に渡す前に、相手の今の状態から読んで付ける。`done`（済んだ・決まった）・`shelved`（棚上げ）・`kept`（残すと決めた。理由の書き直し・積み直し・仕事の進み）・`unhandled`（7日動かない）。別の窓が片付けた分も入る
- **数**: `get_mechanism_status`の`tidy`。届いた数が渡した数、`used`が片付いた数、`outcomes`が結果ごとの件数（`waiting`は結果待ち）、`last_tidied_at`が最後に片付いた時刻（自動クローズを含む）

時刻で回る処理は無い。どの窓も作業を開かない日は進まない。

### 4.1n 問いを出すときの、人の前の答えとの照らし合わせ

人が前に答えたことをもう一度聞かないよう、hookが問いを人の前の答えと照らし、見つかれば1回だけ止めて答えを見せる（`src/services/past_answer_check_service.py`。止める口は`hooks/stop_hook.py`と`hooks/ask_recheck_hook.py`）。

- 見る所: 返事の終わりに、依頼の欄（無ければ問いかけで終わる最後の段落）の問いと、締めの2段落の「変えたければ言って」の型。質問の道具（`AskUserQuestion`）の直前に、渡された問い
- 照らす相手: 人が答えた（`decided_by="human"`）askの新しい方から500件。Claudeが選んだ答えは見ない。同じ問いへの答えが複数あれば一番新しいものだけを見て、それを書いた決定が置き換え済み・取り消し済みなら止めない
- 同じ問いとみなす条件: 問いの1行の語が2語以上重なり、短い方の7.5割・長い方の5割以上を占め、数字の組が同じこと。登録済みの別名は同じ語に数える。意味の近さは使わないので、言い方を大きく変えた問いは通り抜ける。入っている作業（この番で開いたものも含む）とdomainタグが重ならない答えは別の問いとみなす。作業に入っていないときは分野で分けられないので、答えに分野を添えて見せる
- 許しの問い（「〜てよいか」「〜しますか」のようにはい・いいえで答えるものと、マージ・削除・送信のような取り消しにくい行いのもの）: その都度の許しなので、前に許した答えでは止めない。断った・使えないと答えたときだけ止める
- 使わないもの: 効く範囲がこの窓に及ぶと言えない答え（4.1ae）、「このPR」「今回の変更」のように指す物が文から分からない問い、「〜してください」のような作業の頼み、「あとで決める」のように決めなかった答え
- 「変えたければ言って」の型: その段落が人の答えで決まったことを指すときだけ止める（前の問いの語の7.5割以上か、選んだ答えそのものと問いの語の半分以上が段落にある）。Claudeが自分で決めた細部に添えた一言では止めない
- 1回だけ: 見せた答えは会話ごとに覚え、どちらの口でも同じ答えでは二度止めない（compact・resumeでも残る）。別の問いだったときや状況が変わったときは、そのまま出し直せば通る。返事の終わりでは、続けて二度止めない決まりとも両立する。check-inの催促と重なれば1つにまとめる
- 依頼の欄の問いは、止める前に一度画面に出る。書き直した返事に依頼が無ければ、止めた依頼は受け箱に積まない
- 動かないとき: サブエージェント・記録役・リモート接続。hookの無い接続では、`add_ask`の応答の`answer_candidates`と`past_judgments`（4.1c）だけが同じ役をする。Codexでは返事の終わりの口だけが動く。照合に失敗したら止めない
- 止めた回数は`get_signals(kind="guard_block")`の`hook:stop:past_answer`と`hook:ask_recheck`で見る

**別名で広げる**: `search`の語の一致・`find_answers`・`past_judgments`とこの照合は、登録済みの別名で語を広げて引く（`src/services/alias_words.py`）。別名は、対象の名前と別名（`set_subject`の`aliases`。聞き違い・書き間違いもここに足す）と、同じ意味に寄せたタグ（`update_tag`の`canonical`）。登録の無い似た語へは広げない。`find_answers`は、ありふれた言い方（4.1bの基準）へは広げない。2文字の別名も、3文字以上の言い方が登録されていれば語の一致で引ける。

### 4.1v 食い違う決定の決着（conflict_check.result / conflict / conflict_text / rechecked_conflicts）

食い違うと返った決定の組（この警告の決定と、`against`の決定）を1組1行で持ち、決着するまで追う（`src/services/conflict_service.py`、`db-schema.md` §3.56）。結果の3通り・問いの1件化・照らし直しは道具の中で動くので、hookの無いつなぎ方でも同じに効く。

**相手探しの結果**（`add_decisions`の`created[].conflict_check`）: `result`は「いた」「いなかった」「照らせなかった」（埋め込みが作れない・探す途中で失敗した）。探し切れていないときは`later`にその理由が付く。相手を探せなかった決定と、近い作業が上限の3件より多く残った決定は覚えておき、次に`add_decisions`が呼ばれて埋め込みが作れた時に、古い順に3件まで照らし直す（1件につき5回・14日まで）。見つかれば応答に`rechecked_conflicts`（`[{decision, result, partners}]`）が付き、書いた窓（閉じていれば今の窓）と相手の作業に返事の欄を置く。外れが多くて1件に絞っているときは、残りを上限で切った分に数えない。

**誰が決着させるか**（`reply_warning`の`conflict`への返り値`conflict`）:
- 両方とも人が決めた決定（`ask.decided_by="human"`）: サーバーが受け箱へ問いを1件だけ積む（`ask: {ask_id, state: "filed"}`）。問いの説明には両方の決定と理由、それぞれの作業の事情を入れる。後から同じ組に返った返事は事情として足し（`state: "added"`）、前の返事を`earlier_replies`で返す。人がもう答えていれば積まずに答えを返す（`state: "answered"`）。積めなければ`state: "not_filed"`と理由
- 片方がClaudeの判断: Claudeの決定の側が直す。人には聞かない
- 両方ともClaudeの判断: 後から書いた側が直す。進む方向や本人の望みに関わる話だけ、窓が`add_ask`で1つ聞く
- だれが決めたかの印が無い決定がある: 人が決めたものかもしれないので、Claudeの判断とは扱わない。相手がClaudeの判断ならClaudeの側が直す。相手が人の決定なら印の無い側、両方とも印が無ければ後から書いた側の窓が理由を読み、Claudeが決めたと分かったときだけ直す。分からなければ無効にせず、`add_ask`で人に1つ聞く

問いは受け箱（`get_asks`・ask board・止めている作業の`check_in`）にだけ出す。別の窓の始まりに出す開いた問いの一覧（`handover`と`check_in`の未回答のask）からは除く。積んだ時刻と答えた時刻は`asks.first_seen_at`・`answered_at`に残る。

**置き換える**: `supersede`は`against`の決定へ置き換えの印（`supersedes`）を張る。別の判定に書き直せば、この返事で張った印を外す。その置き換えを答えとして閉じた問いがあれば組から外し、また食い違うと返れば積み直す。`against`に人が決めた印があるか、印が無いとき（人が決めたかもしれない）は、この警告の決定に人が決めた印が無ければ張れない（4.1tと同じ）。

**応答の先頭の行**（`conflict_text`とcontent。食い違いの返事待ちがあればその下）:
- 📌 後から書いた窓が「食い違う」か「置き換える」と返したら、先に書いた側の作業に入っている窓へ結果を1回だけ出す。返事は求めず、止まっている窓も起こさない。どの窓に出したかを残す
- ↪️ 直す側が直さないままターンを終えたら、次の呼び出しで1回促す（ターンの終わりが分からない窓には30分おき）。直す作業を止める問いを積んで人の答えを待っている間は出さない。両方とも人が決めた組では、問いが受け箱に無いときだけ、食い違うと返した窓に出す

**決着**: どちらかの決定が置き換えか取り下げになる、問いに答えが付く、直す側（いなければ食い違うと返した窓の全員）が別の判定に書き直す、のどれか。人の決定で置き換わったなら、開いた問いはその決定を答えとして閉じる。近い決定との関係の欄（4.1t）で置き換えたときも同じ。人が決めた印の無い決定で置き換わっただけなら問いは残す。取り下げと書き直しでは問いも取り下げる。問いに答えた決定を書いたのに両方の決定がまだ有効なら、`created[].conflict_leftover`で置き換えの印を頼む。

### 4.1w 止める知らせ（stop_notice / stop_quote / stop_scope）

人の発話で始まったターンで窓が`update_activity`で作業を止めると（completed以外の止める状態にした、completedにした、または止める言い回しの発言の後に説明を書き換えた）、サーバーは人の言葉を人の決定として残し、その作業を進めている窓と手伝い役へ待たずに届ける。応答の`stop_notice`に、届けた先か、届けられなかったことを1文で返す。

- 宛先: 止めた作業と、その下の終わっていない作業（goalの条件で結んだ子・孫）に入っている窓。台帳で閉じた後も動いている窓（同じマシンのClaude Codeのプロセスで確かめる）と、起動器が入れ替わってまだcheck_inしていない窓も含む。止めた窓自身がその作業に入っていて手伝い役（サブエージェント）が動いていれば、その手伝い役にも届く。その作業の下の作業に止めた窓自身が入っているときも同じ。止める言い回しの無い発言で作業をcompletedにしただけなら、下の作業と手伝い役は止めない。止める言い回しの後に説明だけを書き換えたときは、止めたのかが分からないので、止めた作業に入っている別の窓にだけ届け、下の作業と手伝い役には範囲が返ってから届ける。もう止めてある作業に同じ状態を書き直しただけでは、止めたと数えない
- 届け先が無い: 何も残さず、誰にも届いていないと`stop_notice`で言う。自分の作業を止めただけで下に進行中の作業も無ければ何も出さない
- 見え方: 書き換えの道具と読む道具の前で1回だけ拒否して見せる（`hooks/stop_notice_hook.py`）。書き換えずに終えようとした窓にはStop hookで、hookの無い窓にはCALMの次の応答の先頭で見せる。手伝い役には手伝い役ごとに1回見せ、親の窓に届けた印は付けない。親が知らせを読んだ後（自分で止めたなら、止めた後）に動き始めた手伝い役は止めない。動き始めはSubagentStart、終わりはSubagentStopで拾う
- 範囲: 知らせは発言の全文のまま届き、範囲が返るまで全部が止まる。止めた窓には、返るまで応答の先頭で範囲を求める。`update_activity(activity_id, stop_quote=<人の発言の一節そのまま>, stop_scope=<止める範囲の1文>)`で返すと、サーバーは一節が発言の控えにあるかを照らし（空白と改行は無視。無ければ`VALIDATION_ERROR`で何も変えない）、まだ読んでいない窓には一節と範囲だけを、もう読んだ窓には「範囲の外は続けてよい」を届ける。`stop_scope`の決まった値は`全部`・`取り下げ`（人は止めていなかった。知らせと決定を取り消し、読んだ窓に続けてよいと知らせる。`stop_quote`は要らない）・`再開`。止める呼び出しと同時に渡してもよい。`stop_*`だけの呼び出しでは作業の行を変えない。前に返した範囲を別の範囲や`全部`に変えると、前の範囲を読んだ窓と手伝い役に、止める指示としてもう一度（1回だけ拒否して）見せる。返せるのは知らせを出してから7日まで
- 返事: 受けた窓は`reply_warning`で済んだ所とまだの所を返す。止めた窓には、次の道具の前・ターンの終わり際・人の次の発話・CALMの次の応答のうち最初の1回で見せる
- 再開: 止めた窓が、人の後の発話で作業を止める状態からin_progressに戻す（`update_activity`か`check_in`。`check_in`の応答にも`stop_notice`が付く）か`stop_scope="再開"`を渡すと、読んだ窓に同じ道で届く。一部だけ止めて進行中のままの作業にin_progressと書いても再開とは数えず、`stop_scope="再開"`の渡し方を返す。止めたのと同じ発話のターンで戻しても再開とは数えない。止まったまま待っている窓は再開では起こさず、次に動くか人が話しかけたときに届く
- 人の発言の控えが無い窓（リモート接続）が止めたとき: 人の指示かが分からないので届けず、`stop_notice`で一節と範囲を求める。返ってきた一節は控えと照らせないので「遠隔の窓が伝えた人の言葉」と印を付けて届ける。再開も`stop_scope="再開"`で返す。窓を見分けられない接続には、相手の返事は届かない（決定と相手の作業を読んで確かめる）
- 届かない所: 作業に入っていない窓。Codexの手伝い役（入力から見分けられない）

### 4.1y 受け箱に入らなかった問い（lost_ask）

`add_ask`が断られた問いと、人待ちにしただけで問いを積んでいない作業を、サーバーが控え（`lost_asks`、`db-schema.md` §3.58）に残し、応答の先頭（最初のキー`lost_ask`とcontentの先頭）で返す。すべてサーバーの応答に載るので、hookの無い接続でも動く。

**控えるとき**
- `add_ask`が断られたとき。必須の引数が無い・型が違うなど、ツールに届く前に断られた分も含む。問いの文が空なら控えない。`id`の付いた失敗（問いは作成済み）も控えない。同じ問いが続けて断られても控えは1件
- `update_activity`か`add_activity`で、作業を人待ちにした（`stop_holder="human"`、または題の頭に`[返事待ち]`などの印を書いた）のに、その作業を止めるopenのaskも、openの人の条件も無いとき

**返すとき**

| 応答 | 中身 |
|---|---|
| 断った応答 | 控えの番号と、通る直し方。下げたばかりの同じ問いなら、残りの待ち時間と、開き直す`resolve_ask(action="reopen")`。字数の超過・`blocks`・`domain:`タグ・`ask_type`・`choices`などは、渡した引数と今のDBから決めた直し方 |
| 人待ちにした応答 | `add_ask`で積むか、goalの人の条件にするか、待ちを消すかの促し |
| 同じ窓の次の応答 | まだ片づいていなければ一度だけ。待ち時間のある断りは、時間が過ぎた後にもう一度だけ |
| 作業を開いた応答（`check_in`・`add_activity`） | 断られた問いの中身を、背景も含めてそのまま。別の窓にも出す。同じ窓が60分以内に開き直したときは重ねない。人待ちだけの作業は`control.unrecorded_wait`（2.18）が知らせるので出さない |

- どの作業の問いか分からない控え（`blocks`が無く、窓が開いている作業も分からない）は、次に何かの作業を開いた窓に3回まで出す。サブエージェントと無人実行には出さない
- 窓を見分けられない接続では、直近30分に同じ種類の接続で断られた問いを「さっきの」とみなして一度だけ返す
- 1つの応答に3件まで。足すと応答全体が`CALM_CHECKIN_HARD_MAX_CHARS`を超えるときは背景を頭だけにし、それでも収まらなければ次に回す
- 記録だけの呼び出しでは控えず、出さない。サブエージェントには自分の分だけを返す

**片づくとき**: 控えは読むたびに受け箱と突き合わせて閉じる。どの経路で積んでもよい。
- `recorded`: 同じ問いが積まれた・開き直された・答えられた。言い回しを直した問いは、同じ窓か同じ作業のもので、2字の並びと語がどちらも短い方の半分以上重なり、番号が食い違わなければ同じとみなす。人待ちは、その作業を止めるaskか人の条件ができたとき
- `cleared`: 人待ちの印や止まっている理由が消えた・作業を閉じた
- `dropped`: `resolve_ask(ask_id=<控えの番号>, action="discard")`で捨てた（応答に捨てた問いの頭が付く）
- `expired`: 最後に気づいてから14日たっても片づかない

**数**: `get_asks(include_stats=True)`の`stats.not_in_inbox`と`GET /api/asks`の`not_in_inbox`に`{open, found_30d, recorded_later_30d}`（いま残っている数・直近30日に気づいた数・そのうち後から積まれた数）を返す。askボードは`open`を見出しに出す。気づけるのは上の2つの場面だけで、状態を変えずに会話で聞いただけの問いは数に入らない。このため、実際にこぼれた数はこれ以上になる。

### 4.1aa 調べた結果の見た元と確かめ方（research_evidence / evidence_age）

調べものの要点を途中で残させ、残した結果を次の窓が信じるか調べ直すか決められるようにする（`src/services/research_service.py`。行の書式は`docs/precedent-format.md` 3節）。

- **途中の促し**: 手元のClaude Codeで、記録を残さずに`WebSearch`・`WebFetch`が5回続くと、次の呼び出しの前に`hooks/research_nudge_hook.py`が要点を残すよう促す。1続きの調べものにつき1回で、呼び出しは止めない。`add_material`・`add_logs`・`add_decisions`・本文を変える`update_material`のどれかが済むと数え直し、最後の呼び出しから60分空いても数え直す。サブエージェントの呼び出しは数えない
- **結果の欄（`research_evidence`）**: 調べた結果の資料に、結論ごとの見た元・試したか記事の主張か・見た日が欠けていれば、書いた応答の先頭で欠けている物を尋ねる。資料は保存済みで、書き込みは取り消さない。尋ねるのは次のときの1回だけで、書き足しの`update_material`では尋ね直さない
  - `add_material`の`source`が外の資料（リポジトリのPR・コミット・ファイル以外のURL、Web検索、記事、公式ドキュメントなど）を指すとき。どのつなぎ方でも働く
  - 手元のClaude Codeで、記録を残さずに5回以上調べた後の最初の`add_material`・`update_material`のとき
  - 記録だけをする窓（記録役）には尋ねない
- **古さ（`evidence_age`）**: 日付のある検証の行を持つ資料に、`search`・`check_in`（つながった資料とpinされた資料）・`get_material`・`get_by_ids`が1行で添える。例:「いちばん古い見た日 2026-10-01（89日前）。確かめ直す日 2026-12-01を28日過ぎた。試した1件・記事の主張2件」。確かめ直す日を過ぎても資料の扱いは変えない
- **hookの無い接続とCodex**: 途中の促しは届かない。結果の欄（`source`で見分ける分）と古さはサーバーが返すので届く
- **数え方**: `get_mechanism_status`の`research-saves`。`delivered`が促した回、`used`が促した後、続きの調べものの間か終わって60分以内に記録が残った回

### 4.2 取り消し済みエンティティの扱い
`retract` で論理削除されたdecision/logは、`search` / `get_logs` / `get_decisions` でデフォルト除外される。`include_retracted=true` で明示的に含められる。

decision/log/materialを`retract`すると、その記録に束縛して済みにしていた人の条件（未判定のgoalのもの）を同じ書き込みでopenに戻し、束縛を外して、noteの1行目に開き直した理由と記録の題を足す。応答の`reopened_conditions`（各`{condition_id_raw, statement, goal_handle}`）と`reopened_hint`で返し、その作業の`check_in`では`control.reopened_waits`（2.18）に出る。`undo=true`では、その印が残ったまま触られていない条件を元の束縛で済みに戻し、`restored_conditions`で返す。人以外の条件は開き直さず、従来どおり読み出し時に崩れとする。判定済みのgoalは触らない。

### 4.2b 読み出し応答で省くキー
読み手が値を使わないキーは応答に含めない。
- `search`: 各結果の`score`は小数3桁に丸める。`score`と同値の`final_score`は返さない（サービス層の結果には残り、telemetryと聞き返し検出が読む）。`snippet`はtitleと重なる頭を除いた本文の先頭200字で、titleの無いdecisionでは空になる（titleが本文そのもののため）
- `get_timeline`: `replaces`/`replaced_by`（各`{type, id_raw}`）は置き換えの関係があるdecisionにだけ付く
- `get_asks`: 値がnullの項目はキーごと省く（2.35節）
- 引用の関係（`citations_out`/`citations_in`）: 「flavor共通引数」節
- `get_by_ids`/`get_material`のmaterialには、本文の書き方の案内（`hint`）を付けない（書き方は`add_material`/`update_material`の引数説明にある）

### 4.3 上限値
- 一括追加系（`add_logs` / `add_decisions`）: 最大10件
- `get_by_ids`: 最大20件
- `get_logs` / `get_decisions`: limit最大30（1未満は`INVALID_PARAMETER`）
- `get_decisions(tags=)`: topicをまたいで、指定したタグを全部持つdecisionをid順に返す。タグはdecision自身のものと所属topicから継承したものを合わせて数え、別名は正規のタグに読み替える。棚卸しのように漏れなく見たいときは、`truncated`がtrueの間、最後の`id_raw`に1を足した`start_id`でめくる（`total_count`はどのページでも同じ）。`entity_type`・`entity_id`と一緒に渡すとその中を絞る。無いタグを含めば0件、対象もタグも渡さない・対象の片方だけなら`VALIDATION_ERROR`、`tags`が空配列なら`TAGS_REQUIRED`。対象が`activity`のときだけidの新しい順なので、めくるときは最後の`id_raw`から1を引く
- `search`: limit最大50
- `get_timeline`: limit最大100
- `get_map`: max_depth上限10。取り消し済みのdecision/log/materialは返さず、経由にも使わず、topicの`materials_count`にも数えない
- `get_timeline`: カーソルの`before`は'T'区切りやタイムゾーン付きのISO 8601も受け、UTCに直して比べる
- `get_signals`: limit最大100
- 読み取り系（`get_topics` / `get_logs` / `get_decisions` / `get_activities` / `pull_precedents`）の応答に添える`tag_notes`: 合計6,000字（`CALM_CHECKIN_TAG_NOTES_CAP_CHARS`、check_inの`env.tag_notes`と同じ天井）。超えると大きいnotesから順に、天井超過を示す1行ポインタへ縮める。読み取り系は配信済みの印を読み書きしないので、畳んだタグの扱いはcheck_inと違い印に影響しない

---

### 4.1r 問いの型ごとの、聞く・聞かないの線（ask_line）

人に聞くか、聞かずにおすすめで進めるかの線を、問いの型ごとに人の答え方の跡から引く（`src/services/ask_lines.py`）。決まりの文章を読まない窓・hookの無い接続・ほかのハーネスでも同じ線が効くよう、判定は`add_ask`の中で行う。

**型**（`ask_type`。`kind="ask"`の`add_ask`で必須、`kind="meta"`では渡せない）:

| 値 | 型 | 答え方が揃えば聞かずに進めるか |
|---|---|---|
| `merge` | マージ | する |
| `cleanup` | 片付け | する |
| `proceed` | 着手・続行 | する |
| `naming` | 命名・言い回し | する |
| `design_detail` | 設計の細部 | する |
| `design_core` | 設計の根っこ | しない（いつも聞く） |
| `taste` | 好み・見た目 | しない（いつも聞く） |
| `outside` | 外部・お金・私生活 | しない（いつも聞く） |
| `fact` | 事実の確認 | しない（自分で調べるよう`ask_line.why`で返す） |

型は問いを積むClaudeが選ぶ。サーバーは問いの文から型を推し量らない。hookが自動で積む問い（不在時の自動ask）・型ができる前の問い・`add_decisions`の`ask`で作るその場の問いには型が無く、必ず人に聞き、数えもしない。

**聞かずに進める条件**（全部を満たすときだけ。1つでも欠ければ受け箱へ積む）:
- 型の線: その型で答え方が残った直近5件に「覆した」も、読み取れない人の返事（おすすめの付いた問いへの「やめて」「もう少し考える」など、答え方の残らないもの）も無く、「任せた」「聞かなくてよかった」が合わせて2件以上あり、一番新しい1件が60日以内。おすすめどおりの答えが続いただけでは入らない
- 1件ごと: `recommended`があり、`risks=[]`（戻せない`irreversible`・外への連絡や個人情報の送信`external`・費用がかかる`cost`のどれも当てはまらないと書いてある）。`risks`を省いたときと、どれか1つでも当てはまるときは受け箱へ積む
- すでに人が待たれていない: `condition_ids`を渡した、同じ問いがopenで積まれている、同じ文の人の条件が止める作業のgoalで開いている、同じ問いに人が前に別の答えを出した（見送りで閉じた問いへの答えと、聞かずに進めて人に直された問いを含む）、のどれかなら受け箱へ積む

判定は保存せず、呼ばれるたびに数える。

**聞かずに進めた問い**: `status: "answered"`・`next_step`付きで返す。行は回答済み（`chosen`はおすすめ、`decided_by="claude"`、回答本文は「聞かずにおすすめで進めた: …」）で、`settled_by_line`の印が付く。goalの人の条件は足さず、通知もしない。`add_decisions`の`answers_asks`で決定に残すまでは振り分け待ちとして`check_in`に出る。決定に残さず見送る（dismiss）ことはできない（人があとで直す先が無くなるため。受け箱からの人の操作は通す）。

**応答**: `add_ask`は`ask_line: {ask_type, ask_human, why}`を返す。`find_answers(question, ask_type=...)`も同じ形で予告を返す（1件ごとの条件はまだ分からないので、型の線だけを見る）。`get_asks(include_stats=True)`の`stats.by_type`は、型ごとに`{asks, settled_without_asking, signals: {答え方: 件数}, ask_human}`を返す。

**答え方**（`answer_signal`。型のある受け箱の問いに、答えが書かれる場所で残す）:

| 値 | 答え方 | 残すとき |
|---|---|---|
| `entrusted` | 任せた | 人の言葉が「任せる」「おすすめで」「どっちでもいい」など |
| `as_recommended` | おすすめどおり | 人が選んだ答えがおすすめと一致した、または人の言葉が「おすすめどおり」 |
| `already_done` | 本人が先に済ませた | 取り下げの理由が、本人がもう済ませたと書いている |
| `needless` | 聞かなくてよかった | 人の言葉が「聞かなくていい」「勝手にやって」「聞く前に調べて」など |
| `overrode` | 覆した | 選択肢のある問いで人がおすすめと違う答えを選んだ、または聞かずに進めた決定を人が直した |

- 残す場所: 受け箱（`/api/asks/{id}/answer`）、`resolve_ask`のanswerとwithdraw、`add_decisions`の`answers_asks`・`resolves`と`ask`
- 人の言葉として読むのは、人が選んだ（`decided_by="human"`）ときの回答本文と、`add_decisions`の`ask.answer`だけ。Claudeが選んだ・誰が選んだか分からない答えは、`ask.answer`に人の言葉が無ければ数えない
- 人の言葉は決まった言い回しとの一致で読む。40字を超える返事と、「ただし」「〜以外」のような条件の付いた返事は、任せたとも聞かなくてよいとも読まない。「〜に任せる」は相手がClaudeと分かるときだけ任せたと読み、選択肢の文と同じ答えは選択だけを見る
- 読み取れない返事は答え方として残さないが、直近5件の枠には入り、そこにあるうちは人に聞く。`add_decisions`の`ask`に`chosen`を書けば、選んだ答えから答え方が残る
- 「覆した」は、後から決定に書き写しても消えない
- 選択肢の無い問いは、おすすめと答えがどちらも自由文なので、言い回しの違いを「覆した」と数えない
- 見送り、ほかの理由の取り下げ、型の無い問い、メタaskは数えない

**聞く側への戻り方**: 聞かずに進めた決定を、人が決めた決定（`ask.decided_by="human"`）が`supersedes`で置き換える（間に別の置き換えを挟んでも、`add_relation`で後から張ってもよい）と、元の問いが「覆した」になり、その型は直近5件からそれが外れるまで人に聞く。`add_decisions`のcreated要素に`asking_again`（聞く側に戻った型）が付く。まだ決定に残していない問いに、人がおすすめと違う答えを出したときも同じ。人がおすすめと違う答えを選んだだけでも、同じく「覆した」が残って戻る。

**hookの無い接続**: 判定・記録とも、ツールの中で済む。hookには頼らない。

**制約**:
- 型と`risks`は積むClaudeの申告で、サーバーは中身が合っているかを確かめない
- 人が会話で直しても、`supersedes`と`ask.decided_by="human"`の付いた決定に残さなければ、聞く側に戻らない
- 型ができる前の問いには答え方が残っていないので、どの型も最初は人に聞く

### 4.1x 問いの宛先と読める形（add_askのto・decide・effects・reason・same_as）

人の受け箱に、ほかのClaude宛ての問いや、番号だけで何の話か分からない問いを積まないための確かめ（`src/services/ask_shape.py`）。`add_ask`ツールが呼ばれたときにサーバーの中で行うので、hookの無い接続でもほかのハーネスでも同じに効く。`kind="meta"`のメタaskは宛先がClaudeのときだけ断り、ほかは確かめない。

**断るもの**（`VALIDATION_ERROR`。何も書かない。足りない所は1回で全部返す）:

| 欄 | 断るとき |
|---|---|
| `to` | `"human"`でない。`"claude"`なら、直接送るか掲示板に問いを置く手順を返す |
| `decide` | 空、100字を超える、番号・「この」・「マージしてよいか」のような言い回しだけで中身の言葉が無い（「鍵を消してよいか」のように短くても、言葉があれば通す） |
| `question` | 空、500字を超える |
| `choices` | 無い（`ask_type`が`fact`・`outside`なら省ける。空の配列は渡していないとみなす）、1件だけ、5件以上、空のもの・同じもの・100字を超えるものがある |
| `effects` | `choices`と件数が合わない、空のものがある、80字を超える |
| `recommended`・`reason` | 空（`choices`を省いた`fact`・`outside`なら省ける）、`recommended`が`choices`のどれとも違う、`reason`が200字を超える |
| `question`・`context` | `ask_type="taste"`で、どちらにも絵や見本へのリンク（URLか画像・HTML・PDFのファイル名）が無い。見た目ではない好みなら`design_core`か`outside`にするよう返す |
| 問いの全部の欄（`context`を除く） | CALMの記録の番号（「決定12」「ask 12」など）、PRやissueの話ではない`#12`（「ログ500MB」「決定2026-12-29」のような量・日付は数えない）、内輪の呼び名（担い手・相談役・orch・bg）。言い換えも返す |

**問いの文**: 残す`question`はサーバーが組む。1行目が`作業：「<blocksの作業の題>」`、2行目が`決めてほしいこと：<decide>`で、`question`の文、選択肢（`- <choice> — <effect>`）、おすすめと理由が続く。通知が頭だけを出しても、何の作業の何を決めるのかが読める。同じ問いかを比べる指紋は`decide`と`question`の文だけから作る（作業の題や選択肢が変わっても同じ問いとみなす）。

**近い開いた問い**: 答え待ちの問いのうち、「決めてほしいこと」の行の語の7.5割以上が今回の文に入っているものと、文の埋め込みのコサイン距離が0.15以下のものを近いとみなし、積まずに`error.near_open_asks`（`[{id_raw, question, work}]`、近い順に3件まで）を返す。どちらの行にも番号があって1つも重ならなければ、別の問いとする。
- 同じことを聞いているなら`same_as=<そのid>`: その問いの文・選択肢・おすすめ・背景・型を今回のものに替え、`blocks`と要求元を足す（応答は`deduped: true`）。替える直前に答えが出ていれば、替えずに答えの読み方を返す。結んだ条件のうち`add_ask`が足したものの文も替える。不在時の自動askだったなら自動の印を外す
- どれとも違うなら`same_as=0`: 新しい問いとして積む
- `decide`と`question`がまったく同じ問いは、聞き返さずに合流する
- 文の埋め込みは、積む前なのでサーバーが応答しているときだけ5秒まで待つ。使えなければ語の重なりだけで見る。探すのに失敗したら、近い問いは無いものとして積む

**確かめない経路**: 不在時の自動ask（`hooks/absent_ask_hook.py`）は会話の末尾から機械で切り出すので、欠けがあっても断らずに積む。宛先は今までどおり`宛先:`の行で見分ける。

**見分けられないもの**: 1つの問いに決めることを2つ詰めたもの、外の人の文をそのまま写したもの。

### 4.1ac 起動器を通らない窓が作業を開いた応答の節（remote_window）

リモート接続などの起動器を通らない窓ではCALMのhookが動かず、人に「前に言った」と返されても合図が出ず、躓きの教訓も届かない。そこで`check_in`と`add_activity(check_in=True)`の`control`の先頭に`remote_window`を置く。接続を覚えておけないので、開くたびに付く。起動器を通る窓（Claude Code・Codex。`CALM_URL`でリモートのサーバーにつなぐ窓も含む）には付かない。

- `when_told_again`: 人に「前に言った」と返されたら二度聞きを1件残す、という1行。`report_signal`の形には開いた作業の番号を入れてあるので、そのまま積めば次に同じ作業を開いた窓の`breaches`と`repeat_questions`に出る
- `lessons`: `{note, items: [{name, body, ref?}]}`。作業の題と説明に意味の近い教訓を、近い順に2件まで。近さの下限は無く、当てはまるかは受け取ったAIが決める。教訓の配達が切ってある（`feedback_switch`）・教訓が無い・埋め込みをすぐに作れない（埋め込みサーバーの起動は待たず、裏で始める）・足すと応答が実用上限を超えるときは付かない（`when_told_again`は残る）

添えた回数は`feedback_entries.attached_count`に足し、hookの配達（`delivered_count`）には混ぜない。

起動器を通らない接続から積まれた破れ（`precedent_miss`・`custom:silent_decision`・`custom:human_found_conflict`）には、サーバーが`context.without_launcher`の印を付ける（渡された値は使わない）。手元の窓も同じ件を積めば外す。`get_signals(include_stats=True)`の`stats.breaches`は、直近30日の件数を種類ごとに`{days, by_kind: {種類: {local, remote_at_least}}, note}`で返す（1件も無ければキーごと無い）。AIが申し出なかった分は分からないので、`remote_at_least`は下限。

### 4.1af 接続が切れて返事の無かった記録（resent_writes / already_recorded）

サーバーの入れ替えなどで書き込みの途中に接続が切れると、Claudeには失敗に見えるが、記録は入っていることも抜けていることもある。手元の起動器（`src/launcher.py`）が中身を預かり、つながり直したら送り直す。

- **預かる道具**: `add_logs`・`add_decisions`・`add_material`・`add_topic`・`add_activity`・`add_ask`・`add_habit`・`add_feedback_note`。書き換える道具（`update_*`など）は、送り直すまでに入った新しい変更を古い中身で上書きしうるので預からない
- **預かったとき**: 呼び出しはエラーのまま返り、文面で「手元に預かったので書き直さなくてよい」と伝える。作った記録の番号がすぐ要るときは、同じ中身でもう一度呼べば番号が返る
- **二重に書かない**: 起動器は書き込みごとに番号を付け、送り直しでも同じ番号を使う。サーバーは番号の控え（`write_receipts`）を記録と一緒に残し、控えのある番号では書かずに前の記録を返す。預かった中身と同じ中身を30分以内にやり直した呼び出しも同じ番号になり、もう入っていれば応答は`already_recorded: [{type, id}]`と`message`になる。言い回しを変えて書き直した物は別の記録になる
- **まとめ書きの一部だけが入っていたとき**: `add_logs`・`add_decisions`の`items`のうち検査で落ちた分は控えに無い。`items`より控えが少なければ「N件のうちM件だけが入っている」と伝える（落ちた理由は、受け取れなかった応答にしか無い）
- **やり直しが途中で失敗したとき**: 取り消されたか、`isError`か`DATABASE_ERROR`で終わったやり直しでは預かりを消さず、また送り直す
- **知らせ**: その窓の次の応答の先頭に`resent_writes`の1行で、送り直した件数（うち既に入っていた件数と記録の番号）、預かっている件数、入らなかった件数と理由を1回だけ出す。食い違いの警告があればその下に置く。応答が`CALM_CHECKIN_HARD_MAX_CHARS`を超えるときは次の応答に回す
- **置き場**: DBと同じ階層の`held-writes/`に1件1ファイル。中身が入るので、ディレクトリは本人だけが開ける0700、ファイルは0600にする。本人のものでないディレクトリやリンクなら預からない。送れたら消す。検査で落ちた物と、一時的なエラーが5回続いた物は`held-writes/rejected/`へ移して場所を知らせ、30日で消す
- **窓が閉じたとき**: 預かりは残り、同じDBにつなぐ別の窓の起動器が、書いた窓のプロセスがもう無いことを確かめて送る。すでに入っていただけの物は知らせない
- **サーバーが止まったまま**: 間を空けて送り直し、4回届かなければ起動器がサーバーを起こす
- **送り直しにも同じ検査がかかる**: 人の決定の`ask.scope`と人の言葉（`ask.answer`）、問いの宛先と形などが欠けていれば、書かずに断られた理由を知らせる。`add_logs`・`add_decisions`のitemが落ちた理由がDBの混雑なら`DATABASE_ERROR`、中身なら`ITEM_ERROR`で、送り直すのは前者だけ。断られた`add_ask`は`lost_ask`（4.1y）には控えず、この知らせと`rejected/`だけに残す
- **「この作業」**: `ask.scope="activity"`と`activity_id`の無い`reflect`は、窓が開いている作業から決まる。書いた後に窓が別の作業へ移っていたら、違う作業に付けないよう断り、作業の番号で書き直すよう知らせる
- **片づけ**: 送り直して入った記録でも、まだ記録の無い書き換え（書いた時刻まで）・続いていた調べもの・渡した片付けを閉じる。応答にしか出ない頼み（調べた結果の見た元、期限や版の欄など）は出ない
- 送り直した記録の作成時刻は、送り直した時刻になる。`add_activity`は作るだけで、作業には入らない（知らせに`check_in`の案内を付ける）
- 起動器を通らない接続（コネクタなど）と、リモートサーバーへつなぐ起動器には効かない

## 5. 既知の課題

5次元統合レポートT4節および周辺資料から抽出した、v0時点で残置されている設計課題を列挙する。各項目は本仕様書を凍結せず議論を続けるための論点として置く。

1. **docstring内の判断ロジック残置**: 各ツールのdocstringが「いつ呼ぶか」「いつ呼ばないか」の判断基準を含んでおり、スキルレイヤとの責務境界が曖昧。仕様（What）と運用（When/How）が混在している。
2. **entity_type が文字列フリー**: `topic` / `activity` / `material` / `decision` / `log` の5値は型としてLiteralやEnumで縛られておらず、ツール間で許容値の差（`add_relation` は全5種、`get_logs` は2種のみ等）が散在している。
3. **Read系ツール選択基準の不在**: `search` / `get_by_ids` / `get_map` / `get_timeline` / `check_in` の使い分け方針が一元化されていない。エージェントが最適なツールを選びにくい。
4. **2段階リード（search → get_by_ids → get_material）の冗長性**: 〔解消済〕`get_by_ids`の`material`レスポンスに`content`/`source`を同梱したため、`search → get_by_ids` の2ステップで全文取得が完結する。`get_material`はmaterial_id単発取得用として残存。
5. **`propagate_to` の二重記録経路**: `add_decisions(propagate_to=...)` で habit / tag_note を派生生成できるが、直接 `add_habit` や `update_tag(notes=)` を呼ぶ経路と並存している。どちらを使うべきかが明確でない。
6. **`related_decisions` の embedding 依存**: embedding サーバー未起動時は空配列を返すが、それを呼び出し側が判別する手段がレスポンスにない。
7. **タグnamespaceのリテラル化**: `domain:` / `intent:` / 素タグの3区分は文字列パースに依存しており、型安全ではない。
8. **status="active" のエイリアス挙動**: pending+in_progress を返すが、snoozed/shelvedは含まない。明示しないと誤解の温床になる。
9. **`include_retracted` がツール間で揃っていない**: `search` / `get_logs` / `get_decisions` にはあるが、`get_timeline` には無い。

---

## flavor共通引数

`get_topics` / `get_logs` / `get_decisions` / `pull_precedents` / `search` / `get_by_ids` / `get_activities` / `get_material` / `check_in` / `get_timeline` の10ツールに共通する `flavor: "raw" | "internal" | "readable"` 引数（既定値 `internal`）。本文中の `{{cite:X#NNN}}` citationテンプレートと、削除・取り消し済みエンティティへの参照の表示形式を切り替える。正確な変換ロジックは `src/services/citation_renderer.py` のモジュールdocstringを一次情報とする。

| flavor | citationテンプレートの展開 | 削除/取り消し済み参照 | 想定用途 |
| --- | --- | --- | --- |
| `raw` | 無加工（テンプレのまま） | 無加工 | 生データが必要な特殊用途（再エクスポート等） |
| `internal`（既定） | `<title> (X#NNN)` 形式。IDを保持 | `[deleted X#NNN]` / `[retracted X#NNN]` | エージェントが結果を保持し、以降のtool呼び出しにIDで追跡させたい場合 |
| `readable` | `<title>` 形式。IDなし | `[deleted item]` / `[retracted item]` | 人間への最終出力（CALM内部識別子を露出させたくない場合） |

これらのツールが返すエンティティには、引用の関係があるときだけ`citations_out`（本文が引用している記録）と`citations_in`（この記録を引用している記録）が付く。どちらも無いエンティティには両方のキーが無い。

選定基準: ユーザーに提示する最終出力なら`readable`、エージェントが内部処理を続けるなら`internal`、生データのままの特殊用途のみ`raw`。コードブロック内やエスケープ済み（`\{{cite:...}}`）のテンプレートはどのflavorでも展開されない。コードブロックは、開いた柵と同じ文字（```` ``` ```` か `~~~`）で同じ長さ以上の柵の行でだけ閉じる。

`<title>` は引かれた記録の題で、題の無いdecision/logは本文の先頭（decision 80字・log 30字）を代わりにする。その本文に引用があれば、引かれた側の題に置き換えてから切る（置き換えは1段だけ）。一覧で題や説明を切り詰めるとき（題の無いdecision/logの表示題、`get_topics`の説明）は、テンプレートの途中では切らずその手前で切る。題を省いて作ったlogの自動の題も、本文と同じく生の`X#NNN`を引用に変換する。題そのものに引用がある記録（資材の題、logの自動の題）を引くときも、題の中の引用を同じく1段だけ置き換える。`search`は結果の題に引用があれば、snippetと同じflavorで展開する。internalの出力`[retracted X#NNN]`を本文に書き戻しても、`[deleted X#NNN]`と同じく中のIDは変換しない。

---

## 補足

- 本書（Markdown、人間向け）の更新は手動である。機械可読版の `docs/spec/openapi.yaml` は `scripts/generate_openapi.py` が `mcp.list_tools()` から自動生成し、CIで乖離を検出する（`.github/workflows/test.yml` の `doc-gen-drift` ジョブ）。
