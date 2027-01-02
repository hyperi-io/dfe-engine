#  Project:      dfe-engine
#  File:         tests/unit/test_delete_marks.py
#  Purpose:      What counts as a delete's mark, and that one is on disk before the delete
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import os
import stat
from pathlib import Path

import pytest

from dfe_engine import delete_marks as delete_marks_module
from dfe_engine.delete_marks import DeleteMarks, MarkNotStoredError, SavedObjectsLeftError


def _junk(records: Path) -> None:
    """Everything that can turn up in the marks folder and is no mark."""
    folder = records / ".deleting"
    folder.mkdir(exist_ok=True)
    (folder / ".nfs0001").touch()
    (folder / "Folder").mkdir()
    (folder / "Bad").write_bytes(b"\xff\xfe")
    (folder / "Link").symlink_to(records / "nowhere")
    (folder / "Sealed").touch()
    (folder / "Sealed").chmod(0)


@pytest.fixture
def marks(tmp_path: Path):
    marks = DeleteMarks(tmp_path)
    with marks.marking("acme", ["t-acme"]):
        pass
    _junk(tmp_path)
    yield marks
    (tmp_path / ".deleting" / "Sealed").chmod(0o600)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of any mode")
def test_only_a_mark_is_listed_and_each_other_entry_is_logged_once(marks, monkeypatch):
    warned: list[str] = []
    errors: list[str] = []
    for level, seen in (("warning", warned), ("error", errors)):
        monkeypatch.setattr(
            delete_marks_module.logger,
            level,
            lambda _message, seen=seen, **fields: seen.append(Path(fields["path"]).name),
        )

    for _ in range(2):
        assert marks.names() == ["acme"]
        # A record's name holds that record, whatever became of the file.
        assert marks.claimed({"t-acme"}) == ["acme"]
        assert marks.claimed({"Bad"}) == ["Bad"]
        assert marks.claimed({"Sealed", "Folder", "Link", "gamma"}) == ["Folder", "Link", "Sealed"]

    assert warned == [".nfs0001"]
    assert sorted(errors) == ["Bad", "Folder", "Link", "Sealed"]
    for name in ("Folder", "Bad", "Sealed", "Link"):
        with pytest.raises(SavedObjectsLeftError), marks.held(name):
            pass
    with marks.held(".nfs0001") as lines:
        assert lines is None


def test_a_mark_and_its_folder_are_synced(tmp_path: Path, monkeypatch):
    synced: list[bool] = []
    real = os.fsync

    def fsync(fd: int) -> None:
        synced.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)

    with DeleteMarks(tmp_path).marking("acme"):
        assert False in synced
        assert True in synced


def test_a_mark_the_disk_will_not_sync_stops_the_delete(tmp_path: Path, monkeypatch):
    def fsync(_fd: int) -> None:
        raise OSError(5, "I/O error")

    monkeypatch.setattr(os, "fsync", fsync)

    with pytest.raises(MarkNotStoredError), DeleteMarks(tmp_path).marking("acme"):
        pass


@pytest.mark.parametrize(
    ("stored", "added", "noted"),
    [
        ("t-one", "t-two", ["t-one", "t-two"]),
        ("t-one\n", "t-two", ["t-one", "t-two"]),
        ("", "a\u2028b", ["a\u2028b"]),
        ("a\u2029b\n", "a\x85b", ["a\u2029b", "a\x85b"]),
    ],
    ids=["no trailing newline", "terminated", "line separator", "next line"],
)
def test_each_noted_id_stays_one_line(tmp_path: Path, stored, added, noted):
    marks = DeleteMarks(tmp_path)
    (tmp_path / ".deleting").mkdir()
    (tmp_path / ".deleting" / "acme").write_text(stored, encoding="utf-8")

    with marks.marking("acme", [added]):
        pass

    with marks.held("acme") as lines:
        assert lines == noted
    assert marks.claimed({noted[-1]}) == ["acme"]


def test_a_mark_that_cannot_be_read_is_not_added_to(tmp_path: Path):
    marks = DeleteMarks(tmp_path)
    path = tmp_path / ".deleting" / "acme"
    path.parent.mkdir()
    path.write_bytes(b"t-\xff\n")

    with pytest.raises(SavedObjectsLeftError), marks.marking("acme", ["t-two"]):
        pass

    assert path.read_bytes() == b"t-\xff\n"


def test_a_broken_link_holds_its_name(tmp_path: Path):
    marks = DeleteMarks(tmp_path)
    (tmp_path / ".deleting").mkdir()
    (tmp_path / ".deleting" / "acme").symlink_to(tmp_path / "nowhere")

    assert marks.holds("acme")


def test_a_mark_broken_again_is_logged_again(tmp_path: Path, monkeypatch):
    errors: list[str] = []
    monkeypatch.setattr(
        delete_marks_module.logger, "error", lambda _message, **fields: errors.append("")
    )
    marks = DeleteMarks(tmp_path)
    path = tmp_path / ".deleting" / "acme"
    path.parent.mkdir()

    for content in (b"\xff", b"t-one\n", b"\xff"):
        path.write_bytes(content)
        marks.names()

    assert len(errors) == 2


def test_a_folder_that_cannot_be_listed_holds_every_name(tmp_path: Path, monkeypatch):
    marks = DeleteMarks(tmp_path)
    with marks.marking("gone", ["t-gone"]):
        pass

    errors: list[str] = []
    monkeypatch.setattr(
        delete_marks_module.logger, "error", lambda _message, **fields: errors.append("")
    )

    def refuse(_path):
        raise PermissionError

    for _ in range(2):
        with monkeypatch.context() as patched:
            patched.setattr(os, "listdir", refuse)
            for read in (marks.names, lambda: marks.claimed({"new"}), marks.require_readable):
                with pytest.raises(SavedObjectsLeftError, match="can't be read"):
                    read()
        assert marks.names() == ["gone"]

    assert len(errors) == 2
