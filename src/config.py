"""calm 設定モジュール。環境変数で定数をオーバーライド可能にする。"""
import os
from pathlib import Path

from src.env_compat import env_get
from src.handling_table import amount

# --- Database ---
# CALM_DB_PATH（旧名 CCM_DB_PATH / CC_MEMORY_DB_PATH）を優先、
# なければ既存の DISCUSSION_DB_PATH にフォールバック。
# モジュール初回import時に一度だけ評価される定数のため、本番の
# DBパス解決には使わない（src/db.pyのget_db_path()が呼び出しのたびに
# 環境変数を直接読む）。既存テストのmonkeypatch.setattr対象として残置。
DB_PATH: str | None = env_get("CALM_DB_PATH") or os.environ.get("DISCUSSION_DB_PATH")

# --- Activity ---
HEARTBEAT_TIMEOUT_MINUTES: int = int(env_get("CALM_HEARTBEAT_TIMEOUT", "20"))
SNOOZE_DURATION_DAYS: int = int(env_get("CALM_SNOOZE_DURATION_DAYS", str(amount("snooze_days"))))
# 一回きりの相談・調査のin_progressアクティビティを自動で閉じるまでの、動きの無い日数。0以下で無効
ONEOFF_AUTOCLOSE_DAYS: int = int(env_get("CALM_ONEOFF_AUTOCLOSE_DAYS", str(amount("oneoff_close_days"))))
STALE_AUTOCLOSE_DAYS: int = int(env_get("CALM_STALE_AUTOCLOSE_DAYS", str(amount("stale_close_days"))))
# 続いているプロジェクトのdomain（作る仕事が多いdomain）の止まった作業を閉じる日数。0で無効
PROJECT_STALE_DAYS: int = int(env_get("CALM_PROJECT_STALE_DAYS", str(amount("project_close_days"))))
# 作業を開いた応答に、溜まった片付けを1件だけ添えるか。0で切る
TIDY: bool = env_get("CALM_TIDY", "1").strip().lower() not in ("0", "false", "no", "off", "")
# 返事の無い人待ちを、まだ要るか確かめ直すまでの日数。0以下で古い人待ちを片付けに出さない
WAIT_RECHECK_DAYS: int = int(env_get("CALM_WAIT_RECHECK_DAYS", str(amount("wait_recheck_days"))))
# 止まった作業の自動クローズで閉じないdomain（カンマ区切り、"domain:"は付けない）。一回きりの相談には効かない
AUTOCLOSE_KEEP_DOMAINS: frozenset[str] = frozenset(
    name.strip().removeprefix("domain:")
    for name in env_get("CALM_AUTOCLOSE_KEEP_DOMAINS", "").split(",")
    if name.strip()
)
# 同じ記録を共有する・依存でつながる作業を、check_inのたびに[統合]の作業へ自動で束ねる。0で無効
AUTO_BUNDLE: bool = env_get("CALM_AUTO_BUNDLE", "1").strip().lower() not in ("0", "false", "no", "off", "")
# 束ねるのに要る作業の数（つながった群の、どの束にも入っていない頂点の数）。2未満は2として扱う
AUTO_BUNDLE_MIN: int = max(int(env_get("CALM_AUTO_BUNDLE_MIN", "3")), 2)
# つながった群のどれかがこの日数以内に動いたときだけ、新しく束ねる
AUTO_BUNDLE_RECENT_DAYS: int = int(env_get("CALM_AUTO_BUNDLE_RECENT_DAYS", "14"))

# --- Goal ---
# 担い手human/externalのopen条件で、この時間その行への書き込みが無ければrecheckフラグを立てる
GOAL_RECHECK_HOURS: int = int(env_get("CALM_GOAL_RECHECK_HOURS", str(amount("goal_recheck_hours"))))

# --- Active Context 表示 ---
# アクティビティ一覧の階層2（優先）に in_progress アクティビティを載せる updated_at 上限（日）
TIER2_MAX_AGE_DAYS: int = int(env_get("CALM_TIER2_MAX_AGE_DAYS", "7"))
# アクティビティ一覧の階層2（優先）に出すアクティビティ件数の上限。負値は末尾スライスになり意図と逆になるため0に丸める
TIER2_MAX_ITEMS: int = max(0, int(env_get("CALM_TIER2_MAX_ITEMS", "5")))
# pinned アクティビティが階層2表示を維持できる updated_at 上限（日）。
# 超過すると階層2から外れ固定ナビの未表示件数句に計上される（pin自体は残る）
PIN_SURFACE_DECAY_DAYS: int = int(env_get("CALM_PIN_SURFACE_DECAY_DAYS", "60"))

# --- Search ---
# Recency boost の減衰率（指数減衰 e^(-kt)）。30日で約0.70倍、半減期約58日
RECENCY_DECAY_RATE: float = float(env_get("CALM_RECENCY_DECAY_RATE", "0.0119"))
# Recency boost の下限。約160日以降はこの値で一定になる
RECENCY_DECAY_FLOOR: float = float(env_get("CALM_RECENCY_DECAY_FLOOR", "0.15"))
# supersedeされていないdecision（現役の判例）専用のrecency boost下限。
# 既定floorより高く設定し、古い基盤決定が一律減衰で検索順位から埋没するのを緩和する
RECENCY_DECAY_FLOOR_DECISION_LIVE: float = float(env_get("CALM_RECENCY_DECAY_FLOOR_DECISION_LIVE", "0.7"))

# --- Snapshot ---
# check_inの通知の検索の健全性チェックが全文索引を照合する間隔にも使う（search_health_service）
SNAPSHOT_INTERVAL_HOURS: int = int(env_get("CALM_SNAPSHOT_INTERVAL", "12"))
SNAPSHOT_MAX_COUNT: int = int(env_get("CALM_SNAPSHOT_MAX_COUNT", "5"))
SNAPSHOT_ANOMALY_THRESHOLD: int = int(env_get("CALM_SNAPSHOT_ANOMALY_THRESHOLD", "100"))


# --- Telemetry ---
def telemetry_enabled() -> bool:
    """検索語・取得した記録・添付の提示・宛先候補・判例の引き当ての記録を手元のDBに残すか（外部へは送らない）。"""
    return env_get("CALM_TELEMETRY", "false").lower() in ("true", "1")


# --- 目印（セッションが今触っているリポジトリ・ブランチ・ファイル） ---
def shared_awareness_excluded_repos() -> frozenset[str]:
    """目印を出さないリポジトリ（小文字のowner/name）。既定は空で、全部出す。

    呼ぶたびに環境変数を読む（launcherとサーバーの両方が読み、テストで差し替えられるように）。
    """
    from src.infra.marks_protocol import EXCLUDE_REPOS_ENV, parse_excluded_repos

    return parse_excluded_repos(env_get(EXCLUDE_REPOS_ENV))


# --- Search health（search_telemetryの直近記録からの縮退・クエリ拡張停止検知） ---
# 集計対象ウィンドウ（日数）と、その中で見る最大件数（timestamp降順）
SEARCH_HEALTH_WINDOW_DAYS: int = int(env_get("CALM_SEARCH_HEALTH_WINDOW_DAYS", "7"))
SEARCH_HEALTH_MAX_SAMPLE: int = int(env_get("CALM_SEARCH_HEALTH_MAX_SAMPLE", "100"))
# 判定に必要な最小サンプル数（degraded・QEの各集計ごとに独立に適用。これ未満なら常に健全扱い）
SEARCH_HEALTH_MIN_SAMPLE: int = int(env_get("CALM_SEARCH_HEALTH_MIN_SAMPLE", "20"))
# この比率以上の検索がdegraded（ベクトル検索利用不可によるキーワード検索のみへの縮退）なら異常
SEARCH_HEALTH_DEGRADED_RATIO: float = float(env_get("CALM_SEARCH_HEALTH_DEGRADED_RATIO", "0.2"))
# クエリ拡張の発火率がこの値以下なら異常（既定0.0 = 一度も発火していない）
SEARCH_HEALTH_QE_FIRE_FLOOR: float = float(env_get("CALM_SEARCH_HEALTH_QE_FIRE_FLOOR", "0.0"))

# --- Sync Memory ---
SYNC_DISABLE_RETROSPECTIVE: bool = env_get("CALM_SYNC_DISABLE_RETROSPECTIVE", "false").lower() in (
    "true",
    "1",
)

# --- Habits ---
# always層（常時注入枠）の定員（文字数）。update_habitでtrigger_mode='always'に
# 昇格する際、昇格後のプール合計文字数がこの値と昇格前合計の大きい方を超えると
# 拒否する（プールが定員超過中でも、合計を増やさない変更は許可するラチェット）
#
# 注意: DB側にも独立したハード天井（2000字固定、migrations/0065・0098、環境変数では
# 変更不可）がある。本値を2000以上に設定すると、このアプリ層ゲートは通過するが
# DBトリガー側で拒否され、生のSQLiteメッセージがDATABASE_ERRORとして露出する。
# 2000未満に収めること。
ALWAYS_POOL_CAPACITY: int = int(env_get("CALM_ALWAYS_POOL_CAPACITY", "1500"))

# habits DBから ~/.claude/rules 配下へ投影する自動生成ファイルの書き込み先パス
HABITS_RULES_PATH: str = env_get("CALM_HABITS_RULES_PATH") or str(
    Path.home() / ".claude" / "rules" / "cc-memory-habits.md"
)
# 投影のkill switch。"0"で無効化すると、以後の投影はプレースホルダ本文で
# 上書きされたまま停止する（stale化したファイルが注入され続けるのを防ぐ）
HABITS_RULES_EXPORT_ENABLED: bool = env_get("CALM_HABITS_RULES_EXPORT", "1") != "0"
# intelligently層マニフェストの独立予算（件数）。importance_score降順で選抜し、
# 超過分は本文を切断せず件数行1行に縮退する
PROJECTION_MANIFEST_MAX_ITEMS: int = int(
    env_get("CALM_PROJECTION_MANIFEST_MAX_ITEMS", "30")
)

# --- Direction Layer ---
# domainごとのactiveな方向性decision(layer:direction)件数がこの値以上になったら
# direction_overflow hintを発火する（統合・supersede整理をユーザーに促すため）
DIRECTION_OVERFLOW_THRESHOLD: int = int(env_get("CALM_DIRECTION_OVERFLOW_THRESHOLD", "8"))

# --- Migration Safety ---
# premigration スナップショット取得を無効化する緊急脱出弁（"0" で無効化）
CALM_MIGRATION_SNAPSHOT: bool = env_get("CALM_MIGRATION_SNAPSHOT", "1") != "0"
# 実DBコピーへのdry-run適用ゲートを無効化する緊急脱出弁（"0" で無効化）
CALM_MIGRATION_DRYRUN: bool = env_get("CALM_MIGRATION_DRYRUN", "1") != "0"
# migration_ledger内容ハッシュ不一致時の既定動作。"error"（既定、起動中断）| "warn"（警告のみで続行）
CALM_MIGRATION_HASH_ENFORCE: str = env_get("CALM_MIGRATION_HASH_ENFORCE", "error").lower()

# --- Archived tags ---
# 全タグがarchivedのアイテムに適用する final_score の降格係数
ARCHIVED_DEMOTION_FACTOR: float = float(env_get("CALM_ARCHIVED_DEMOTION_FACTOR", "0.3"))

# --- 記録=クエリ添付（add_logs/add_decisions/add_materialへの関連記録manifest添付） ---
# 呼び出しあたりの添付予算（文字数）。1件はtype/id/title(最大40字)/snippet(最大120字)で
# 実測175字前後に収まるため、上位3件でもこの予算をほぼ使い切らない安全側の保険値。
RELATED_RECORDS_BUDGET_CHARS: int = int(env_get("CALM_RELATED_RECORDS_BUDGET_CHARS", "600"))
RELATED_RECORDS_TOP_N: int = int(env_get("CALM_RELATED_RECORDS_TOP_N", "3"))
RELATED_RECORDS_TITLE_MAX_LEN: int = int(env_get("CALM_RELATED_RECORDS_TITLE_MAX_LEN", "40"))
RELATED_RECORDS_SNIPPET_MAX_LEN: int = int(env_get("CALM_RELATED_RECORDS_SNIPPET_MAX_LEN", "120"))
# 類似度（cosine類似度 max(0, 1-distance)、0〜1）の足切り閾値。初期値は根拠のない緩い仮値
# （0.65未満は無添付）。1か月分のinjection_telemetryの類似度帯別追随率を見てから締める。
RELATED_RECORDS_SIMILARITY_THRESHOLD: float = float(
    env_get("CALM_RELATED_RECORDS_SIMILARITY_THRESHOLD", "0.65")
)
# KNN候補のover-fetch件数。閾値の足切り・セッション既出除外はKNN取得後にかかるため、
# 最終的な上位RELATED_RECORDS_TOP_N件を確保するには候補を広めに取る必要がある。
RELATED_RECORDS_CANDIDATE_LIMIT: int = int(env_get("CALM_RELATED_RECORDS_CANDIDATE_LIMIT", "10"))

# --- askを人に見せる側の設定（get_configのask_presentationで配る） ---
# 受け手。auto=オーケストレーターがいればそこが人に出し、いなければ受け箱。
# orchestrator=オーケストレーターだけが出す。inbox=受け箱だけが出し、オーケストレーターは出さない
ASK_RECEIVERS: tuple[str, ...] = ("auto", "orchestrator", "inbox")


def _parse_ask_receiver(raw: str) -> str:
    value = raw.strip().lower()
    return value if value in ASK_RECEIVERS else "auto"


def _parse_ask_show_limit(raw: str) -> int:
    try:
        return min(max(int(raw), 0), 10)
    except ValueError:
        return 3


ASK_RECEIVER: str = _parse_ask_receiver(env_get("CALM_ASK_RECEIVER", "auto"))
# 一度に人に見せるaskの件数（重要な順の先頭から。残りは件数だけ）。0〜10、不正な値は3
ASK_SHOW_LIMIT: int = _parse_ask_show_limit(env_get("CALM_ASK_SHOW_LIMIT", "3"))
# 回答済み未triageのaskを、回答からこの秒数たっても拾い手（質問したセッション・止めている
# 作業とその上の統合の作業にcheck_in中のセッション）が生きていなければ「拾い手なし」とみなす
ASK_ORPHAN_GRACE_SEC: int = int(env_get("CALM_ASK_ORPHAN_GRACE_SEC", "300"))

# --- check_inのenv.dashboard / env.notices（各節の宣言予算） ---
INJECTION_BUDGET_ACTIVITIES_CHARS: int = int(env_get("CALM_INJECTION_BUDGET_ACTIVITIES", "4000"))
INJECTION_BUDGET_SIGNALS_CHARS: int = int(env_get("CALM_INJECTION_BUDGET_SIGNALS", "500"))
INJECTION_BUDGET_OPEN_ASKS_CHARS: int = int(env_get("CALM_INJECTION_BUDGET_OPEN_ASKS", "1200"))
INJECTION_BUDGET_VERSION_CHECK_CHARS: int = int(env_get("CALM_INJECTION_BUDGET_VERSION_CHECK", "300"))
INJECTION_BUDGET_FIX_CHECKS_CHARS: int = int(env_get("CALM_INJECTION_BUDGET_FIX_CHECKS", "400"))
INJECTION_BUDGET_SEARCH_HEALTH_CHARS: int = int(env_get("CALM_INJECTION_BUDGET_SEARCH_HEALTH", "300"))
INJECTION_BUDGET_ONEOFF_AUTOCLOSE_CHARS: int = int(env_get("CALM_INJECTION_BUDGET_ONEOFF_AUTOCLOSE", "400"))
INJECTION_BUDGET_TIDY_CHARS: int = int(env_get("CALM_INJECTION_BUDGET_TIDY", "1200"))
INJECTION_BUDGET_AUTO_BUNDLE_CHARS: int = int(env_get("CALM_INJECTION_BUDGET_AUTO_BUNDLE", "400"))
INJECTION_BUDGET_IMPROVEMENT_NOTES_CHARS: int = int(env_get("CALM_INJECTION_BUDGET_IMPROVEMENT_NOTES", "300"))
# Σ上のINJECTION_BUDGET_*を超えない値にする（CIゼロサムテストで検証）。実装者が
# セクションを追加・調整する際は必ずこの上限も合わせて見直すこと。
TOTAL_INJECTION_BUDGET_CHARS: int = int(env_get("CALM_TOTAL_INJECTION_BUDGET_CHARS", "12000"))

# --- Precedent pull ---
# 本文展開（decision + reason）の予算（文字数）。index行・material snippet・routing
# メタデータは対象外（別途有界のため予算計算に含めない）
PRECEDENT_BUDGET_CHARS: int = int(env_get("CALM_PRECEDENT_BUDGET_CHARS", "24000"))
PRECEDENT_ROUTING_K_MAX: int = 5
# topic_vec KNNで取得する候補数（selected上限のPRECEDENT_ROUTING_K_MAXより広めに取る）
PRECEDENT_ROUTING_CANDIDATES: int = int(env_get("CALM_PRECEDENT_ROUTING_CANDIDATES", "10"))
# topic_vecはdistance_metric=cosineで作成されるため、この閾値もcosineスケール
# （0=完全一致、1=無相関）で解釈する。実DBコピー（decision reason本文を検索クエリ、
# 所属topicを正解として使う実測）では、正解topicへの距離は中央値0.19付近、
# 無関係topicへの距離は中央値0.22付近で重なりが大きく、単一閾値による分離力は
# 強くない。閾値を上げるほど正解の取りこぼし（miss）は減るが無関係topicの
# 誤選定も増えるため、本閾値は「無関係topicを誤ってselected扱いする率を1割前後に
# 抑える」側に倒した値（正解の取りこぼし率は実測で5割弱）。運用データで再調整する
# 前提の初期値であり、0.6のような緩い値は実測上ほぼ全topicが閾値内に入ってしまい
# routing_missが機能しなくなるため使わない。
PRECEDENT_ROUTING_MISS_DISTANCE: float = float(env_get("CALM_PRECEDENT_ROUTING_MISS_DISTANCE", "0.19"))
# レスポンス全体（JSON文字列化後）の実測文字数上限。PRECEDENT_BUDGET_CHARSは
# decision本文（decision+reason）のみを計上するが、full itemにはtags/sections/
# supersede_chain/material_idsが、レスポンス全体にはmaterialカタログやindex行群も
# 乗るため、本文予算内でも実サイズはその数倍になり得る。MCPツール結果の実用上限
# （約2.5万トークン）に対する日本語主体レスポンスの文字/トークン比の安全側見積もり
# から逆算した値
PRECEDENT_RESPONSE_CHARS_MAX: int = int(env_get("CALM_PRECEDENT_RESPONSE_CHARS_MAX", "32000"))

# --- check_in 応答の全体予算 ---
# 応答全体（JSON文字列化後）の予算。制御信号（goal/asks/dependencies）・tag_notes・
# subjects・pinnedは数えない（それぞれ別枠）。
CHECKIN_BUDGET_CHARS: int = int(env_get("CALM_CHECKIN_BUDGET_CHARS", "10000"))
# pinnedのうち本文ごと出す件数の上限（decision・log・materialを合わせて数える）。
# pinnedは全体予算に数えず、字数では縮めない（応答全体が実用上限を超えたときだけ縮む）。
CHECKIN_PINNED_MAX_ITEMS: int = int(env_get("CALM_CHECKIN_PINNED_MAX_ITEMS", "10"))
# 制御信号（goal/asks/dependencies合算）の天井。CHECKIN_BUDGET_CHARSには数えない。
CHECKIN_CONTROL_CAP_CHARS: int = int(env_get("CALM_CHECKIN_CONTROL_CAP_CHARS", "3000"))
# tag_notesの天井。CHECKIN_BUDGET_CHARSには数えない。
CHECKIN_TAG_NOTES_CAP_CHARS: int = int(env_get("CALM_CHECKIN_TAG_NOTES_CAP_CHARS", "6000"))
# 応答全体の実用上限（超過時のみactivity.descriptionを切る最後の手段）。
CHECKIN_HARD_MAX_CHARS: int = int(env_get("CALM_CHECKIN_HARD_MAX_CHARS", "32000"))

# --- 廃止した設定 ---
# 設定されていても読まない。黙って無視すると意味が変わったことに気づけないため、
# サーバー起動時に知らせる（removed_settings_in_use）。
_REMOVED_SETTINGS: dict[str, str] = {
    "CALM_CHECKIN_PINNED_SLOT_CHARS": (
        "pinの1件ごとの字数枠は廃止した。pinは本文ごと出す件数の上限"
        "（CALM_CHECKIN_PINNED_MAX_ITEMS）と応答全体の上限（CALM_CHECKIN_HARD_MAX_CHARS）で抑える"
    ),
    "CALM_RECORDER": (
        "記録役の自動起動は廃止した。記録は話しているセッションがその場で書く。"
        "長い作業を引き継ぐときだけ、CALM_BETAにrecorderを入れてscripts/recorder.py startで付ける"
    ),
    "CALM_PEER_NUDGE_ENABLED": (
        "check_inの近傍・掲示板への投稿で他セッションを宛先候補に出す経路は廃止した。"
        "近くのセッションはcheck_inのenv.nearby_sessionsに、同じものを触っている別のセッションは"
        "次のツール呼び出しの応答の末尾の知らせに出る"
    ),
}


def removed_settings_in_use() -> list[tuple[str, str]]:
    """設定されている廃止済みの環境変数（旧名を含む）と、その代わりの説明を返す。"""
    return [(name, note) for name, note in _REMOVED_SETTINGS.items() if env_get(name) is not None]

# --- get_activities 応答の全体予算 ---
# 応答全体（JSON文字列化後）の予算。check_inと同じ考え方（超過時は後方を切り、
# truncatedで示す）だが、limitとは独立の別枠として働く（limit件数内でも文字数が
# 超過すれば切る）。check_inとは別ツールのため専用の環境変数で独立にチューニングできる。
ACTIVITIES_BUDGET_CHARS: int = int(env_get("CALM_ACTIVITIES_BUDGET_CHARS", "10000"))

# --- Decay predicates（レンダー時評価。バッチ/cronではない） ---
# intelligently層habitのマニフェスト表示から、作成後この日数を超え、かつ
# get_habits(habit_id=...)によるon-demand参照実績も同日数以内に更新されていない
# ものを除外する。get_habits・searchの返却対象からは除外しない（マニフェスト表示のみ制御）
HABIT_MANIFEST_DECAY_DAYS: int = int(env_get("CALM_HABIT_MANIFEST_DECAY_DAYS", "90"))
# tag notesの遭遇時自動注入から、作成後この日数を超え、かつ実際に全文配信された
# 実績（last_injected_at）・notes本文の最終更新（notes_updated_at）のどちらも
# 同日数以内に更新されていないものを除外し、1行ポインタへ縮退する。
# search_tags・update_tag等の返却対象からは除外しない（自動注入のみ制御）
TAG_NOTES_DECAY_DAYS: int = int(env_get("CALM_TAG_NOTES_DECAY_DAYS", "180"))
