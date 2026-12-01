"""src/infra/model_routes.py の単体テスト。

設定ファイルは実ファイルをtmp_pathに書いて読ませる。場所の差し替えは
環境変数CALM_MODEL_ROUTES（外部境界）で行う。
"""
import json
import os
import sys

import pytest

from src.infra import model_routes as mr


@pytest.fixture
def routes_file(tmp_path, monkeypatch):
    path = tmp_path / "model-routes.json"
    monkeypatch.setenv("CALM_MODEL_ROUTES", str(path))

    def _write(data, mode=0o600):
        text = data if isinstance(data, str) else json.dumps(data)
        path.write_text(text, encoding="utf-8")
        os.chmod(path, mode)
        return path

    return _write


_posix_only = pytest.mark.skipif(sys.platform == "win32", reason="権限の検査はPOSIXのみ")


class TestLoadRoute:
    def test_missing_file_gives_defaults_for_every_known_route(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CALM_MODEL_ROUTES", str(tmp_path / "absent.json"))

        for name, model in mr.DEFAULT_MODELS.items():
            route = mr.load_route(name)
            assert (route.model, route.env, route.source) == (model, {}, "default")

    def test_missing_file_rejects_unknown_route(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CALM_MODEL_ROUTES", str(tmp_path / "absent.json"))

        with pytest.raises(mr.ModelRouteError, match="'cheap'"):
            mr.load_route("cheap")

    def test_entry_is_used_as_written(self, routes_file):
        path = routes_file(
            {"routes": {"simple": {"model": "glm-5.3", "env": {"ANTHROPIC_BASE_URL": "https://api.example.test"}}}}
        )

        route = mr.load_route("simple")

        assert route == mr.Route(
            name="simple",
            model="glm-5.3",
            env={"ANTHROPIC_BASE_URL": "https://api.example.test"},
            source=str(path),
        )

    def test_entry_without_model_keeps_default_model(self, routes_file):
        """envだけ足した欄で、既定のモデル（記録役ならsonnet）を失わない。"""
        routes_file({"routes": {"recorder": {"env": {"ANTHROPIC_BASE_URL": "http://gw.example.test"}}}})

        route = mr.load_route("recorder")

        assert (route.model, route.env) == ("sonnet", {"ANTHROPIC_BASE_URL": "http://gw.example.test"})

    def test_explicit_null_model_means_no_model_flag(self, routes_file):
        routes_file({"routes": {"simple": {"model": None}}})

        assert mr.load_route("simple").model is None

    def test_custom_route_without_model_has_no_model(self, routes_file):
        routes_file({"routes": {"vision": {}}})

        assert mr.load_route("vision").model is None

    def test_route_absent_from_file_falls_back_to_default(self, routes_file):
        routes_file({"routes": {"simple": {"model": "local"}}})

        route = mr.load_route("recorder")

        assert (route.model, route.source) == ("sonnet", "default")

    def test_custom_route_name_from_file(self, routes_file):
        routes_file({"routes": {"vision": {"model": "qwen3-vl"}}})

        assert mr.load_route("vision").model == "qwen3-vl"

    @pytest.mark.parametrize(
        ("content", "fragment"),
        [
            ("{broken", "JSONとして読めない"),
            ("[]", "最上位はオブジェクト"),
            ({"routes": []}, "routes はオブジェクト"),
            ({"routes": {"simple": "haiku"}}, "routes.simple はオブジェクト"),
            ({"routes": {"simple": {"modle": "haiku"}}}, "知らない項目"),
            ({"routes": {"simple": {"model": ""}}}, "空でない文字列"),
            ({"routes": {"simple": {"env": ["A"]}}}, "env はオブジェクト"),
            ({"routes": {"simple": {"env": {"base-url": "x"}}}}, "環境変数名でない"),
            ({"routes": {"simple": {"env": {"ANTHROPIC_BASE_URL": 1}}}}, "文字列で書く"),
        ],
    )
    def test_malformed_file_is_an_error_not_a_silent_default(self, routes_file, content, fragment):
        """壊れた設定で黙って既定に戻ると、ローカルへ向けたつもりの層がClaudeで動き続ける。"""
        routes_file(content)

        with pytest.raises(mr.ModelRouteError, match=fragment):
            mr.load_route("simple")

    @_posix_only
    def test_env_in_group_readable_file_is_refused(self, routes_file):
        routes_file({"routes": {"simple": {"env": {"ANTHROPIC_AUTH_TOKEN": "secret"}}}}, mode=0o644)

        with pytest.raises(mr.ModelRouteError, match="chmod 600"):
            mr.load_route("simple")

    @_posix_only
    def test_model_only_entry_is_fine_in_group_readable_file(self, routes_file):
        routes_file({"routes": {"simple": {"model": "haiku"}}}, mode=0o644)

        assert mr.load_route("simple").model == "haiku"


class TestSettingsWithEnv:
    def test_adds_env_and_keeps_existing_keys(self):
        settings = {"hooks": {"Stop": []}, "env": {"KEEP": "1", "ANTHROPIC_BASE_URL": "old"}}
        route = mr.Route(name="recorder", model=None, env={"ANTHROPIC_BASE_URL": "new"})

        merged = mr.settings_with_env(settings, route)

        assert merged == {"hooks": {"Stop": []}, "env": {"KEEP": "1", "ANTHROPIC_BASE_URL": "new"}}
        assert settings["env"]["ANTHROPIC_BASE_URL"] == "old"

    def test_empty_env_returns_settings_unchanged(self):
        settings = {"hooks": {}}

        assert mr.settings_with_env(settings, mr.Route(name="recorder", model="sonnet")) == {"hooks": {}}


class TestModelArgs:
    def test_model_flag_only_when_model_is_set(self):
        assert mr.model_args(mr.Route(name="hard", model="fable")) == ["--model", "fable"]
        assert mr.model_args(mr.Route(name="normal", model=None)) == []
