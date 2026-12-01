# 利用状況の集計

`scripts/usage_metrics.py` は、Claude Codeのtranscriptを読んで、CALMがどれだけ使われたかを日ごとに記録する。標準ライブラリだけで動き（Python 3.9以上）、CALMを入れていないマシンでもファイル1つをコピーすれば使える。

## 何を数えるか

入力は `~/.claude/projects/` 配下の `*.jsonl` である（`CLAUDE_CONFIG_DIR` を設定していればその配下の `projects/`。`--projects-dir` で変更できる）。

| 項目 | 数え方 |
| --- | --- |
| 経路 | ツール名の接頭辞で分ける。`mcp__plugin_calm_calm__` はplugin、`mcp__claude_ai_calm__` はconnector（claude.aiのコネクタ）、`mcp__calm__` はdirect（`claude mcp add` で直接登録した場合） |
| 呼び出し | 同じtool_use idは1回だけ数える。resume・forkで新しいファイルに写った履歴も1回になる |
| check_in・add_activity | 短い名前がそれぞれの呼び出し。どちらかを呼べばcheck-in済みとみなす（Stop hookと同じ） |
| 日付 | 行の時刻をローカル日付に直す |
| 人間ターン | 人間の入力と印が付いたuser行。ツール結果・通知・他セッションからの発話・skill展開は入らない。利用者が打ったskillのスラッシュコマンドは1回に数える。ローカルコマンドの出力は数えない |
| 記録役セッション | 裏で会話を記録するために起動されるセッション。作業ディレクトリの末尾が `recorder_runs/_cwd` の行を持つもの。対話・非対話のどちらにも含めない |
| 対話セッション | その日までに人間ターンがあり、記録役でもbgでも `claude -p`・SDKでもないセッション |
| 非対話セッション | その日に活動があった残りのセッション |
| サブエージェント | `subagents/` 配下の呼び出し。対話セッションの本体には含めない |

bgと `claude -p` は起動時の指示にも人間の入力の印が付くため、印の有無ではなくセッションの種類で非対話に分ける。非対話・記録役のセッションの人間ターンは数えない。記録役は起動時の指示に人間の入力の印が付き、起動の形も対話と同じため、作業ディレクトリで分ける。

## 限界

- 作業中に割り込んで送った発話の多くはuser行として残らないため、人間ターンは実際より少ない。
- bgセッションに後から人が入って打った発話も、非対話として扱う。
- 記録役以外で、対話の画面を別のプログラムが起動して指示を渡した場合は、人間の入力と区別できないことがある。
- claude.aiのWeb・スマホからの利用はtranscriptに出ない。リモートサーバーを動かしているマシンでは `--remote-log <ログのパス>` で呼び出し行数を数えられる。
  - ログの行に日付が無いため、前回の実行からの増分を実行した日に計上する。
  - 初回は現在の末尾を基準にするだけで、それ以前の行は数えない。読み取り位置のファイルが壊れていた場合も同じで、終了コードは1になる。
  - 日次の記録を書いた後、読み取り位置を保存する前に失敗すると、次の実行で同じ増分を二重に数える。
  - Claude Codeのコネクタ経由の呼び出しも同じログに載るため、connectorの件数と重なる。
- 遡って数えた期間は、削除済みのtranscriptの分だけ少ない。計測を始めた日の前後を比べるときは注意する。
- transcriptは既定で30日ほどで消える。消えた後に計算し直して値が減る日は、記録済みの行を残す。
- 経路別の比率は呼び出し回数の比であり、利用者数や作業量の比ではない。

## 出力

置き場所は既定で `~/.local/share/calm-usage/`（`--out-dir`）である。`<ラベル>` は `--label`（既定 `local`）で、複数のマシンの結果を並べるときに分ける。

- `daily-<ラベル>.jsonl` — 1日1行。この記録が正である。
- `summary-<ラベル>.md` — 直近7日と全期間の経路別比率、直近60日の日ごとの表。
- `remote-log-state-<ラベル>.json` — `--remote-log` を使うときの読み取り位置。

`daily-<ラベル>.jsonl` に壊れた行があると、ファイル名と行番号を標準エラーに出し、何も書き換えずに終了コード1で終わる。

出力には会話の本文・題名・作業ディレクトリ・セッションidを含めない。`--per-session` を付けたときだけ、セッションidの先頭8字ごとの件数を標準出力に出す。

初回は直近30日を計算し、2回目以降は直近3日だけを計算し直す（`--days` で変更できる）。実行できなかった日があれば、最後に記録した日まで遡る。活動の無い日の行は作らない。当日の行は途中経過で `partial` が `true` になり、後の実行で確定する。

### 1行の項目

| 項目 | 意味 |
| --- | --- |
| `sessions` | 対話・非対話・記録役のセッション数 |
| `human_turns` | 対話セッションの人間ターン数 |
| `interactive` | 対話セッション本体の、経路ごとの呼び出し数・check_in数・add_activity数・使ったセッション数。比率を比べるときの主な値 |
| `noninteractive`・`recorder` | 非対話・記録役のセッションの分（サブエージェント込み、`all` の内数） |
| `all` | 非対話・記録役・サブエージェントを含む全体 |
| `subagent` | サブエージェントの分（`all` の内数） |
| `interactive_checkin_ratio` | その日の対話セッションのうち、その日までにcheck_inかadd_activityを呼んだものの割合 |
| `interactive_calls_median` | 対話1セッションあたりの、その日の呼び出し数の中央値（0件のセッションを含む） |
| `bad_lines` | その実行で読めなかった行の総数（日ごとの値ではない） |
| `remote_log_calls` | リモートサーバーのログの増分。数えていなければ `null` |

## CALMの資材に写す

CALMが動いているマシンでは、summaryの内容で資材1本の本文を丸ごと置き換えられる。先に題名を「CALM利用状況の日次集計」にした資材を作り、そのidを渡す。

```sh
python3 usage_metrics.py --post-material <資材のid> --calm-url http://127.0.0.1:52837/mcp
```

資材の題名が想定（`--post-title`）と違う場合は書き込まない。書き込みに失敗しても手元の集計は残り、終了コードは2になる。書くのは1台に限る（複数のマシンが同じ資材に書くと互いに上書きする）。

## 定期実行

`scripts/usage_metrics.py` を任意の場所にコピーし、1日1回実行する。以下の `<...>` は絶対パスに置き換える。リモートログの増分は実行した日に計上するため、日付が変わる少し前の時刻が望ましい。

### macOS（launchd）

`~/Library/LaunchAgents/local.calm-usage.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.calm-usage</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string><スクリプトを置いたディレクトリ>/usage_metrics.py</string>
    <!-- 必要なら --label、--remote-log、--post-material などを1引数ずつ足す -->
  </array>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>23</integer><key>Minute</key><integer>50</integer></dict>
  <key>StandardOutPath</key><string><ログを置くディレクトリ>/calm-usage.log</string>
  <key>StandardErrorPath</key><string><ログを置くディレクトリ>/calm-usage.log</string>
</dict>
</plist>
```

launchdはシェルの環境変数を引き継がない。`CLAUDE_CONFIG_DIR` を使っている場合は `--projects-dir` で指定する。

```sh
# 登録
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.calm-usage.plist
# 今すぐ1回実行
launchctl kickstart gui/$(id -u)/local.calm-usage
# 外す
launchctl bootout gui/$(id -u)/local.calm-usage
rm ~/Library/LaunchAgents/local.calm-usage.plist
```

### Linux（systemd --user）

`~/.config/systemd/user/calm-usage.service`:

```ini
[Unit]
Description=CALM usage metrics

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 <スクリプトを置いたディレクトリ>/usage_metrics.py
```

`~/.config/systemd/user/calm-usage.timer`:

```ini
[Unit]
Description=Run CALM usage metrics daily

[Timer]
OnCalendar=*-*-* 23:50:00
Persistent=true

[Install]
WantedBy=timers.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now calm-usage.timer
loginctl enable-linger          # ログアウト中も実行する
systemctl --user start calm-usage.service   # 今すぐ1回実行
journalctl --user -u calm-usage.service     # 出力を見る
systemctl --user disable --now calm-usage.timer   # 外す
```
