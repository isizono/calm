"""アクティビティ一覧の行の整形（format_readable_id）の単体テスト。"""
from src.services.dashboard_service import format_readable_id


def test_format_readable_id_normal():
    """title 付きの readable 形式が組み立てられる"""
    assert format_readable_id(789, "[作業] something") == "#789 [作業] something"


def test_format_readable_id_missing_title():
    """title=None の場合は #NNN のみ"""
    assert format_readable_id(100, None) == "#100"


def test_format_readable_id_empty_title():
    """title="" の場合は #NNN のみ"""
    assert format_readable_id(200, "") == "#200"
