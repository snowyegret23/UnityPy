from pathlib import Path

import pytest

import UnityPy
from UnityPy.enums import ArchiveFlags, CompressionFlags
from UnityPy.files.BundleFile import BlockInfo, BundleFile
from UnityPy.helpers import CompressionHelper
from UnityPy.streams import EndianBinaryReader


def test_reads_v9_offsets_relative_to_data_start():
    bundle = object.__new__(BundleFile)
    source = EndianBinaryReader(b"pre!" + b"end" + b"\x00" * 13 + b"start")
    source.Position = 4
    reader = bundle._create_temp_backed_blocks_reader(
        source, [BlockInfo(5, 5, 0, 16), BlockInfo(3, 3, 0, 0)], offset=7
    )
    try:
        assert reader.read() == b"startend"
    finally:
        reader.dispose()
        source.dispose()
        bundle._cleanup_temp_blocks_storage()


@pytest.mark.parametrize("flag", [CompressionFlags.LZ4, CompressionFlags.LZMA])
def test_v9_block_offsets_and_size_fallback(tmp_path, monkeypatch, flag):
    monkeypatch.setitem(CompressionHelper.COMPRESSION_CHUNK_SIZE_MAP, flag, 127)
    parts = (b"A" * 127, bytes(range(127)), b"B" * 127)
    data, blocks = CompressionHelper.chunk_based_compress_iter(parts, int(flag), version=9)
    output = tmp_path / "blocks.bin"
    written = CompressionHelper.chunk_based_compress_iter_to_file(parts, int(flag), str(output), version=9)
    assert data == output.read_bytes()
    assert written == blocks
    assert len(blocks) == 3
    assert blocks[0].flags == int(flag)
    assert blocks[1].flags == int(CompressionFlags.NONE)
    assert blocks[2].flags == int(flag)
    expected_offset = 0
    for part, info in zip(parts, blocks):
        assert info.offset == expected_offset
        assert info.uncompressedSize == len(part)
        end = expected_offset + info.compressedSize
        decompress = CompressionHelper.DECOMPRESSION_MAP[info.flags]
        assert decompress(data[expected_offset:end], info.uncompressedSize) == part
        expected_offset = (end + 15) & ~15
        assert data[end:expected_offset] == b"\x00" * (expected_offset - end)
    assert len(data) == expected_offset


@pytest.mark.parametrize("packer", ["none", "lz4", "lz4hc", "lzma"])
def test_v9_save_roundtrip(tmp_path, monkeypatch, packer):
    for flag in (CompressionFlags.LZ4, CompressionFlags.LZ4HC, CompressionFlags.LZMA):
        monkeypatch.setitem(CompressionHelper.COMPRESSION_CHUNK_SIZE_MAP, flag, 127)
    payload = b"A" * 127 + bytes(range(127)) + b"B" * 127
    entry_name = "sample.resS"
    entry = EndianBinaryReader(payload)
    entry.flags = 0
    source = object.__new__(BundleFile)
    source.signature = "UnityFS"
    source.version = 9
    source.version_player = "5.x.x"
    source.version_engine = "6000.0.0f1"
    source._uses_block_alignment = True
    source.dataflags = ArchiveFlags.BlocksAndDirectoryInfoCombined
    source._directory_info_map = {}
    source.files = {entry_name: entry}
    path = Path(tmp_path) / "output.bundle"
    try:
        assert source.save_to(path, packer) == path.stat().st_size
        assert path.read_bytes() == source.save(packer)
        env = UnityPy.load(path.read_bytes())
        try:
            assert env.file.version == 9
            assert env.file.files[entry_name].bytes == payload
        finally:
            env.file.files[entry_name].dispose()
            env.file._blocks_reader.dispose()
            env.file._cleanup_temp_blocks_storage()
    finally:
        entry.dispose()
