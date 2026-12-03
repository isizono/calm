# ワークフロー点検の日次ジョブ（雛形）

`scripts/audit_workflow_daily.py --record` を毎日1回動かすための定義の雛形です。リポジトリに置いてあるだけで、どこにも登録されません。

ジョブは、その機械で動いているローカルのCALMサーバーを呼びます。サーバーが動いていない機械では終了コード2で終わり、何も書きません。CALMの記録が別の機械にあるときは、その機械で動かしてください。

`@CALM_ROOT@`（`.venv` のあるcalmのチェックアウト）と `@HOME@` を絶対パスに置き換えて使います。登録は人が行います。

macOS（launchd）:

```sh
sed -e "s#@CALM_ROOT@#$PWD#g" -e "s#@HOME@#$HOME#g" ops/workflow-audit/com.calm.workflow-audit.plist \
  > ~/Library/LaunchAgents/com.calm.workflow-audit.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.calm.workflow-audit.plist
```

Linux（systemdのユーザーユニット）:

```sh
sed "s#@CALM_ROOT@#$PWD#g" ops/workflow-audit/calm-workflow-audit.service \
  > ~/.config/systemd/user/calm-workflow-audit.service
cp ops/workflow-audit/calm-workflow-audit.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now calm-workflow-audit.timer
```
