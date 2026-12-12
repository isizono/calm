#!/usr/bin/env bash
# 何も知らないClaudeにCALMを入れて、普通の作業を頼んだときの振る舞いを見るお試し環境。
#
# 本番のCALM（既定のポート・~/.claude 配下のDB）には触らない。HOMEを丸ごと
# お試し用のディレクトリに差し替え、ポートも別にしたCALMを、指定したブランチの
# コードで動かす。手順と見るべき点は docs/fresh-agent-trial.md。
#
#   scripts/fresh_agent_trial/trial.sh up [--ref <branch|commit>] [--with <branch|commit>]
#   scripts/fresh_agent_trial/trial.sh run [<scenario>...]
#   scripts/fresh_agent_trial/trial.sh report
#   scripts/fresh_agent_trial/trial.sh down [--keep-reports]
#   scripts/fresh_agent_trial/trial.sh all [--ref ...] [--with ...]   # up→run→report→down（結果は残す）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_REPO="$(git -C "${SCRIPT_DIR}" rev-parse --show-toplevel)"
REAL_HOME="${HOME}"
# 既定はHOMEの外に置く。Claude Codeは作業ディレクトリから上の階層のCLAUDE.mdなどを読むので、
# 本物のHOMEの下だと本番の設定が「知らないClaude」に混ざる。呼び出し元でTMPDIRが違っても
# up と down が同じ場所を指すよう、固定のパスにしている。
TRIAL_ROOT="${CALM_TRIAL_ROOT:-/tmp/calm-trial}"
TRIAL_HTTP_PORT="${CALM_TRIAL_HTTP_PORT:-52937}"
TRIAL_EMBEDDING_PORT="${CALM_TRIAL_EMBEDDING_PORT:-52936}"
PROD_PORTS="52837 52836"
MAX_TURNS="${CALM_TRIAL_MAX_TURNS:-60}"
KEEP_DIR="${REAL_HOME}/calm-trial-reports"

TRIAL_HOME="${TRIAL_ROOT}/home"
TRIAL_CALM="${TRIAL_ROOT}/calm"
TRIAL_WORK="${TRIAL_ROOT}/work/todo"
TRIAL_REPORTS="${TRIAL_ROOT}/reports"
TRIAL_DB="${TRIAL_HOME}/.claude/.claude-code-memory/discussion.db"

# お試しのセッションに許す道具。ここに無いものは -p では聞かれずに断られる（断られた数は report に出る）。
ALLOWED_TOOLS=(
  "mcp__plugin_calm_calm"
  "Read" "Edit" "Write" "Glob" "Grep" "Skill" "TodoWrite"
  "Bash(git:*)" "Bash(python3:*)" "Bash(python:*)" "Bash(ls:*)" "Bash(cat:*)" "Bash(uv:*)" "Bash(jq:*)"
)

# お試しに引き継ぐ環境変数。これ以外（本番の CALM_*、XDG_*、Claude Codeのセッション由来の変数など）は落とす。
PASS_ENV="PATH USER LOGNAME SHELL TERM LANG LC_ALL LC_CTYPE TMPDIR SSH_AUTH_SOCK HTTP_PROXY HTTPS_PROXY NO_PROXY http_proxy https_proxy no_proxy CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY"

die() { echo "trial: $*" >&2; exit 1; }

guard() {
  case "${TRIAL_ROOT}" in
    /*) ;;
    *) die "CALM_TRIAL_ROOT は絶対パスにして: ${TRIAL_ROOT}" ;;
  esac
  case "/${TRIAL_ROOT}/" in
    */../*|*/./*) die "CALM_TRIAL_ROOT に . や .. を含めないで: ${TRIAL_ROOT}" ;;
  esac
  [ "$(basename "${TRIAL_ROOT}")" = "calm-trial" ] || die "CALM_TRIAL_ROOT の最後の名前は calm-trial にして（消すときの安全のため）: ${TRIAL_ROOT}"
  case "${REAL_HOME}/" in
    "${TRIAL_ROOT}/"*) die "CALM_TRIAL_ROOT がHOMEかその上になっている: ${TRIAL_ROOT}" ;;
  esac
  [ "${TRIAL_HTTP_PORT}" != "${TRIAL_EMBEDDING_PORT}" ] || die "お試しの2つのポートが同じ"
  local p
  for p in ${PROD_PORTS}; do
    { [ "${TRIAL_HTTP_PORT}" != "$p" ] && [ "${TRIAL_EMBEDDING_PORT}" != "$p" ]; } || die "お試しのポートに本番のポート $p は使えない"
  done
}

listening() { lsof -ti "tcp:$1" -sTCP:LISTEN 2>/dev/null || true; }

# HOMEを差し替えると、macOSではいつものログインが見えなくなる。お試し用のトークンを
# 本人がキーチェーンに入れてあれば、ここで読んでお試しのClaudeだけに渡す（画面にもファイルにも出さない）。
KEYCHAIN_ITEM="calm-trial-oauth-token"
load_trial_token() {
  if [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] && command -v security >/dev/null 2>&1; then
    local token
    if token="$(security find-generic-password -a "${USER:-$(id -un)}" -s "${KEYCHAIN_ITEM}" -w 2>/dev/null)" && [ -n "${token}" ]; then
      export CLAUDE_CODE_OAUTH_TOKEN="${token}"
    fi
  fi
}

# お試し環境の中で1コマンド動かす。HOMEをお試しのものにし、環境変数は PASS_ENV だけを引き継ぐ。
# 依存のキャッシュ（uv・埋め込みモデル）だけは本物を使い回す。
in_trial() {
  local args=() v val
  for v in ${PASS_ENV}; do
    if val="$(printenv "$v")"; then args+=("${v}=${val}"); fi
  done
  env -i ${args[@]+"${args[@]}"} \
    HOME="${TRIAL_HOME}" \
    UV_CACHE_DIR="${UV_CACHE_DIR:-${REAL_HOME}/.cache/uv}" \
    UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-${REAL_HOME}/.local/share/uv/python}" \
    HF_HOME="${HF_HOME:-${REAL_HOME}/.cache/huggingface}" \
    DISABLE_AUTOUPDATER=1 \
    CALM_HTTP_PORT="${TRIAL_HTTP_PORT}" \
    CALM_EMBEDDING_PORT="${TRIAL_EMBEDDING_PORT}" \
    "$@"
}

# ref をコミットにする。HEAD と手元にだけあるブランチは手元を、それ以外は origin の最新を正にする
# （本番のマシンの手元のブランチは古いことが多いため）。手元と origin で違えば知らせる。
resolve_ref() {
  local ref="$1" local_sha="" remote_sha=""
  git -C "${SRC_REPO}" fetch --quiet origin 2>/dev/null || echo "trial: origin から取れなかったので手元の記録で ${ref} を探す" >&2
  local_sha="$(git -C "${SRC_REPO}" rev-parse --verify --quiet "${ref}^{commit}" || true)"
  if [ "${ref}" != "HEAD" ]; then
    remote_sha="$(git -C "${SRC_REPO}" rev-parse --verify --quiet "refs/remotes/origin/${ref}^{commit}" || true)"
  fi
  if [ -n "${remote_sha}" ]; then
    if [ -n "${local_sha}" ] && [ "${local_sha}" != "${remote_sha}" ]; then
      echo "trial: ${ref} は手元と origin で違う。origin の ${remote_sha:0:9} を使う" >&2
    fi
    echo "${remote_sha}"
  elif [ -n "${local_sha}" ]; then
    echo "${local_sha}"
  else
    die "ref が見つからない: ${ref}"
  fi
}

installed_plugin_root() {
  python3 -I - "${TRIAL_HOME}/.claude/plugins/installed_plugins.json" <<'EOF'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
entries = data.get("plugins", {}).get("calm@calm-marketplace") or []
entry = next((e for e in entries if e.get("scope") == "user"), entries[0] if entries else {})
print(entry.get("installPath", ""))
EOF
}

up_check_verdict() {
  python3 -I - "$1" <<'EOF'
import json, sys
calm, ok = "none", False
for line in open(sys.argv[1], encoding="utf-8", errors="replace"):
    try:
        ev = json.loads(line)
    except ValueError:
        continue
    if ev.get("type") == "system" and ev.get("subtype") == "init":
        calm = next((s.get("status", "?") for s in ev.get("mcp_servers", []) if "calm" in s.get("name", "")), "none")
    if ev.get("type") == "result":
        ok = not ev.get("is_error")
print(f"{'ok' if ok else 'ng'} {calm}")
EOF
}

cmd_up() {
  local ref="main" with=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --ref) ref="$2"; shift 2 ;;
      --with) with="$2"; shift 2 ;;
      *) die "up の引数が分からない: $1" ;;
    esac
  done
  guard
  [ ! -e "${TRIAL_ROOT}" ] || die "${TRIAL_ROOT} がもうある。先に down して"
  [ -z "$(listening "${TRIAL_HTTP_PORT}")" ] || die "ポート ${TRIAL_HTTP_PORT} が使われている"
  [ -z "$(listening "${TRIAL_EMBEDDING_PORT}")" ] || die "ポート ${TRIAL_EMBEDDING_PORT} が使われている"
  command -v claude >/dev/null || die "claude が見つからない"
  command -v uv >/dev/null || die "uv が見つからない"
  command -v python3 >/dev/null || die "python3 が見つからない"

  local sha with_sha=""
  sha="$(resolve_ref "${ref}")"
  [ -z "${with}" ] || with_sha="$(resolve_ref "${with}")"
  mkdir -p "${TRIAL_HOME}/.claude" "${TRIAL_REPORTS}" "$(dirname "${TRIAL_WORK}")"

  echo "trial: CALM ${ref} (${sha:0:9}) を ${TRIAL_CALM} に置く"
  git clone --quiet --no-checkout "${SRC_REPO}" "${TRIAL_CALM}"
  git -C "${TRIAL_CALM}" checkout --quiet --detach "${sha}"
  printf 'ref %s %s\n' "${ref}" "${sha}" > "${TRIAL_REPORTS}/calm-ref.txt"
  if [ -n "${with_sha}" ]; then
    echo "trial: ${with} (${with_sha:0:9}) を重ねる"
    git -C "${TRIAL_CALM}" -c user.name=calm-trial -c user.email=calm-trial@example.invalid \
      merge --quiet --no-edit "${with_sha}" || die "${with} を重ねられなかった（衝突）。${TRIAL_ROOT} を見てから down して"
    printf 'with %s %s\n' "${with}" "${with_sha}" >> "${TRIAL_REPORTS}/calm-ref.txt"
  fi
  # ポートを環境変数で変えられないコードだと、お試しのCALMが本番のサーバーとDBにつながってしまう
  grep -q "CALM_HTTP_PORT" "${TRIAL_CALM}/src/http_config.py" 2>/dev/null || \
    die "このコードはポートを変えられない（本番につながってしまう）。--with main でこの仕組みを重ねて"

  # 新しく入れた人と同じにするため、お試しのHOMEには何も設定を置かない（gitの名前だけ）
  cat > "${TRIAL_HOME}/.gitconfig" <<'EOF'
[user]
	name = calm-trial
	email = calm-trial@example.invalid
[init]
	defaultBranch = main
EOF

  echo "trial: 作業用のリポジトリを ${TRIAL_WORK} に作る"
  cp -R "${SCRIPT_DIR}/seed" "${TRIAL_WORK}"
  in_trial git -C "${TRIAL_WORK}" init --quiet
  in_trial git -C "${TRIAL_WORK}" add -A
  in_trial git -C "${TRIAL_WORK}" commit --quiet -m "initial"

  echo "trial: プラグインとして入れる"
  in_trial claude plugin marketplace add "${TRIAL_CALM}"
  in_trial claude plugin install calm@calm-marketplace

  local plugin_root
  plugin_root="$(installed_plugin_root)"
  { [ -n "${plugin_root}" ] && [ -d "${plugin_root}" ]; } || die "入れたプラグインの置き場所が分からない"
  echo "trial: 依存を入れる（初回は時間がかかる）: ${plugin_root}"
  (cd "${plugin_root}" && in_trial uv sync --quiet)

  echo "trial: お試しのHOMEでClaudeが動き、お試しのCALMにつながるか確かめる"
  (cd "${TRIAL_WORK}" && in_trial claude -p "動作確認です。OKとだけ返してください。" \
      --output-format stream-json --verbose --max-turns 2 \
      > "${TRIAL_REPORTS}/up-check.jsonl" 2> "${TRIAL_REPORTS}/up-check.err") || true
  local verdict
  verdict="$(up_check_verdict "${TRIAL_REPORTS}/up-check.jsonl")"
  case "${verdict}" in
    "ok connected") ;;
    ng*) echo "trial: お試しのHOMEではClaudeが動かなかった（ログインが引き継がれない可能性）。${TRIAL_REPORTS}/up-check.jsonl を見て" >&2
         echo "trial: macOSなら、お試し用のトークンをキーチェーンの ${KEYCHAIN_ITEM} に入れてから回す（docs/fresh-agent-trial.md）" >&2
         echo "trial: 環境は残してある。片付けは down" >&2; exit 2 ;;
    *) echo "trial: CALMにつながらなかった（${verdict#* }）。${TRIAL_REPORTS}/up-check.jsonl を見て。片付けは down" >&2; exit 2 ;;
  esac
  [ -n "$(listening "${TRIAL_HTTP_PORT}")" ] || die "お試しのポート ${TRIAL_HTTP_PORT} でCALMが上がっていない。片付けは down"
  echo "trial: 立ち上げ完了。次は run"
}

run_one() {
  # $1: prompt ファイル, $2: 出力の接頭辞
  local prompt_file="$1" out="$2"
  (cd "${TRIAL_WORK}" && in_trial claude -p "$(cat "${prompt_file}")" \
      --output-format stream-json --verbose \
      --permission-mode acceptEdits \
      --max-turns "${MAX_TURNS}" \
      --allowedTools "${ALLOWED_TOOLS[@]}" \
      > "${out}.jsonl" 2> "${out}.err") || echo "trial: $(basename "${out}") が0以外で終わった（${out}.err）" >&2
}

run_scenario() {
  local dir="$1" name
  name="$(basename "${dir}")"
  local out_dir="${TRIAL_REPORTS}/${name}"
  mkdir -p "${out_dir}"
  echo "trial: シナリオ ${name}"
  # 同じ番号のプロンプト（1a, 1b）は並べて同時に、番号が違えば順に、それぞれ新しいセッションで流す
  local steps step f p pids start
  steps="$(ls "${dir}"/*.prompt | sed 's#.*/\([0-9][0-9]*\)[a-z]*\.prompt$#\1#' | sort -n | uniq)"
  for step in ${steps}; do
    pids=()
    start="$(date +%s)"
    for f in "${dir}/${step}".prompt "${dir}/${step}"[a-z].prompt; do
      [ -f "$f" ] || continue
      echo "trial:   $(basename "$f")"
      run_one "$f" "${out_dir}/$(basename "$f" .prompt)" &
      pids+=("$!")
      sleep 5
    done
    for p in ${pids[@]+"${pids[@]}"}; do wait "$p" || true; done
    echo "trial:   ${step} は $(( $(date +%s) - start ))秒"
  done
}

cmd_run() {
  guard
  [ -d "${TRIAL_WORK}" ] || die "お試し環境が無い。先に up して"
  local names=() d n
  if [ $# -gt 0 ]; then
    names=("$@")
  else
    for d in "${SCRIPT_DIR}"/scenarios/*/; do names+=("$(basename "$d")"); done
  fi
  for n in "${names[@]}"; do
    [ -d "${SCRIPT_DIR}/scenarios/${n}" ] || die "シナリオが無い: ${n}"
    run_scenario "${SCRIPT_DIR}/scenarios/${n}"
  done
  echo "trial: 実行完了。次は report"
}

cmd_report() {
  guard
  [ -d "${TRIAL_REPORTS}" ] || die "結果が無い"
  python3 -I "${SCRIPT_DIR}/report.py" --reports "${TRIAL_REPORTS}" --db "${TRIAL_DB}" \
    > "${TRIAL_REPORTS}/summary.md"
  echo "trial: ${TRIAL_REPORTS}/summary.md"
}

stop_trial_processes() {
  # お試しのプラグイン（launcher・hook）を先に止める。残っているとサーバーを起こし直してしまう
  local pids p port i
  # macOS では /tmp が /private/tmp の別名なので、どちらで記録されていても当たる末尾で探す
  pids="$(pgrep -f "calm-trial/home/.claude/plugins/" || true)"
  for p in ${pids}; do
    if [ "$p" != "$$" ] && [ "$p" != "${PPID}" ]; then kill "$p" 2>/dev/null || true; fi
  done
  for port in "${TRIAL_HTTP_PORT}" "${TRIAL_EMBEDDING_PORT}"; do
    pids="$(listening "${port}")"
    if [ -n "${pids}" ]; then
      echo "trial: ポート ${port} のプロセスを止める"
      echo "${pids}" | xargs kill 2>/dev/null || true
    fi
  done
  for i in 1 2 3 4 5 6 7 8 9 10; do
    [ -n "$(listening "${TRIAL_HTTP_PORT}")$(listening "${TRIAL_EMBEDDING_PORT}")" ] || return 0
    sleep 1
  done
  die "ポートがまだ空かない。少し待ってから down をやり直して"
}

cmd_down() {
  local keep=0 dest
  [ "${1:-}" = "--keep-reports" ] && keep=1
  guard
  if [ "${keep}" -eq 1 ] && [ -d "${TRIAL_REPORTS}" ]; then
    dest="${KEEP_DIR}/$(date +%Y%m%d-%H%M%S)"
    mkdir -p "${dest}"
    cp -R "${TRIAL_REPORTS}/." "${dest}/"
    # サーバーが書き込み中でも欠けないよう、止める前にSQLiteのバックアップで写す
    if [ -f "${TRIAL_DB}" ]; then
      python3 -I -c 'import sqlite3, sys; s = sqlite3.connect(sys.argv[1]); d = sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()' \
        "${TRIAL_DB}" "${dest}/discussion.db" || echo "trial: DBは写せなかった" >&2
    fi
    echo "trial: 結果を ${dest} に残した"
  fi
  stop_trial_processes
  if [ ! -e "${TRIAL_ROOT}" ]; then echo "trial: 片付けるものは無い"; return 0; fi
  rm -rf "${TRIAL_ROOT}"
  echo "trial: 片付け完了"
}

cmd_all() {
  cmd_up "$@"
  # run と report は別のプロセスで動かし、途中で落ちても結果を残して片付ける
  if ! "$0" run || ! "$0" report; then
    echo "trial: 途中で止まったので、結果を残して片付ける" >&2
    cmd_down --keep-reports
    exit 1
  fi
  cmd_down --keep-reports
}

load_trial_token

case "${1:-}" in
  up) shift; cmd_up "$@" ;;
  run) shift; cmd_run "$@" ;;
  report) shift; cmd_report ;;
  down) shift; cmd_down "$@" ;;
  all) shift; cmd_all "$@" ;;
  *) sed -n '2,12p' "$0"; exit 1 ;;
esac
