import io
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from UnityPy.environment import Environment


def sample_archive():
    stream = io.BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
        # A ZIP can list part two first and may legitimately start at part one.
        archive.writestr("path/data.split2", b"second")
        archive.writestr("path/data.split1", b"first")
    return stream


def test_zip_reads_split_files_and_keeps_caller_stream_open():
    with sample_archive() as stream:
        env = Environment()
        env.load_zip_file(stream)
        assert not stream.closed
        assert env.files["path/data"].bytes == b"firstsecond"


@pytest.mark.parametrize("owns_stream", [True, False])
def test_zip_load_failure_only_closes_internally_opened_stream(monkeypatch, owns_stream):
    stream = sample_archive()
    env = Environment()
    env.fs = SimpleNamespace(exists=lambda _: True, open=lambda *_: stream)

    def fail_loading(*_, **__):
        raise RuntimeError("test load failed")

    monkeypatch.setattr(env, "load_file", fail_loading)
    try:
        with pytest.raises(RuntimeError, match="test load failed"):
            env.load_zip_file("sample.zip" if owns_stream else stream)
        assert stream.closed == owns_stream
    finally:
        stream.close()


@pytest.mark.parametrize("suffix", [".zip", ".apk"])
def test_zip_spills_large_members_and_split_groups_to_one_backing(tmp_path, monkeypatch, suffix):
    monkeypatch.setattr("UnityPy.environment._ZIP_MEMORY_BUDGET", 32)
    monkeypatch.setattr("UnityPy.environment._ZIP_COPY_CHUNK", 11)
    archive_path = tmp_path / ("package" + suffix)
    with ZipFile(archive_path, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("small.resource", b"fast" * 7)
        archive.writestr("large.resource", b"A\0" + b"a" * 64)
        archive.writestr("split.resource.split2", b"second" * 8)
        archive.writestr("split.resource.split1", b"S\0" + b"first" * 8)
        archive.writestr("other.resource", b"Z\0" + b"z" * 14)

    def forbid_read(*args, **kwargs):
        pytest.fail("ZIP members must be copied with bounded reads, not ZipFile.read()")

    monkeypatch.setattr(ZipFile, "read", forbid_read)
    env = Environment(str(archive_path))
    archive_path.unlink()  # Source was closed; deferred resource reads still work.
    small = env.get_cab("small.resource")
    large = env.get_cab("large.resource")
    split = env.get_cab("split.resource")
    other = env.get_cab("other.resource")
    assert isinstance(small.stream, io.BytesIO)
    assert large.stream._backing is split.stream._backing is other.stream._backing
    assert large.read(2) == b"A\0"
    assert split.read(2) == b"S\0"
    assert large.seek(-3, 2) == 63
    assert large.read() == b"aaa"
    assert split.read() == b"first" * 8 + b"second" * 8
    assert large.read() == b""
    large.dispose()
    assert other.bytes == b"Z\0" + b"z" * 14


def test_spilled_nested_zip_does_not_depend_on_caller_stream(monkeypatch):
    monkeypatch.setattr("UnityPy.environment._ZIP_MEMORY_BUDGET", 1)
    inner = io.BytesIO()
    with ZipFile(inner, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("nested.resource", b"N\0" + b"x" * 256)
    with io.BytesIO() as outer:
        with ZipFile(outer, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("inner.zip", inner.getvalue())
        env = Environment(outer)
        assert not outer.closed
    assert env.get_cab("nested.resource").bytes == b"N\0" + b"x" * 256


def test_zip_checks_member_crc_even_when_spilling(monkeypatch):
    from zipfile import BadZipFile

    monkeypatch.setattr("UnityPy.environment._ZIP_MEMORY_BUDGET", 1)
    with io.BytesIO() as stream:
        with ZipFile(stream, "w") as archive:
            archive.writestr("resource", b"unique member contents")
        damaged = stream.getvalue().replace(b"unique member contents", b"broken member contents")
    with pytest.raises(BadZipFile, match="CRC"):
        Environment().load_zip_file(damaged)
