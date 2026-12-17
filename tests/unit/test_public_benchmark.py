import io
import tarfile

import pytest

from benchmarks.public.__main__ import summarize
from benchmarks.public.scan import extract


def test_static_subset_does_not_import_or_follow_links(tmp_path):
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w:gz") as archive:
        for path in ("repo/app/model.py", "repo/app/config.json", "repo/tests/test.py"):
            data = b"raise RuntimeError()"
            member = tarfile.TarInfo(path)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        link = tarfile.TarInfo("repo/app/linked.py")
        link.type = tarfile.SYMTYPE
        link.linkname = "../tests/test.py"
        archive.addfile(link)
    source.seek(0)
    digest = extract(source, "app", tmp_path)
    assert len(digest) == 64
    assert list(tmp_path.iterdir()) == [tmp_path / "model.py"]


def test_reject_parent_traversal(tmp_path):
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w:gz") as archive:
        archive.addfile(tarfile.TarInfo("repo/app/../other.py"))
    source.seek(0)
    with pytest.raises(ValueError, match="Unsafe"):
        extract(source, "app", tmp_path)


def test_public_summary_checks_parity_and_counts_only_traced_batches():
    control = {
        "traced": False,
        "response_sha256": "test",
        "requests": 2,
        "p50_ms": 1,
        "p95_ms": 2,
        "p99_ms": 4,
        "rps": 10,
    }
    traced = dict(
        control,
        traced=True,
        p95_ms=3,
        recorded=2,
        matched=0,
        unmatched=2,
        dropped=0,
        edits=0,
        bytes=42,
        mode_lane={"sync/loop": 2},
    )
    runs = [control, traced, dict(traced, p95_ms=5), control]
    result = summarize("webui-before", runs)
    assert result["p95_change_pct"] == 100
    assert result["totals"]["requests"] == 4
    assert result["totals"]["unmatched"] == 4
    with pytest.raises(ValueError, match="parity"):
        summarize("webui-before", [control, dict(traced, response_sha256="other")])
    with pytest.raises(ValueError, match="execution context"):
        summarize("webui-after", runs)
