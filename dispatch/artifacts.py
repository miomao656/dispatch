"""Artifact collection (agent side) and JUnit summary parsing (hub side)."""
import glob
import gzip
import io
import os
import tarfile
import xml.etree.ElementTree as ET

MAX_ARTIFACT_BYTES = 25 * 1024 * 1024


def _relative_under(root, path):
    """Return a POSIX relative path if *path* resolves inside *root*."""
    real_root = os.path.realpath(root)
    real = os.path.realpath(path)
    if real != real_root and not real.startswith(real_root + os.sep):
        raise ValueError("artifact outside workspace: %s" % path)
    return os.path.relpath(real, real_root).replace(os.sep, "/")


def collect_artifacts(workspace, patterns, max_bytes=MAX_ARTIFACT_BYTES):
    """Pack matching regular files from *workspace* into a deterministic tar.gz.

    Patterns are relative globs. Directories are expanded recursively; symlinks
    are ignored and every resolved path must stay inside the workspace.
    Returns b"" when nothing matches.
    """
    root = os.path.abspath(workspace)
    selected = {}
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern or os.path.isabs(pattern):
            raise ValueError("artifact pattern must be relative: %r" % (pattern,))
        for hit in glob.glob(os.path.join(root, pattern), recursive=True):
            if os.path.islink(hit):
                continue
            if os.path.isdir(hit):
                for dirpath, dirnames, filenames in os.walk(hit, followlinks=False):
                    dirnames[:] = [name for name in dirnames
                                   if not os.path.islink(os.path.join(dirpath, name))]
                    for filename in filenames:
                        path = os.path.join(dirpath, filename)
                        if os.path.isfile(path) and not os.path.islink(path):
                            selected[_relative_under(root, path)] = path
            elif os.path.isfile(hit):
                selected[_relative_under(root, hit)] = hit
    total = sum(os.path.getsize(path) for path in selected.values())
    if total > max_bytes:
        raise ValueError("artifacts exceed %d bytes" % max_bytes)
    if not selected:
        return b""
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as archive:
            for name in sorted(selected):
                path = selected[name]
                stat = os.stat(path)
                info = tarfile.TarInfo(name)
                info.size = stat.st_size
                info.mtime = int(stat.st_mtime)
                info.mode = 0o644
                with open(path, "rb") as fh:
                    archive.addfile(info, fh)
    return buf.getvalue()


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def junit_summary(raw):
    """Parse JUnit XML bytes into counts and failed-case labels, or None."""
    upper = raw.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        return None
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return None
    suites = [node for node in root.iter() if _local(node.tag) == "testsuite"]
    if not suites:
        return None
    summary = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0,
               "passed": 0, "failed": []}
    for suite in suites:
        for key in ("tests", "failures", "errors", "skipped"):
            try:
                summary[key] += int(suite.attrib.get(key) or 0)
            except (TypeError, ValueError):
                continue
    for case in root.iter():
        if _local(case.tag) != "testcase":
            continue
        if any(_local(child.tag) in ("failure", "error") for child in case):
            name = ".".join(part for part in (case.attrib.get("classname"),
                                              case.attrib.get("name")) if part)
            if name and len(summary["failed"]) < 50:
                summary["failed"].append(name)
    summary["passed"] = max(
        0, summary["tests"] - summary["failures"] - summary["errors"] - summary["skipped"])
    return summary


def parse_bundle(data):
    """Return (file_names, junit_summary_or_None) for an artifact tar.gz."""
    files = []
    summary = None
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except (EOFError, tarfile.TarError, OSError):
        return files, summary
    try:
        with archive:
            for member in archive.getmembers():
                if not member.isfile():
                    continue
                name = member.name
                while name.startswith("./"):
                    name = name[2:]
                if not name or name.startswith("/") or ".." in name.split("/"):
                    continue
                files.append(name)
                if name.lower().endswith(".xml") and member.size <= 2 * 1024 * 1024:
                    try:
                        fh = archive.extractfile(member)
                        parsed = junit_summary(fh.read()) if fh else None
                    except (OSError, tarfile.TarError):
                        parsed = None
                    if parsed:
                        if summary is None:
                            summary = parsed
                        else:
                            summary["tests"] += parsed["tests"]
                            summary["failures"] += parsed["failures"]
                            summary["errors"] += parsed["errors"]
                            summary["skipped"] += parsed["skipped"]
                            summary["passed"] += parsed["passed"]
                            summary["failed"] = (summary["failed"] + parsed["failed"])[:50]
    except (EOFError, OSError, tarfile.TarError):
        pass
    return sorted(files), summary
