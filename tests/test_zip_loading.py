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

    def fail_loading(*_):
        raise RuntimeError("test load failed")

    monkeypatch.setattr(env, "load_assets", fail_loading)
    try:
        with pytest.raises(RuntimeError, match="test load failed"):
            env.load_zip_file("sample.zip" if owns_stream else stream)
        assert stream.closed == owns_stream
    finally:
        stream.close()
