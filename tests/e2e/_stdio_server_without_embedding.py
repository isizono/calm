"""テスト用の起動口: embeddingサーバーへの接続と起動だけを切って、stdioのCALMサーバーを動かす。

embeddingサーバーは外部境界（docs/spec/test-convention.md §1）。切らないと、手元では
動いている本物のembeddingサーバーに繋ぎ、CIではモデルを読み込むサーバーを起こしに行く。
それ以外は `python -m src.main` と同じ経路で起動する。
"""
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import src.services.embedding_service as emb  # noqa: E402

emb._is_server_running = lambda: False
emb._start_server = lambda: None
emb._backfill_done = True

sys.argv = ["src.main"]
runpy.run_module("src.main", run_name="__main__", alter_sys=True)
