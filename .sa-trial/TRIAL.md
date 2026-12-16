# 共有意識のブランチをMac miniで試す（本番のCALMには触らない）

ブランチ: `shared-awareness`。本番のサーバー（:52837）・DB・プラグイン・`~/.claude/rules`には触れない。
試し用のものは全部 `$SA` の下に置き、終わったら `$SA` ごと消す。

## 0. 先に知っておくこと

- サーバーのポートは `src/http_config.py` の定数（`HTTP_PORT = 52837`）で、環境変数では変えられない。下の起動コマンドは、読み込む前に定数を書き換えて :52937 で立てる
- サーバーは `~/.cc-memory/server.lock` を1つだけ持つ。同じ `HOME` だと本番のロックに当たって起動できないので、試しのサーバーは `HOME=$SA/home` で動かす（ロック・`session_aliases.json`・askの通知・ログもそこへ行く）
- DBは `CALM_DB_PATH`、habitsの投影先は `CALM_HABITS_RULES_PATH` で必ず逸らす（逸らさないと `~/.claude/rules/cc-memory-habits.md` を試しのDBの中身で上書きする）
- embeddingサーバー（:52836）のポートも定数。本番のが動いていれば試しのサーバーはそれを使う（計算だけで、本番のDBには触らない）。起動前に `lsof -i tcp:52836 -sTCP:LISTEN` で本番のが居ることを確かめる（居ないと試しのサーバーが :52836 に自分のを立て、本番もそれを使う）
- launcherは `CALM_URL` を付けると、サーバーを起こさず登録・心拍・目印のヘッダーをそのURLへ送る
- 試しのエージェントでは本番のcalmプラグインを切る（hookがDBを直接読み書きし、MCPも本番に繋がるため）

## 1. 用意

```sh
export SA=$HOME/calm-sa-trial
mkdir -p $SA/home/.cc-memory/relay
git clone -b shared-awareness https://github.com/isizono/calm.git $SA/calm
(cd $SA/calm && uv sync --frozen)

# 試す相手のリポジトリ（originがGitHubのもの）。2つの作業フォルダで同じファイルを触る
git clone https://github.com/isizono/calm.git $SA/target
git -C $SA/target worktree add $SA/wt-a -b sa-trial-a
git -C $SA/target worktree add $SA/wt-b -b sa-trial-b
```

`CALM_SHARED_AWARENESS_EXCLUDE_REPOS` が `isizono/calm` を含んでいないこと。

## 2. 試しのサーバーを立てる（:52937）

```sh
cd $SA/calm
HOME=$SA/home \
CALM_DB_PATH=$SA/trial.db \
CALM_HABITS_RULES_PATH=$SA/home/cc-memory-habits.md \
CALM_CLAUDE_SESSIONS_DIR=$HOME/.claude/sessions \
CALM_AUTO_SHUTDOWN_SEC=0 \
nohup .venv/bin/python -c 'import sys, runpy, src.http_config as h; h.HTTP_PORT = 52937; sys.argv = ["src.main", "--transport", "http"]; runpy.run_module("src.main", run_name="__main__")' \
  > $SA/server.log 2>&1 &
lsof -i tcp:52937 -sTCP:LISTEN     # LISTENを確かめる。本番の :52837 のPIDが変わっていないことも見る
```

`CALM_CLAUDE_SESSIONS_DIR` は本物の `~/.claude/sessions` を読ませて、Claude Codeのセッション名を引けるようにするため（読むだけ）。

止めるとき: `lsof -ti tcp:52937 -sTCP:LISTEN | xargs kill`（:52837 には触らない）。

## 3. 2つのエージェントを試しのサーバーに繋ぐ

launcherの環境（両方共通）: `CALM_URL=http://localhost:52937`、`RELAY_STATE_DIR=$SA/home/.cc-memory/relay`、`NO_PROXY=localhost,127.0.0.1`、`PYTHONUTF8=1`。

Claude Code（`$SA/wt-a` で起動）:

```sh
cat > $SA/claude-mcp.json <<EOF
{"mcpServers": {"calm_sa": {"command": "uv",
  "args": ["run", "--directory", "$SA/calm", "python", "-m", "src.launcher"],
  "env": {"CALM_URL": "http://localhost:52937", "RELAY_STATE_DIR": "$SA/home/.cc-memory/relay",
          "NO_PROXY": "localhost,127.0.0.1", "PYTHONUTF8": "1"}}}}
EOF
echo '{"enabledPlugins": {"calm@calm-marketplace": false}}' > $SA/claude-settings.json
cd $SA/wt-a && claude --strict-mcp-config --mcp-config $SA/claude-mcp.json --settings $SA/claude-settings.json
```

起動したら `/mcp` に `calm_sa` だけ、`/hooks` にcalmのhookが無いことを確かめる。プラグインが切れていなければ `CLAUDE_CONFIG_DIR=$SA/claude-home` で別の設定置き場から起動し直す（ログインし直しが要る）。

Codex（`$SA/wt-b` で起動）。設定置き場ごと分ける:

```sh
mkdir -p $SA/codex-home && cp ~/.codex/auth.json $SA/codex-home/   # 無ければ CODEX_HOME を付けて codex login
cat > $SA/codex-home/config.toml <<EOF
[mcp_servers.calm_sa]
command = "uv"
args = ["run", "--directory", "$SA/calm", "python", "-m", "src.launcher"]
env = { CALM_URL = "http://localhost:52937", RELAY_STATE_DIR = "$SA/home/.cc-memory/relay", CALM_HARNESS = "codex", NO_PROXY = "localhost,127.0.0.1", PYTHONUTF8 = "1" }
EOF
cd $SA/wt-b && CODEX_HOME=$SA/codex-home codex
```

## 4. やること・見るところ

1. A（Claude Code）で試し用のトピックとアクティビティを作って `check_in`。B（Codex）も同じトピックの別のアクティビティを作って `check_in`
2. **check_in の `env.nearby_sessions`**: Bのcheck_inに、Aが `harness: claude_code`・host・作業の題・`idle_min`・`relation: near_topic` で出る
3. **get_sessions**: どちらから呼んでも2行（`harness` が `claude_code` と `codex`、`id_kind: bridge`、hostがMac miniの名前）
4. Aで `wt-a` の同じ2ファイル（例: `README.md` と `docs/spec/db-schema.md`）を少し書き換える（コミットしない）。15秒以上待って、AでCALMのツールを2回呼ぶ（1回目は作業フォルダの読み直しを始めるだけで、変更は2回目に乗る）（目印のヘッダーが乗る）
5. Bで `wt-b` の同じ2ファイルを書き換え、15秒以上待ってBでCALMのツールを1回（目印が届き、応答の外で突き合わせる）、もう1回呼ぶ。**2回目の応答の末尾**に「共有意識: Claude Codeのセッション（…）が「…」で同じファイル2件（… ほか）を変更中。…」が1回だけ出る。`structured_content.shared_awareness` にも同じもの。3回目以降は同じ組では出ない
6. Bでもう一度 `check_in` すると、名簿のAの行に `reasons`（同じファイルの重なり）が付く
7. 数え上げ・目印・知らせを直接見る:

```sh
sqlite3 $SA/trial.db "SELECT * FROM session_mark_counters ORDER BY harness, name"
sqlite3 $SA/trial.db "SELECT session_id, kind, label FROM session_marks ORDER BY session_id, kind"
sqlite3 $SA/trial.db "SELECT kind, label, delivered_at, capped_at FROM session_notes"
```

期待: `claude_code`・`codex` それぞれに `marks_written` と `cwd_read`、知らせの宛先（B、`codex`）に `matched_strong`・`notes_queued`・`notes_delivered` が載り、`write_failed`・`match_failed`・`jobs_dropped`・`deliver_failed`・`header_rejected` は無い。`cwd_unavailable` が出ていたら、launcherがCLIの作業フォルダを読めていない。

8. 見回り（試しのサーバーに向ける。書かない）:

```sh
curl -s localhost:52937/api/shared-awareness/health | python3 -m json.tool
(cd $SA/calm && .venv/bin/python scripts/patrol.py --url http://localhost:52937 --dry-run)
```

`alarms` が空で、出力の最後が「共有意識: 24時間に動いたセッション claude_code launcher1・リモート0、codex launcher1・リモート0 異常なし」。異常が挙がるかも見たいなら、片方のlauncherを目印を送らない main の版（下の `$SA/calm-main`）に差し替え、試しのサーバーを止めて `$SA/trial.db` を消してから立て直し、そのランタイムで数回ツールを呼ぶと `no_marks` が挙がる（同じランタイムの別のセッションが24時間以内に目印を持っていると挙がらない）。

## 5. 速さを測る（median / p95）

測る道具はこのブランチ（`sa-trial-kit`）の `.sa-trial/` にある `bench_toolcall.py`・`run_ab.sh`・`stats.py` を使う。手順1の後に `git clone -b sa-trial-kit https://github.com/isizono/calm.git $SA/kit` で取る。これは自前のポート（:52991）・一時の `HOME`・一時のDBでサーバーを同じプロセスに立てるので、本番にも試しのサーバーにも触らない。

```sh
git -C $SA/calm worktree add $SA/calm-main origin/main && (cd $SA/calm-main && uv sync --frozen)

# 普段に近い形: 呼び出しごとにlauncherの識別子、目印のヘッダーは付くが中身は変わらない
#（本物のlauncherは変わったとき・10分ごとにしか付けないので、これは少し悲観側）
for repo in calm-main calm; do
  BENCH_ALL_BRIDGE=1 BENCH_MARKS=1 BENCH_MARKS_STATIC=1 \
    $SA/$repo/.venv/bin/python $SA/kit/.sa-trial/bench_toolcall.py $SA/$repo 1 1000 3 | grep ^ALL
done
# 並行8セッション（3つはリモート形、1つは識別子なし）
BENCH_MARKS=1 BENCH_MARKS_STATIC=1 $SA/calm/.venv/bin/python $SA/kit/.sa-trial/bench_toolcall.py $SA/calm 8 300 3 | grep ^ALL
# 最悪側: 50回ごとに目印が変わり、毎回書き込みと突き合わせが走る
BENCH_ALL_BRIDGE=1 BENCH_MARKS=1 $SA/calm/.venv/bin/python $SA/kit/.sa-trial/bench_toolcall.py $SA/calm 8 300 3 | grep ^ALL
```

main とブランチを交互に回して差を見る。特に、極端な負荷（8セッション・目印が50回ごとに変わる）で p95 が3〜5ms遅くなる件が実機でも出るかを見たい:

```sh
SA=$SA MARKS=1 bash $SA/kit/.sa-trial/run_ab.sh normal 6 1 1000 3 $SA/calm-main $SA/calm
SA=$SA MARKS=1 bash $SA/kit/.sa-trial/run_ab.sh worst 6 8 300 3 $SA/calm-main $SA/calm
python3 $SA/kit/.sa-trial/stats.py $SA/ab2/normal.txt $SA/ab2/worst.txt
```

手元のLinuxでは1セッション×1000回で中央値 4.9ms→5.1ms、p95 6.2ms→6.7ms 程度だった。Mac miniでは他のセッションが動いていない時間に測る。

## 6. 片付け

```sh
lsof -ti tcp:52937 -sTCP:LISTEN | xargs kill
rm -rf $SA
```

最後に、4の1〜7の合否、8の health と patrol の出力、5の普段の形・並行8・最悪側の median/p95 と main との差（stats.py の出力）をまとめて書き残す。

本番の `:52837` のPID・`~/.claude/rules/cc-memory-habits.md` の更新時刻が試す前と同じことを確かめる。
