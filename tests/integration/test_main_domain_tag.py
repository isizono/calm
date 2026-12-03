"""src/main.py の記録を書くツールが、入口で `domain:` タグを求めることのテスト

domain: の判定（tag_service.require_domain_tag）はサービス層ではなくツールの入口で行う
（サーバー自身が作る記録を通すため）。サービスは domain の無いタグも受け付けるので、
入口で呼び忘れると素通りになる。各ツールを src.main から呼び、domain の無いタグで
DOMAIN_TAG_REQUIRED が返り何も書かれないこと、domain を足せば同じ呼び出しが通ることを確かめる。
"""
import pytest

from src.db import get_connection
from src.services.activity_service import add_activity as _svc_add_activity
from src.services.material_service import add_material as _svc_add_material
from src.services.tag_service import _injected_tags

# domain だけが欠けたタグ（intent: はアクティビティの必須を満たす）
_NO_DOMAIN = ["intent:discuss", "entry-check"]


@pytest.fixture(autouse=True)
def _setup(temp_db, disable_embedding):
    _injected_tags.clear()
    yield


def _count(table: str, title: str) -> int:
    conn = get_connection()
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE title = ?", (title,)).fetchone()[0]
    finally:
        conn.close()


def _tag_names(junction: str, column: str, entity_id: int) -> set[str]:
    conn = get_connection()
    try:
        rows = conn.execute(
            f"SELECT t.namespace, t.name FROM {junction} x JOIN tags t ON t.id = x.tag_id WHERE x.{column} = ?",
            (entity_id,),
        ).fetchall()
    finally:
        conn.close()
    return {f"{ns}:{name}" if ns else name for ns, name in rows}


def test_add_topic_rejects_tags_without_domain_at_entry():
    from src.main import add_topic

    result = add_topic(title="入口のdomain検査topic", description="説明", tags=_NO_DOMAIN)

    assert result["error"]["code"] == "DOMAIN_TAG_REQUIRED"
    assert _count("discussion_topics", "入口のdomain検査topic") == 0
    ok = add_topic(title="入口のdomain検査topic", description="説明", tags=[*_NO_DOMAIN, "domain:test"])
    assert "error" not in ok, ok
    assert _count("discussion_topics", "入口のdomain検査topic") == 1


def test_add_activity_rejects_tags_without_domain_at_entry():
    from src.main import add_activity

    result = add_activity(title="入口のdomain検査act", description="説明", tags=_NO_DOMAIN, check_in=False)

    assert result["error"]["code"] == "DOMAIN_TAG_REQUIRED"
    assert _count("activities", "入口のdomain検査act") == 0
    ok = add_activity(
        title="入口のdomain検査act", description="説明", tags=[*_NO_DOMAIN, "domain:test"], check_in=False
    )
    assert "error" not in ok, ok
    assert _count("activities", "入口のdomain検査act") == 1


def test_add_material_rejects_tags_without_domain_at_entry():
    from src.main import add_material

    result = add_material(title="入口のdomain検査mat", content="本文", tags=_NO_DOMAIN, source="test")

    assert result["error"]["code"] == "DOMAIN_TAG_REQUIRED"
    assert _count("materials", "入口のdomain検査mat") == 0
    ok = add_material(title="入口のdomain検査mat", content="本文", tags=[*_NO_DOMAIN, "domain:test"], source="test")
    assert "error" not in ok, ok
    assert _count("materials", "入口のdomain検査mat") == 1


def test_update_activity_rejects_dropping_domain_at_entry():
    from src.main import update_activity

    activity_id = _svc_add_activity(
        title="domainを外すact", description="説明", tags=["domain:test", "intent:discuss"], check_in=False
    )["activity_id"]

    result = update_activity(activity_id, tags=_NO_DOMAIN)

    assert result["error"]["code"] == "DOMAIN_TAG_REQUIRED"
    assert _tag_names("activity_tags", "activity_id", activity_id) == {"domain:test", "intent:discuss"}


def test_update_material_rejects_dropping_domain_at_entry():
    from src.main import update_material

    material_id = _svc_add_material(
        title="domainを外すmat", content="本文", tags=["domain:test"], source="test"
    )["material_id"]

    result = update_material(material_id, tags=["entry-check"])

    assert result["error"]["code"] == "DOMAIN_TAG_REQUIRED"
    assert _tag_names("material_tags", "material_id", material_id) == {"domain:test"}


@pytest.mark.parametrize("empty_tags", [[], ["  "]])
def test_update_activity_empty_replacement_on_legacy_record_is_rejected(empty_tags):
    """domain の無い古い記録への空の全置換は、入口の domain 検査を通っても下流の TAGS_REQUIRED で拒否される"""
    from src.main import update_activity

    # サービスを直接呼んで domain の無い古い記録を作る（入口の検査より前に作られた記録を模す）
    activity_id = _svc_add_activity(
        title="domainの無い古いact", description="説明", tags=["intent:discuss", "legacy"], check_in=False
    )["activity_id"]

    result = update_activity(activity_id, tags=empty_tags, title="題を変える")

    assert result["error"]["code"] == "TAGS_REQUIRED"
    assert _tag_names("activity_tags", "activity_id", activity_id) == {"intent:discuss", "legacy"}
    assert _count("activities", "題を変える") == 0


@pytest.mark.parametrize("empty_tags", [[], ["  "]])
def test_update_material_empty_replacement_on_legacy_record_is_rejected(empty_tags):
    """domain の無い古い資材への空の全置換も、下流の TAGS_REQUIRED で拒否され、タグも本文も変わらない"""
    from src.main import update_material

    material_id = _svc_add_material(
        title="domainの無い古いmat", content="本文", tags=["legacy"], source="test"
    )["material_id"]

    result = update_material(material_id, tags=empty_tags, content="書き換え")

    assert result["error"]["code"] == "TAGS_REQUIRED"
    assert _tag_names("material_tags", "material_id", material_id) == {"legacy"}
    conn = get_connection()
    try:
        assert conn.execute("SELECT content FROM materials WHERE id = ?", (material_id,)).fetchone()[0] == "本文"
    finally:
        conn.close()
