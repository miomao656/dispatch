import io
import tarfile

import pytest

from dispatch import artifacts

JUNIT = b"""<?xml version="1.0"?>
<testsuites>
  <testsuite name="unit" tests="3" failures="1" errors="1" skipped="1">
    <testcase classname="pkg.A" name="ok"/>
    <testcase classname="pkg.A" name="bad"><failure message="boom"/></testcase>
    <testcase classname="pkg.B" name="err"><error/></testcase>
  </testsuite>
</testsuites>
"""


def _bundle(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_collect_artifacts_patterns_dirs_and_empty(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "junit.xml").write_text("<testsuite/>")
    (ws / "reports").mkdir()
    (ws / "reports" / "cover.xml").write_text("<testsuite/>")
    (ws / "ignored.txt").write_text("no")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (ws / "outside").symlink_to(outside)
    bundle = artifacts.collect_artifacts(
        str(ws), ["junit.xml", "reports", "outside", "missing*"])
    assert bundle
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as archive:
        assert sorted(archive.getnames()) == ["junit.xml", "reports/cover.xml"]
    assert artifacts.collect_artifacts(str(ws), ["missing*"]) == b""


def test_collect_artifacts_validation_and_limits(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "big.txt").write_text("x" * 20)
    (tmp_path / "outside.txt").write_text("x")
    for pattern in (["/abs"], [""], [123]):
        with pytest.raises(ValueError):
            artifacts.collect_artifacts(str(ws), pattern)
    with pytest.raises(ValueError):
        artifacts.collect_artifacts(str(ws), ["../outside.txt"])
    with pytest.raises(ValueError):
        artifacts.collect_artifacts(str(ws), ["big.txt"], max_bytes=5)


def test_junit_summary_counts_and_failures():
    summary = artifacts.junit_summary(JUNIT)
    assert summary == {
        "tests": 3, "failures": 1, "errors": 1, "skipped": 1, "passed": 0,
        "failed": ["pkg.A.bad", "pkg.B.err"],
    }
    assert artifacts.junit_summary(b"not xml") is None
    assert artifacts.junit_summary(b"<root/>") is None
    weird = b'<testsuite tests="x" failures="1"><testcase name="t"><failure/></testcase></testsuite>'
    assert artifacts.junit_summary(weird)["tests"] == 0


def test_parse_bundle_files_junit_merge_and_invalid():
    files, summary = artifacts.parse_bundle(b"not a tarball")
    assert files == [] and summary is None
    other = b'<testsuite tests="2" failures="0"><testcase name="a"/></testsuite>'
    data = _bundle({
        "./junit.xml": JUNIT,
        "more.xml": other,
        "broken.xml": b"<bad",
        "notes.txt": b"hi",
        "../evil": b"x",
        "/abs": b"x",
    })
    files, summary = artifacts.parse_bundle(data)
    assert "junit.xml" in files and "more.xml" in files
    assert "../evil" not in files and "/abs" not in files
    assert summary["tests"] == 5
    assert summary["failures"] == 1 and summary["errors"] == 1
    assert summary["failed"] == ["pkg.A.bad", "pkg.B.err"]


def test_parse_bundle_skips_directories_and_survives_unreadable_members(monkeypatch):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        directory = tarfile.TarInfo("reports")
        directory.type = tarfile.DIRTYPE
        archive.addfile(directory)
    files, summary = artifacts.parse_bundle(buf.getvalue())
    assert files == [] and summary is None

    class FakeArchive:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def getmembers(self):
            return [type("M", (), {"isfile": lambda self: True, "name": "junit.xml",
                                   "size": 10})()]

        def extractfile(self, member):
            raise OSError("gone")

    monkeypatch.setattr(artifacts.tarfile, "open", lambda *a, **k: FakeArchive())
    assert artifacts.parse_bundle(b"fake") == (["junit.xml"], None)


def test_artifacts_are_byte_deterministic(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    (work / "a.txt").write_text("hello")
    first = artifacts.collect_artifacts(str(work), ["a.txt"])
    second = artifacts.collect_artifacts(str(work), ["a.txt"])
    assert first == second


def test_junit_rejects_doctype_and_entities():
    malicious = (b'<!DOCTYPE x [<!ENTITY a "aaaaaaaaaa">]><testsuite tests="1">'
                 b"<testcase name='&a;'/></testsuite>")
    assert artifacts.junit_summary(malicious) is None


def test_parse_bundle_tolerates_archive_read_errors(monkeypatch):
    class BrokenArchive:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def getmembers(self):
            raise EOFError("truncated")

    monkeypatch.setattr(artifacts.tarfile, "open", lambda *a, **k: BrokenArchive())
    assert artifacts.parse_bundle(b"fake") == ([], None)
