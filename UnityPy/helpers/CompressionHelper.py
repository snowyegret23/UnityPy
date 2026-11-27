import gzip
import io
import lzma
import struct
import tempfile
from typing import BinaryIO, Callable, Dict, Iterable, List, Optional, Tuple, Union

import brotli
import lz4.block
from attrs import define

from ..enums.BundleFile import CompressionFlags
from ..streams import EndianBinaryReader, EndianBinaryWriter

ByteString = Union[bytes, bytearray, memoryview]
GZIP_MAGIC: bytes = b"\x1f\x8b"
BROTLI_MAGIC: bytes = b"brotli"
LZMA_DICT_SIZE = 0x800000
LZMA_PROPERTIES = 0x5D


def create_lzma_decompressor(properties: ByteString) -> lzma.LZMADecompressor:
    props, dict_size = struct.unpack("<BI", properties[:5])
    remainder, lc = divmod(props, 9)
    pb, lp = divmod(remainder, 5)
    return lzma.LZMADecompressor(
        format=lzma.FORMAT_RAW,
        filters=[
            {
                "id": lzma.FILTER_LZMA1,
                "dict_size": dict_size,
                "lc": lc,
                "lp": lp,
                "pb": pb,
            }
        ],
    )


def create_lzma_compressor() -> lzma.LZMACompressor:
    return lzma.LZMACompressor(
        format=lzma.FORMAT_RAW,
        filters=[
            {
                "id": lzma.FILTER_LZMA1,
                "dict_size": LZMA_DICT_SIZE,
                "lc": 3,
                "lp": 0,
                "pb": 2,
                "mode": lzma.MODE_NORMAL,
                "mf": lzma.MF_BT4,
                "nice_len": 123,
            }
        ],
    )


# LZMA
def decompress_lzma(data: ByteString, read_decompressed_size: bool = False) -> bytes:
    """decompresses lzma-compressed data

    :param data: compressed data
    :type data: ByteString
    :raises _lzma.LZMAError: Compressed data ended before the end-of-stream marker was reached
    :return: uncompressed data
    :rtype: bytes
    """
    dec = create_lzma_decompressor(data)
    data_offset = 13 if read_decompressed_size else 5
    return dec.decompress(data[data_offset:])


def compress_lzma(data: ByteString, write_decompressed_size: bool = False) -> bytes:
    """compresses data via lzma (unity specific)
    The current static settings may not be the best solution,
    but they are the most commonly used values and should therefore be enough for the time being.

    :param data: uncompressed data
    :type data: ByteString
    :return: compressed data
    :rtype: bytes
    """
    compressor = create_lzma_compressor()

    compressed_data = compressor.compress(data) + compressor.flush()
    cdl = len(compressed_data)
    if write_decompressed_size:
        return struct.pack(f"<BIQ{cdl}s", LZMA_PROPERTIES, LZMA_DICT_SIZE, len(data), compressed_data)
    else:
        return struct.pack(f"<BI{cdl}s", LZMA_PROPERTIES, LZMA_DICT_SIZE, compressed_data)


# LZ4
def decompress_lz4(data: ByteString, uncompressed_size: int) -> bytes:  # LZ4M/LZ4HC
    """decompresses lz4-compressed data

    :param data: compressed data
    :type data: ByteString
    :param uncompressed_size: size of the uncompressed data
    :type uncompressed_size: int
    :raises _block.LZ4BlockError: Decompression failed: corrupt input or insufficient space in destination buffer.
    :return: uncompressed data
    :rtype: bytes
    """
    return lz4.block.decompress(data, uncompressed_size)


def compress_lz4(data: ByteString) -> bytes:  # LZ4M/LZ4HC
    """compresses data via lz4.block

    :param data: uncompressed data
    :type data: ByteString
    :return: compressed data
    :rtype: bytes
    """
    return lz4.block.compress(data, mode="high_compression", compression=9, store_size=False)


# Brotli
def decompress_brotli(data: ByteString) -> bytes:
    """decompresses brotli-compressed data

    :param data: compressed data
    :type data: ByteString
    :raises brotli.error: BrotliDecompress failed
    :return: uncompressed data
    :rtype: bytes
    """
    return brotli.decompress(data)


def compress_brotli(data: ByteString) -> bytes:
    """compresses data via brotli

    :param data: uncompressed data
    :type data: ByteString
    :return: compressed data
    :rtype: bytes
    """
    return brotli.compress(data)


# GZIP
def decompress_gzip(data: ByteString) -> bytes:
    """decompresses gzip-compressed data

    :param data: compressed data
    :type data: ByteString
    :raises OSError: Not a gzipped file
    :return: uncompressed data
    :rtype: bytes
    """
    return gzip.decompress(data)


def compress_gzip(data: ByteString) -> bytes:
    """compresses data via gzip
    The current static settings may not be the best solution,
    but they are the most commonly used values and should therefore be enough for the time being.

    :param data: uncompressed data
    :type data: ByteString
    :return: compressed data
    :rtype: bytes
    """
    return gzip.compress(data)


@define(slots=True, frozen=True)
class BlockInfo:
    uncompressedSize: int
    compressedSize: int
    flags: int
    offset: Optional[int] = None

    @classmethod
    def from_reader(cls, reader: EndianBinaryReader, version: int):
        return cls(
            reader.read_u_int(),  # uncompressedSize
            reader.read_u_int(),  # compressedSize
            reader.read_u_short(),  # flags
            offset=reader.read_u_long() if version >= 9 else None,
        )

    def write_to(self, writer: EndianBinaryWriter):
        writer.write_u_int(self.uncompressedSize)
        writer.write_u_int(self.compressedSize)
        writer.write_u_short(self.flags)
        if self.offset is not None:
            writer.write_u_long(self.offset)


def _pad_bundle_block(out: BinaryIO, size: int, version: int) -> None:
    if version >= 9:
        out.write(b"\x00" * (-size % 16))


def chunk_based_compress(
    data: ByteString, block_info_flag: int, version: int = 8
) -> Tuple[ByteString, List[BlockInfo]]:
    """Compress bundle data and return its payload and block metadata."""
    if not block_info_flag & 0x3F:
        return data, [BlockInfo(len(data), len(data), block_info_flag, 0 if version >= 9 else None)]
    return chunk_based_compress_iter((data,), block_info_flag, version=version)


def chunk_based_compress_iter(
    chunks: Iterable[ByteString], block_info_flag: int, *, version: int = 8
) -> Tuple[ByteString, List[BlockInfo]]:
    """Compress from an iterable of chunks without joining the input first."""
    out = io.BytesIO()
    info = _compress_bundle_chunks(chunks, block_info_flag, out, version)
    return out.getvalue(), info


def _compress_lzma_iter_to_file(
    chunks: Iterable[ByteString], block_info_flag: int, out: BinaryIO, version: int
) -> List[BlockInfo]:
    block_size_limit = COMPRESSION_CHUNK_SIZE_MAP[CompressionFlags.LZMA]
    header = struct.pack("<BI", LZMA_PROPERTIES, LZMA_DICT_SIZE)
    block_info = []

    with tempfile.TemporaryFile() as raw_block:
        compressor = None
        block_start = 0
        uncompressed_size = 0

        def start_block():
            nonlocal compressor, block_start, uncompressed_size
            raw_block.seek(0)
            raw_block.truncate()
            block_start = out.tell()
            out.write(header)
            compressor = create_lzma_compressor()
            uncompressed_size = 0

        def finish_block():
            nonlocal compressor, uncompressed_size
            assert compressor is not None
            out.write(compressor.flush())
            compressed_size = out.tell() - block_start
            flags = block_info_flag
            if compressed_size >= uncompressed_size:
                out.seek(block_start)
                out.truncate()
                raw_block.seek(0)
                while True:
                    data = raw_block.read(1024 * 1024)
                    if not data:
                        break
                    out.write(data)
                compressed_size = uncompressed_size
                flags ^= int(CompressionFlags.LZMA)

            block_info.append(
                BlockInfo(uncompressed_size, compressed_size, flags, block_start if version >= 9 else None)
            )
            _pad_bundle_block(out, compressed_size, version)
            compressor = None
            uncompressed_size = 0

        for chunk in chunks:
            if not chunk:
                continue
            view = memoryview(chunk)
            position = 0
            while position < len(view):
                if compressor is None:
                    start_block()
                copy_size = min(
                    block_size_limit - uncompressed_size,
                    len(view) - position,
                    1024 * 1024,
                )
                piece = view[position : position + copy_size]
                raw_block.write(piece)
                compressed = compressor.compress(piece)
                if compressed:
                    out.write(compressed)
                position += copy_size
                uncompressed_size += copy_size
                if uncompressed_size == block_size_limit:
                    finish_block()

        if compressor is not None:
            finish_block()

    return block_info


def _compress_bundle_chunks(
    chunks: Iterable[ByteString], block_info_flag: int, out: BinaryIO, version: int
) -> List[BlockInfo]:
    switch = block_info_flag & 0x3F
    if switch == CompressionFlags.NONE:
        total_size = 0
        for chunk in chunks:
            out.write(chunk)
            total_size += len(chunk)
        return [BlockInfo(total_size, total_size, block_info_flag, 0 if version >= 9 else None)]

    if switch not in COMPRESSION_MAP:
        raise NotImplementedError(f"No compression function in the CompressionHelper.COMPRESSION_MAP for {switch}")
    if switch not in COMPRESSION_CHUNK_SIZE_MAP:
        raise NotImplementedError(f"No chunk size in the CompressionHelper.COMPRESSION_CHUNK_SIZE_MAP for {switch}")

    compress_func = COMPRESSION_MAP[switch]
    chunk_size = COMPRESSION_CHUNK_SIZE_MAP[switch]
    block_info: List[BlockInfo] = []
    pending = bytearray()

    def flush() -> None:
        compressed = compress_func(pending)
        flags = block_info_flag
        if len(compressed) >= len(pending):
            compressed = pending
            flags ^= switch
        offset = out.tell() if version >= 9 else None
        block_info.append(BlockInfo(len(pending), len(compressed), flags, offset))
        out.write(compressed)
        _pad_bundle_block(out, len(compressed), version)
        pending.clear()

    for chunk in chunks:
        view = memoryview(chunk)
        pos = 0
        while pos < len(view):
            count = min(chunk_size - len(pending), len(view) - pos)
            pending.extend(view[pos : pos + count])
            pos += count
            if len(pending) == chunk_size:
                flush()
    if pending:
        flush()
    return block_info


def chunk_based_compress_iter_to_file(
    chunks: Iterable[ByteString], block_info_flag: int, out_path: str, *, version: int = 8
) -> List[BlockInfo]:
    """Write bundle blocks to disk without holding the full output in memory."""
    with open(out_path, "wb") as out:
        if block_info_flag & 0x3F == CompressionFlags.LZMA:
            return _compress_lzma_iter_to_file(chunks, block_info_flag, out, version)
        return _compress_bundle_chunks(chunks, block_info_flag, out, version)


def decompress_lzham(data: ByteString, uncompressed_size: int) -> bytes:
    raise NotImplementedError("Custom compression or unimplemented LZHAM (removed by Unity) encountered!")


DECOMPRESSION_MAP: Dict[Union[int, CompressionFlags], Callable[[ByteString, int], ByteString]] = {
    CompressionFlags.NONE: lambda cd, _ucs: cd,
    CompressionFlags.LZMA: lambda cd, _ucs: decompress_lzma(cd),
    CompressionFlags.LZ4: decompress_lz4,
    CompressionFlags.LZ4HC: decompress_lz4,
    CompressionFlags.LZHAM: decompress_lzham,
}

COMPRESSION_MAP: Dict[Union[int, CompressionFlags], Callable[[ByteString], ByteString]] = {
    CompressionFlags.NONE: lambda cd: cd,
    CompressionFlags.LZMA: compress_lzma,
    CompressionFlags.LZ4: compress_lz4,
    CompressionFlags.LZ4HC: compress_lz4,
}

COMPRESSION_CHUNK_SIZE_MAP: Dict[Union[int, CompressionFlags], int] = {
    CompressionFlags.NONE: 0xFFFFFFFF,
    CompressionFlags.LZMA: 0xFFFFFFFF,
    CompressionFlags.LZ4: 0x00020000,
    CompressionFlags.LZ4HC: 0x00020000,
}


__all__ = (
    "compress_brotli",
    "compress_gzip",
    "compress_lz4",
    "compress_lzma",
    "create_lzma_compressor",
    "create_lzma_decompressor",
    "decompress_brotli",
    "decompress_gzip",
    "decompress_lz4",
    "decompress_lzma",
    "decompress_lzham",
    "chunk_based_compress",
    "chunk_based_compress_iter",
    "chunk_based_compress_iter_to_file",
    "COMPRESSION_MAP",
    "DECOMPRESSION_MAP",
    "COMPRESSION_CHUNK_SIZE_MAP",
    "BlockInfo",
)
