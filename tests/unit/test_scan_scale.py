import os
from concurrent.futures import ThreadPoolExecutor

from segretrace import scan
from segretrace.analysis.scan import _SourceCache, scan_source


def test_large_repeat_scan_invalidates_by_content(tmp_path):
    scan_source.cache_clear()
    for i in range(350):
        (tmp_path / f"source{i}.py").write_text("db.execute('x')" if i % 2 else "pass")
    first = scan(tmp_path)
    assert first == scan(tmp_path)
    assert scan_source.cache_info().hits == 350
    assert len({s.id for s in first.sites}) == 175
    changed = tmp_path / "source1.py"
    before = changed.stat()
    changed.write_text("db.execute('y')")
    os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns))
    new = scan(tmp_path)
    assert scan_source.cache_info().misses == 351
    assert len({s.id for s in first.sites} - {s.id for s in new.sites}) == 1


def test_site_and_file_capacity():
    cache = _SourceCache(maxsize=3, max_sites=2)
    assert len(cache("x", b"c.execute(); c.commit(); c.rollback()")) == 3
    assert not cache.cache_info().currsize
    for i in range(5):
        cache(str(i), b"pass")
    assert cache.cache_info().currsize == 3
    for i in range(3):
        cache(str(i), b"c.commit()")
    assert cache.cache_info().currsize == 2


def test_concurrent_cache_misses_and_nested_calls():
    cache = _SourceCache()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: cache("x", b"other.log(c.execute('a'))"), range(64)))
    assert cache.cache_info().currsize == 1
    assert all(r == results[0] and r[0].method == "execute" for r in results)


def test_fast_path_preserves_errors_unicode_and_file_order(tmp_path):
    (tmp_path / "bad.py").write_bytes(b"def (")
    (tmp_path / "z.py").write_text("c.ｅｘｅｃｕｔｅ('sql')")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.py").write_text("c. execute('q')")
    (tmp_path / "link.py").symlink_to(tmp_path / "z.py")
    (tmp_path / "cycle").symlink_to(tmp_path, target_is_directory=True)
    result = scan(tmp_path)
    assert result.files == 3 and result.diagnostics == ("bad.py: SyntaxError",)
    assert [(s.path, s.method) for s in result.sites] == [
        ("z.py", "execute"),
        ("sub/a.py", "execute"),
    ]
