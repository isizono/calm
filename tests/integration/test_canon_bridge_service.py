"""canon_bridge_serviceの統合テスト

CALMの記録・一覧ファイル・状態ファイルは本物を使い、canonサーバーとのやりとり
（外部境界）だけを手元の偽物に置き換える。偽物は put/delete/get の結果を覚え、
Base-Version が今の版と違えば本物のサーバーと同じく Conflict を返す。
"""
import pytest
from canon_protocol import CanonError, Conflict, Document, EditRequest, compute_version

from src.services import canon_bridge_service as canon
from src.services.material_service import add_material, get_material
from src.services.topic_service import add_topic
from tests.helpers import add_decision

TAGS = ["domain:test-canon"]


class FakeCanon:
    def __init__(self):
        self.docs: dict[str, Document] = {}
        self.puts: list[Document] = []
        self.deleted: list[str] = []
        self.edit_requests: dict[str, EditRequest] = {}
        self.closed: list[tuple[str, str, str]] = []

    def put_document(self, doc: Document) -> Document:
        key = f"{doc.space}:{doc.path}"
        current = self.docs.get(key)
        if current is not None and doc.base_version and doc.base_version != current.version:
            raise Conflict(409, "VERSION_CONFLICT", "先に変わっている")
        self.puts.append(doc)
        self.docs[key] = doc
        return doc

    def delete_document(self, space: str, path: str) -> None:
        key = f"{space}:{path}"
        if key not in self.docs:
            raise CanonError(404, "NOT_FOUND", "無い")
        del self.docs[key]
        self.deleted.append(key)

    def get_document(self, space: str, path: str) -> Document:
        return self.docs[f"{space}:{path}"]

    def get_edit_request(self, request_id: str) -> EditRequest:
        return self.edit_requests[request_id]

    def close_edit_request(self, request_id: str, status: str, note: str = "") -> EditRequest:
        self.closed.append((request_id, status, note))
        req = self.edit_requests[request_id]
        req.status = status
        return req


@pytest.fixture
def fake(temp_db, tmp_path, monkeypatch):
    monkeypatch.setenv("CALM_CANON_URL", "http://canon.invalid")
    monkeypatch.setenv("CALM_CANON_PUBLISH_LIST", str(tmp_path / "canon-publish.txt"))
    z = FakeCanon()
    monkeypatch.setattr(canon, "make_client", lambda: z)
    return z


def _write_list(tmp_path, text):
    (tmp_path / "canon-publish.txt").write_text(text, encoding="utf-8")


def _material(title="設計メモ", content="本文です"):
    r = add_material(title=title, content=content, tags=TAGS, source="test")
    assert "error" not in r
    return r["material_id"]


def _decision(text, reason):
    topic = add_topic(title="canonの話", description="canonの話", tags=TAGS)
    r = add_decision(decision=text, reason=reason, topic_id=topic["topic_id"], tags=TAGS)
    assert "error" not in r
    return r["decision_id"]


class TestPublish:
    def test_pushes_calm_records_as_readable_documents(self, fake, tmp_path):
        mid = _material(content="手順はここ")
        did = _decision(f"見出しは行ヘッダーにする（M#{mid} を参照）", "frontmatterより軽い")
        _write_list(tmp_path, f"space: team\ncalm:material:{mid} designs/memo.md\ncalm:decision:{did} decisions/header.md\n")

        report = canon.publish(client=fake)

        assert report["pushed"] == ["team:designs/memo.md", "team:decisions/header.md"]
        memo = fake.docs["team:designs/memo.md"]
        assert (memo.title, memo.body, memo.source) == ("設計メモ", "手順はここ\n", f"calm:material:{mid}")
        header = fake.docs["team:decisions/header.md"]
        # CALMの内部番号はcanonの読み手に通じないので、題名に置き換わる
        assert f"M#{mid}" not in header.body
        assert "見出しは行ヘッダーにする（設計メモ を参照）" in header.body
        assert header.body.endswith("## 理由\n\nfrontmatterより軽い\n")
        state = canon._load_state()
        assert state["team:designs/memo.md"] == {"version": memo.version, "source": f"calm:material:{mid}"}

    def test_second_run_skips_unchanged_and_sends_base_version_on_change(self, fake, tmp_path):
        from src.services.material_service import update_material

        mid = _material(content="一版目")
        _write_list(tmp_path, f"space: team\ncalm:material:{mid} memo.md\n")
        canon.publish(client=fake)
        first_version = fake.docs["team:memo.md"].version

        assert canon.publish(client=fake)["unchanged"] == 1
        assert len(fake.puts) == 1

        update_material(mid, content="二版目")
        report = canon.publish(client=fake)
        assert report["pushed"] == ["team:memo.md"]
        assert fake.puts[-1].base_version == first_version
        assert fake.docs["team:memo.md"].body == "二版目\n"

    def test_removed_line_takes_document_down(self, fake, tmp_path):
        a, b = _material(title="A"), _material(title="B")
        _write_list(tmp_path, f"space: team\ncalm:material:{a} a.md\ncalm:material:{b} b.md\n")
        canon.publish(client=fake)
        _write_list(tmp_path, f"space: team\ncalm:material:{a} a.md\n")

        report = canon.publish(client=fake)

        assert report["removed"] == ["team:b.md"]
        assert fake.deleted == ["team:b.md"]
        assert "team:b.md" not in canon._load_state()

    def test_conflict_is_reported_and_state_kept(self, fake, tmp_path):
        from src.services.material_service import update_material

        mid = _material(content="一版目")
        _write_list(tmp_path, f"space: team\ncalm:material:{mid} memo.md\n")
        canon.publish(client=fake)
        before = canon._load_state()["team:memo.md"]["version"]
        # canon側で先に変わった（担当が替わって別の人が上げた）
        fake.docs["team:memo.md"] = Document(space="team", path="memo.md", title="x", body="別の中身\n")
        update_material(mid, content="二版目")

        report = canon.publish(client=fake)

        assert report["conflicts"][0]["target"] == "team:memo.md"
        assert fake.docs["team:memo.md"].body == "別の中身\n"
        assert canon._load_state()["team:memo.md"]["version"] == before

    def test_failure_on_one_entry_keeps_what_was_already_pushed(self, fake, tmp_path, monkeypatch):
        a, b = _material(title="A"), _material(title="B")
        _write_list(tmp_path, f"space: team\ncalm:material:{a} a.md\ncalm:material:{b} b.md\n")
        real_put = fake.put_document

        def put(doc):
            if doc.path == "b.md":
                raise RuntimeError("途中で落ちた")
            return real_put(doc)

        monkeypatch.setattr(fake, "put_document", put)
        report = canon.publish(client=fake)

        assert report["pushed"] == ["team:a.md"]
        assert report["errors"][0]["target"] == "team:b.md"
        assert set(canon._load_state()) == {"team:a.md"}

    def test_conflict_with_the_same_version_counts_as_pushed(self, fake, tmp_path):
        mid = _material(content="一版目")
        _write_list(tmp_path, f"space: team\ncalm:material:{mid} memo.md\n")
        canon.publish(client=fake)
        # 前回の上げは届いていたが、状態ファイルに書く前に止まっていた
        pushed = fake.docs["team:memo.md"]
        canon._save_state({"team:memo.md": {"version": "sha256:old", "source": pushed.source}})

        report = canon.publish(client=fake)

        assert report["pushed"] == ["team:memo.md"] and not report.get("conflicts")
        assert canon._load_state()["team:memo.md"]["version"] == pushed.version

    def test_dry_run_touches_nothing(self, fake, tmp_path):
        mid = _material()
        _write_list(tmp_path, f"space: team\ncalm:material:{mid} memo.md\n")

        report = canon.publish(dry_run=True)

        assert report["pushed"] == ["team:memo.md"] and report["dry_run"] is True
        assert fake.puts == [] and canon._load_state() == {}

    def test_file_entries_use_heading_and_stay_inside_folder(self, fake, tmp_path):
        (tmp_path / "notes").mkdir()
        (tmp_path / "notes" / "onboarding.md").write_text("# はじめに\n\n最初に読む\n", encoding="utf-8")
        _write_list(tmp_path, "space: team\nfile:notes/onboarding.md\n")

        canon.publish(client=fake)

        doc = fake.docs["team:notes/onboarding.md"]
        assert (doc.title, doc.body, doc.source) == ("はじめに", "# はじめに\n\n最初に読む\n", "file:notes/onboarding.md")

    def test_missing_source_is_reported_not_deleted(self, fake, tmp_path):
        _write_list(tmp_path, "space: team\ncalm:material:999999 gone.md\n")
        report = canon.publish(client=fake)
        assert report["missing"] == ["calm:material:999999"]
        assert fake.puts == []

    def test_no_list_file_is_a_warning(self, fake, tmp_path):
        report = canon.publish(client=fake)
        assert "一覧ファイルが無い" in report["warnings"][0]


class TestEditRequests:
    def _published_material(self, fake, tmp_path, content="一版目"):
        mid = _material(content=content)
        _write_list(tmp_path, f"space: team\ncalm:material:{mid} memo.md\n")
        canon.publish(client=fake)
        return mid, fake.docs["team:memo.md"]

    def test_merge_updates_material_and_closes_request(self, fake, tmp_path):
        mid, doc = self._published_material(fake, tmp_path)
        fake.edit_requests["e1"] = EditRequest(space="team", path="memo.md", base_version=doc.version, body="直した本文\n")

        result = canon.merge_edit_request("e1")

        assert result["status"] == "merged"
        assert get_material(mid)["content"] == "直した本文\n"
        assert fake.closed == [("e1", "merged", "")]
        # 取り込んだ中身は次の上げ直しで載る
        assert canon.publish(client=fake)["pushed"] == ["team:memo.md"]
        assert fake.docs["team:memo.md"].body == "直した本文\n"

    def test_merge_refuses_material_with_internal_references(self, fake, tmp_path):
        other = _material(title="別の資材")
        mid, doc = self._published_material(fake, tmp_path, content=f"詳しくは M#{other} を見る")
        before = get_material(mid)["content"]
        fake.edit_requests["e1"] = EditRequest(space="team", path="memo.md", base_version=doc.version, body="x\n")

        result = canon.merge_edit_request("e1")

        assert result["error"]["code"] == "HAS_REFERENCES"
        assert get_material(mid)["content"] == before
        assert fake.closed == []

    def test_merge_stops_when_local_changed(self, fake, tmp_path):
        from src.services.material_service import update_material

        mid, doc = self._published_material(fake, tmp_path)
        update_material(mid, content="手元で先に直した")
        fake.edit_requests["e1"] = EditRequest(space="team", path="memo.md", base_version=doc.version, body="依頼の本文\n")

        result = canon.merge_edit_request("e1")

        assert result["error"]["code"] == "CONFLICT"
        assert get_material(mid)["content"] == "手元で先に直した"
        assert fake.closed == []

    def test_decisions_are_not_rewritten_by_merge(self, fake, tmp_path):
        did = _decision("決めたこと", "理由")
        _write_list(tmp_path, f"space: team\ncalm:decision:{did} d.md\n")
        canon.publish(client=fake)
        doc = fake.docs["team:d.md"]
        fake.edit_requests["e1"] = EditRequest(space="team", path="d.md", base_version=doc.version, body="別の決定\n")

        assert canon.merge_edit_request("e1")["error"]["code"] == "NOT_MERGEABLE"

    def test_merge_into_file(self, fake, tmp_path):
        (tmp_path / "a.md").write_text("# A\n\n古い\n", encoding="utf-8")
        _write_list(tmp_path, "space: team\nfile:a.md\n")
        canon.publish(client=fake)
        base = compute_version("A", "# A\n\n古い\n")
        fake.edit_requests["e1"] = EditRequest(space="team", path="a.md", base_version=base, body="# A\n\n新しい\n")

        assert canon.merge_edit_request("e1")["status"] == "merged"
        assert (tmp_path / "a.md").read_text(encoding="utf-8") == "# A\n\n新しい\n"


class TestPull:
    def test_pull_keeps_a_snapshot_with_version_in_source(self, fake):
        doc = Document(space="team", path="handbook/rules.md", title="ルール", body="守ること\n", editor="alice")
        fake.docs["team:handbook/rules.md"] = doc

        result = canon.pull("team", "handbook/rules.md")

        material = get_material(result["material"]["material_id"])
        assert material["source"] == f"canon:team:handbook/rules.md@{doc.version}"
        assert material["title"] == "[canon] ルール"
        assert material["content"].endswith("守ること\n")
        assert result["editor"] == "alice"


class TestRegistration:
    def test_not_registered_without_url(self, monkeypatch):
        from src.canon_tools import register_canon_tools

        monkeypatch.delenv("CALM_CANON_URL", raising=False)

        class Recorder:
            def tool(self):
                raise AssertionError("登録されてはいけない")

        assert register_canon_tools(Recorder(), start_sync=False) is False
