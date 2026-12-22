"""CLIのテストの共通の準備。"""
import pytest

from src.cli.core import graph


@pytest.fixture(autouse=True)
def graph_look_dots(monkeypatch: pytest.MonkeyPatch) -> None:
    """グラフの並べ方のテストは枠の無い見た目で書いてあるので、既定の枠の見た目に左右されないようにする。

    見た目ごとのテストは、その中でgraph.LOOKを差し替える。"""
    monkeypatch.setattr(graph, "LOOK", graph.DOTS)
