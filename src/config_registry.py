"""calmが読む環境変数の台帳。

名前・既定値・説明・種類を1か所に集約する。get_config がこの台帳と現在値を返し、
env-config スキルが利用者の調整対象（kind="user"）だけを見せる。README・man・
docs/setup.md の環境変数表はここを正として揃える。

kind:
  user       利用者が調整する値。env-configスキルの対象
  internal   内部の調整用・配備用の値。利用者は通常触らない
  emergency  不具合時に機能を止めるための緊急スイッチ
  session    セッションごとにプロセスが立てる値。settings.jsonに書くと全セッションに効いて困る
  beta       ベータ機能のフラグ。機能ごとのon/offはsrc/beta.pyとdocs/setup.mdの「ベータ機能」節
  ci         CI専用
"""
from __future__ import annotations

from typing import NamedTuple

from src.env_compat import env_get

KINDS = ("user", "internal", "emergency", "session", "beta", "ci")


class EnvVar(NamedTuple):
    name: str
    default: str | None  # 表示用。None は既定値なし（未設定が既定）
    description: str
    kind: str


ENV_VARS: tuple[EnvVar, ...] = (
    # --- user ---
    EnvVar("CALM_DB_PATH", "~/.claude/.claude-code-memory/discussion.db", "データベースファイルのパス", "user"),
    EnvVar("CALM_ABSENT_ASK_MINUTES", "10", "応答の最後に依頼欄を書いたまま人の返事がこの分数無ければ、依頼欄をaskにする。0で無効。ベータ機能 absent-ask を有効にしたときだけ効く", "user"),
    EnvVar("CALM_ASK_RECEIVER", "auto", "人に回すaskを誰が人に見せるか。auto=オーケストレーター（Duetのメインのチャット、/orchのセッション）がいればそこ、いなければ受け箱（askボード）。orchestrator=オーケストレーターだけが出し、check_inで届く一覧は件数だけにする。inbox=受け箱だけが出し、オーケストレーターは件数だけ伝える。CALMサーバーが読むため、変更はサーバーの再起動後に効く", "user"),
    EnvVar("CALM_ASK_SHOW_LIMIT", "3", "オーケストレーターとcheck_inで届く一覧が一度に人に見せるaskの件数（作業を止めているもの・何度も積まれたものから）。残りは件数だけ。askボードは全件を並べる。0〜10", "user"),
    EnvVar("CALM_HEARTBEAT_TIMEOUT", "20", "ホットアクティビティ判定の閾値（分）", "user"),
    EnvVar("CALM_GOAL_RECHECK_HOURS", "6", "goalの担い手がhuman/externalのopen条件を「要確認」とみなすまでの時間（時間）", "user"),
    EnvVar("CALM_IDLE_SWEEP_MINUTES", "30", "人の発話が途絶えてこの分数経ったら、セッションを起こしてsync-memory（最小形・無言）で取りこぼしを掃かせる。記録だけして文章は出さない。同じ発話には1回だけ。記録役が付いているセッションでは、記録役が書いた分は書き直さず、記録役が退避した決定事項の候補を閉じさせる。Claudeのサブスクリプションではメインの会話のキャッシュが1時間持つため、50分くらいまでなら起こしたときの読み直しがキャッシュから安く済む（起こすのは指定より少し遅れる。APIキー利用では5分で切れるので、値によらず読み直しは同じ費用。キャッシュの持ちはClaude Code側の仕様で変わりうる）。0で無効。ベータ機能 idle-sweep を有効にしたときだけ効く", "user"),
    EnvVar("CALM_ONEOFF_AUTOCLOSE_DAYS", "14", "一回きりの相談・調査（intentがdiscuss・investigate・research・相談だけのin_progressアクティビティ）を、動きの無い日数がこの値に達したら自動で閉じる。0で無効", "user"),
    EnvVar("CALM_STALE_AUTOCLOSE_DAYS", "30", "止まった作業（続いているプロジェクトでないdomainのin_progress・pending・期限切れsnoozedアクティビティ。intentは問わない）を、動きの無い日数がこの値に達したら自動で閉じる。askボードに出ている作業、pinされた作業、未判定goalの作業、未完了の作業と繋がっている作業は残す。0で無効", "user"),
    EnvVar("CALM_PROJECT_STALE_DAYS", "60", "続いているプロジェクト（作る仕事が4分の1以上のdomain）の止まった作業を、動きの無い日数がこの値に達したら自動で閉じる。残す条件はCALM_STALE_AUTOCLOSE_DAYSと同じ。0で無効", "user"),
    EnvVar("CALM_TIDY", "1", "作業を開いた応答に、溜まった片付け（判定だけ残った作業・古い人待ち・止まった作業など）を1件だけ添える。0で切る", "user"),
    EnvVar("CALM_WAIT_RECHECK_DAYS", "30", "返事の無い人待ちを、まだ要るか確かめ直すまでの日数。0で古い人待ちを片付けに出さない", "user"),
    EnvVar("CALM_AUTOCLOSE_KEEP_DOMAINS", "", "止まった作業の自動クローズ（CALM_STALE_AUTOCLOSE_DAYS・CALM_PROJECT_STALE_DAYS）で閉じないdomain。カンマ区切りで、domain:は付けない（例: calm）。一回きりの相談・調査の自動クローズには効かない", "user"),
    EnvVar("CALM_AUTO_BUNDLE", "1", "check_inのたびに、同じ記録を共有する・依存でつながる未完了の作業の群を見つけ、どの束にも入っていない頂点がCALM_AUTO_BUNDLE_MIN件以上（依存のある2件でもよい）あれば「[統合]」の作業とgoalを作って束ねる（1回に新しく作る束は2つまで）。自動の束が1つある群ではそこへ足し、人が立てた[統合]のある群には触らない。子が全部閉じた束は自分で閉じる。0で無効", "user"),
    EnvVar("CALM_AUTO_BUNDLE_MIN", "3", "自動で束ねるのに要る作業の数（つながった群の、どの束にも入っていない頂点の数。依存のある2件は例外）。2未満は2", "user"),
    EnvVar("CALM_AUTO_BUNDLE_RECENT_DAYS", "14", "つながった群のどれかが、動きの無い日数がこの値未満のときだけ新しく束ねる", "user"),
    EnvVar("CALM_TIER2_MAX_AGE_DAYS", "7", "アクティビティ一覧の階層2にin_progressアクティビティを載せるupdated_at上限（日）", "user"),
    EnvVar("CALM_TIER2_MAX_ITEMS", "5", "アクティビティ一覧の『優先』に出す件数の上限", "user"),
    EnvVar("CALM_PIN_SURFACE_DECAY_DAYS", "60", "pinnedアクティビティが階層2表示を維持できるupdated_at上限（日）", "user"),
    EnvVar("CALM_RECENCY_DECAY_RATE", "0.0119", "検索の時間減衰率", "user"),
    EnvVar("CALM_PRECEDENT_BUDGET_CHARS", "24000", "pull_precedentsが本文展開（decision＋reason）に使う文字数予算", "user"),
    EnvVar("CALM_SYNC_DISABLE_RETROSPECTIVE", "false", "/sync-memoryのふりかえりセクションを非表示にする", "user"),
    EnvVar("CALM_SNAPSHOT_INTERVAL", "12", "スナップショット取得間隔（時間）", "user"),
    EnvVar("CALM_SNAPSHOT_MAX_COUNT", "5", "スナップショット最大保持数", "user"),
    EnvVar("CALM_SNAPSHOT_ANOMALY_THRESHOLD", "100", "行数減少の異常検知閾値（件）", "user"),
    EnvVar("CALM_TELEMETRY", "false", "検索語・取得した記録・添付の提示・宛先候補・判例の引き当ての記録を、手元のDBに残すか（true か 1 で残す）。外部へは送らない。無効だと検索の縮退・クエリ拡張停止の検知は効かない。MCPサーバーが読む", "user"),
    EnvVar("CALM_SHARED_AWARENESS_EXCLUDE_REPOS", None, "セッションが今触っているもの（リポジトリ・ブランチ・変更中のファイル）を記録しないリポジトリ。owner/nameをカンマ区切りで並べる（例: myorg/private-repo）。未設定なら全部記録する。launcherとMCPサーバーの両方が読む", "user"),
    EnvVar("CALM_SEARCH_HEALTH_WINDOW_DAYS", "7", "検索縮退・クエリ拡張停止検知の集計対象ウィンドウ（日）", "user"),
    EnvVar("CALM_SEARCH_HEALTH_MAX_SAMPLE", "100", "同集計で見る最大件数（timestamp降順）", "user"),
    EnvVar("CALM_SEARCH_HEALTH_MIN_SAMPLE", "20", "同集計の判定に必要な最小サンプル数（未満なら常に健全扱い）", "user"),
    EnvVar("CALM_SEARCH_HEALTH_DEGRADED_RATIO", "0.2", "検索の縮退率がこの値以上なら異常とみなす閾値", "user"),
    EnvVar("CALM_SEARCH_HEALTH_QE_FIRE_FLOOR", "0.0", "クエリ拡張の発火率がこの値以下なら異常とみなす閾値", "user"),
    EnvVar("CALM_PROJECTION_MANIFEST_MAX_ITEMS", "30", "intelligently habitsマニフェストの掲載件数上限", "user"),
    EnvVar(
        "CALM_PROJECT_ROOT",
        None,
        "embeddingサーバーを起動するプロジェクトルート。通常は自動解決されるため設定不要。"
        "自動解決に失敗する環境（gitリポジトリ外かつCLAUDE_PLUGIN_ROOTも未設定）でだけ明示する",
        "user",
    ),
    # --- internal: 検索・表示・予算の調整 ---
    EnvVar("CALM_SNOOZE_DURATION_DAYS", "3", "snoozeの既定期間（日）", "internal"),
    EnvVar("CALM_STOP_NOTICE_MODE", "deny", "人が別の窓で止めた作業に入っている窓（手伝い役を含む）へ、道具の前で指示を見せる形。deny=最初の1回だけ道具を拒否して見せる、context=文脈を足すだけ", "internal"),
    EnvVar("CALM_RECENCY_DECAY_FLOOR", "0.15", "検索のrecency boost下限", "internal"),
    EnvVar("CALM_RECENCY_DECAY_FLOOR_DECISION_LIVE", "0.7", "現役decisionのrecency boost下限", "internal"),
    EnvVar("CALM_ARCHIVED_DEMOTION_FACTOR", "0.3", "全タグがarchivedのアイテムのfinal_score降格係数", "internal"),
    EnvVar("CALM_ALWAYS_POOL_CAPACITY", "1500", "always層habitの定員（文字数）。2000未満に収める", "internal"),
    EnvVar("CALM_DIRECTION_OVERFLOW_THRESHOLD", "8", "domainごとの方向性decision件数がこの値以上でoverflow hintを出す", "internal"),
    EnvVar("CALM_HABIT_MANIFEST_DECAY_DAYS", "90", "intelligently層habitのマニフェスト表示から外れるまでの日数", "internal"),
    EnvVar("CALM_TAG_NOTES_DECAY_DAYS", "180", "tag notesの自動注入が1行ポインタに縮退するまでの日数", "internal"),
    EnvVar("CALM_HABITS_RULES_PATH", "~/.claude/rules/cc-memory-habits.md", "habits投影ファイルの書き込み先", "internal"),
    EnvVar("CALM_RELATED_RECORDS_BUDGET_CHARS", "600", "関連記録manifest添付の予算（文字数）", "internal"),
    EnvVar("CALM_RELATED_RECORDS_TOP_N", "3", "関連記録manifestの最大件数", "internal"),
    EnvVar("CALM_RELATED_RECORDS_TITLE_MAX_LEN", "40", "関連記録manifestのtitle最大文字数", "internal"),
    EnvVar("CALM_RELATED_RECORDS_SNIPPET_MAX_LEN", "120", "関連記録manifestのsnippet最大文字数", "internal"),
    EnvVar("CALM_RELATED_RECORDS_SIMILARITY_THRESHOLD", "0.65", "関連記録manifestの類似度足切り", "internal"),
    EnvVar("CALM_RELATED_RECORDS_CANDIDATE_LIMIT", "10", "関連記録manifestのKNN候補取得数", "internal"),
    EnvVar("CALM_INJECTION_BUDGET_ACTIVITIES", "4000", "check_in応答のアクティビティ節の予算（文字数）", "internal"),
    EnvVar("CALM_INJECTION_BUDGET_SIGNALS", "500", "check_in応答のシグナル節の予算（文字数）", "internal"),
    EnvVar("CALM_INJECTION_BUDGET_OPEN_ASKS", "1200", "check_in応答のopen ask節の予算（文字数）", "internal"),
    EnvVar("CALM_INJECTION_BUDGET_VERSION_CHECK", "300", "check_in応答の版チェック節の予算（文字数）", "internal"),
    EnvVar("CALM_INJECTION_BUDGET_SEARCH_HEALTH", "300", "check_in応答の検索健全性節の予算（文字数）", "internal"),
    EnvVar("CALM_INJECTION_BUDGET_ONEOFF_AUTOCLOSE", "400", "check_in応答の自動クローズ節の予算（文字数）", "internal"),
    EnvVar("CALM_INJECTION_BUDGET_FIX_CHECKS", "400", "check_in応答の、動いたか確かめる直しの節の予算（文字数）", "internal"),
    EnvVar("CALM_INJECTION_BUDGET_TIDY", "1200", "check_in応答の片付け1件の節の予算（文字数）", "internal"),
    EnvVar("CALM_INJECTION_BUDGET_AUTO_BUNDLE", "400", "check_in応答の自動で束ねた作業の節の予算（文字数）", "internal"),
    EnvVar("CALM_INJECTION_BUDGET_IMPROVEMENT_NOTES", "300", "check_in応答の改善案の案内節の予算（文字数）", "internal"),
    EnvVar("CALM_ACTIVITIES_BUDGET_CHARS", "10000", "get_activities応答全体の予算（文字数）", "internal"),
    EnvVar("CALM_TOTAL_INJECTION_BUDGET_CHARS", "12000", "check_inのdashboard・notices それぞれの全体の上限（文字数）。中の節の予算の合計以下にする", "internal"),
    EnvVar("CALM_PRECEDENT_ROUTING_CANDIDATES", "10", "pull_precedentsのtopic KNN候補数", "internal"),
    EnvVar("CALM_PRECEDENT_ROUTING_MISS_DISTANCE", "0.19", "pull_precedentsのrouting_miss判定のcosine距離閾値", "internal"),
    EnvVar("CALM_PRECEDENT_RESPONSE_CHARS_MAX", "32000", "pull_precedents応答全体の文字数上限", "internal"),
    EnvVar("CALM_CHECKIN_BUDGET_CHARS", "10000", "check_in応答全体の予算（文字数）", "internal"),
    EnvVar("CALM_CHECKIN_PINNED_MAX_ITEMS", "10", "check_inのpinnedで本文ごと出す件数の上限（decision・log・material合計）。pinnedは全体予算に数えない", "internal"),
    EnvVar("CALM_CHECKIN_CONTROL_CAP_CHARS", "3000", "check_inの制御信号枠の天井（文字数）", "internal"),
    EnvVar("CALM_CHECKIN_TAG_NOTES_CAP_CHARS", "6000", "check_inと読み取り系ツールのtag notes枠の天井（文字数）", "internal"),
    EnvVar("CALM_CHECKIN_HARD_MAX_CHARS", "32000", "check_in応答の実用上限（文字数）", "internal"),
    # --- internal: embedding・launcher・セッション・配備 ---
    EnvVar("CALM_INSTALLED_PLUGINS_PATH", None, "installed_plugins.jsonのパス（未設定なら~/.claude/plugins/installed_plugins.json）", "internal"),
    EnvVar("CALM_EMBEDDING_BACKFILL_CHAR_BUDGET", "48000", "embedding backfill1回あたりの文字数予算", "internal"),
    EnvVar("CALM_EMBEDDING_BACKFILL_MAX_ITEMS", "64", "embedding backfill1回あたりの件数上限", "internal"),
    EnvVar("CALM_EMBEDDING_WARMUP", "1", "HTTPサーバー起動時にembeddingサーバーを先行起動する。0またはfalseで無効", "internal"),
    EnvVar("CALM_EMBEDDING_TEXT_MAX_CHARS", "8000", "embeddingに渡す1テキストの最大文字数", "internal"),
    EnvVar("CALM_EMBEDDING_LOG_MAX_BYTES", "5242880", "embeddingサーバーのログのローテーションサイズ（バイト）", "internal"),
    EnvVar("CALM_EMBEDDING_LOG_BACKUP_COUNT", "3", "embeddingサーバーのログの保持世代数", "internal"),
    EnvVar("CALM_LAUNCHER_HEARTBEAT_SEC", "60", "launcherのheartbeat間隔（秒）", "internal"),
    EnvVar("CALM_LAUNCHER_MAX_CONSECUTIVE_STREAM_EXCEPTIONS", "5", "launcherがストリーム例外の連続で諦める回数", "internal"),
    EnvVar("CALM_LAUNCHER_MAX_RETRIES", None, "launcherの起動リトライ上限。未設定なら既定の挙動", "internal"),
    EnvVar("CALM_LAUNCHER_STDIN_EOF_GRACE_SEC", "10", "launcherがstdin EOF後に待つ猶予（秒）", "internal"),
    EnvVar("CALM_AUTO_SHUTDOWN_SEC", None, "最後のセッションが消えてからサーバーを自動停止するまでの猶予（秒）。未設定なら自動停止しない", "internal"),
    EnvVar("CALM_STALENESS_CHECK_INTERVAL_SEC", "3600", "起動後にコードが更新されていないかを確認する間隔（秒）。0で陳腐化検知による自動再起動を無効化", "internal"),
    EnvVar("CALM_STALENESS_DEBOUNCE_SEC", "20", "更新を検知してから、再確認して自動再起動に進むまでの待ち（秒）", "internal"),
    EnvVar("CALM_SESSION_LIVENESS_TIMEOUT_SEC", "300", "heartbeatが途絶したセッションを失効させるまでの時間（秒）", "internal"),
    EnvVar("CALM_SESSION_REGISTRY_PATH", None, "セッション別名対応表のパス", "internal"),
    EnvVar("CALM_CLAUDE_SESSIONS_DIR", None, "Claude Codeのセッションディレクトリの場所", "internal"),
    EnvVar("CALM_ASK_ORPHAN_GRACE_SEC", "300", "回答済みのaskを、回答後この秒数たっても質問したセッションも止めている作業（とその上の統合の作業）のセッションも残っていなければ「拾い手なし」として、check_inの一覧と統合の作業のcheck_inに出す", "internal"),
    EnvVar("CALM_ASK_NOTIFY_DIR", None, "ask通知ファイルの置き場", "internal"),
    EnvVar("CALM_ASK_BOARD_URL", None, "askボード（python -m src.ask_board）がつなぐサーバーのURL。未設定なら手元の既定ポート。手元以外を指すとサーバーを起こさない", "internal"),
    EnvVar("CALM_WORK_BOARD_URL", None, "作業ボード（python -m src.work_board）がつなぐサーバーのURL。未設定なら手元の既定ポート。手元以外を指すとサーバーを起こさない", "internal"),
    EnvVar("CALM_HARNESS", None, "codexを指定するとCodexハーネス向けの入出力になる", "internal"),
    EnvVar("CALM_URL", None, "指定すると、launcherがローカルではなくこのリモートサーバーへ接続する。hookはローカルのDBを読み書きしなくなる（圧縮直後の立ち位置表示・生存印・feedback・askの見張りが止まる）。hookから見えるよう、MCPサーバー個別のenvではなくClaude Codeを起動するシェルの環境に置く", "internal"),
    EnvVar("CALM_REMOTE_PORT", "8001", "リモートサーバーのポート", "internal"),
    EnvVar("CALM_BASE_URL", None, "リモートサーバーの公開URL（リモート起動時に必須）", "internal"),
    EnvVar("CALM_ALLOWED_USERS", None, "リモートサーバーに入れるGitHubユーザー（リモート起動時に必須）", "internal"),
    EnvVar("CALM_UNATTENDED_PICKUP", "1", "0で、誰も片づけていない回答・掲示板の返事を記録するClaude（claude -p）を起動しない", "user"),
    EnvVar("CALM_ORDERED_WINDOW", None, "1で、Claudeの依頼文で始まる窓とみなし、発話を人の言葉として控えない。ペインで起こす子に付ける", "session"),
    EnvVar("CALM_RECORD_ONLY", None, "1で、このlauncher経由の呼び出しを記録だけに絞る。記録用に起動するClaudeに付ける", "internal"),
    EnvVar("CALM_PENDING_DIR", None, "bg依頼文ラッパーが、CALMに書けない内容を退避する場所", "internal"),
    EnvVar("CALM_PATROL_LLM_URL", None, "見回りの定期ジョブ（scripts/patrol.py）が止まっている理由の分類に使う、OpenAI互換のチャットAPIの宛先（例: http://192.0.2.10:8080）。未設定なら分類せず件数だけ数える", "internal"),
    EnvVar("CALM_PATROL_LLM_MODEL", None, "見回りの分類に使うモデル名。モデル名を求めるAPIのときだけ設定する", "internal"),
    # --- emergency ---
    EnvVar("CALM_HABITS_RULES_EXPORT", "1", "0でhabits投影を止める。止めると投影済みファイルはプレースホルダのまま更新されない", "emergency"),
    EnvVar("CALM_MIGRATION_SNAPSHOT", "1", "0でマイグレーション前のスナップショット取得を止める", "emergency"),
    EnvVar("CALM_MIGRATION_DRYRUN", "1", "0でマイグレーションの実DBコピーdry-run適用を止める", "emergency"),
    EnvVar("CALM_MIGRATION_HASH_ENFORCE", "error", "マイグレーション内容ハッシュ不一致時の動作。error=起動中断、warn=警告のみで続行", "emergency"),
    EnvVar("CALM_LEAK_GUARD", None, "offで内部ID漏出防止hookのブロックを止める", "emergency"),
    EnvVar("CALM_SANITIZE_DISABLE", None, "1でtool result・transcriptのsanitize hookを止める", "emergency"),
    # --- beta ---
    EnvVar("CALM_BETA", None, "有効にするベータ機能の名前をカンマ区切りで並べる（例: panes）。未設定ならベータ機能はすべて無効", "beta"),
    # --- ci ---
    EnvVar("CALM_PR_TITLE", None, "CIのPR検査がPRの題を受け取る", "ci"),
    EnvVar("CALM_PR_BODY", None, "CIのlintがPR本文を受け取るための値", "ci"),
)


def list_env_vars(kind: str | None = "user") -> list[dict]:
    """台帳と現在値を返す。kind=None で全種類。

    value は環境変数の現在値（旧名フォールバックを含む）。未設定なら None。
    """
    return [
        {
            "name": v.name,
            "kind": v.kind,
            "default": v.default,
            "description": v.description,
            "value": env_get(v.name),
        }
        for v in ENV_VARS
        if kind is None or v.kind == kind
    ]
