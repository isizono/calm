"""テスト用の起動口: 資材を書く途中でプロセスごと落ちるCALMのHTTPサーバー。

argv: ポート。環境変数 DIE_FILE のファイルに before / after があれば、それを消してから、資材の
保存の前 / 確定した後（返事を返す前）に落ちる。embeddingサーバーは外部境界なので切る。
"""
import os
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import src.http_config as http_config  # noqa: E402

http_config.HTTP_PORT = int(sys.argv[1])

import src.services.embedding_service as emb  # noqa: E402
import src.services.material_service as material_service  # noqa: E402

emb._is_server_running = lambda: False
emb._start_server = lambda: None
emb._backfill_done = True


def _die_at(moment, original):
    def wrapped(*args, **kwargs):
        die = Path(os.environ["DIE_FILE"])
        if die.exists() and die.read_text() == moment:
            die.unlink()
            os._exit(9)
        return original(*args, **kwargs)

    return wrapped


material_service._add_material_with_conn = _die_at("before", material_service._add_material_with_conn)
material_service.generate_and_store_embedding = _die_at("after", material_service.generate_and_store_embedding)

sys.argv = ["src.main", "--transport", "http"]
runpy.run_module("src.main", run_name="__main__", alter_sys=True)
