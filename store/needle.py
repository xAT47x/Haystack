"""Needle binary format.

A volume file is a sequence of needles. Each needle is:

  offset  field        size   meaning
  0       magic        4 B    0x48415953 ("HAYS"), start of a needle
  4       key          8 B    photo id as unsigned 64-bit int
  12      alt_key      1 B    0 = full, 1 = thumb
  13      flags        1 B    bit 0 = deleted (rewritten in place on delete)
  14      reserved     2 B    0
  16      data_len     4 B    number of image bytes
  20      data         n B    the image bytes
  20+n    checksum     4 B    CRC32 of data
  24+n    padding      0-7 B  zeros up to a multiple of 8

All integers are little-endian.
"""
import struct
import zlib

MAGIC = 0x48415953
HEADER = struct.Struct("<IQBBHI")          # magic, key, alt_key, flags, reserved, data_len
HEADER_SIZE = HEADER.size                  # 20
CRC = struct.Struct("<I")
CRC_SIZE = CRC.size                        # 4
FLAGS_OFFSET = 13                          # byte offset of the flags field inside a needle
FLAG_DELETED = 0x01
ALIGN = 8

SIZES = {"full": 0, "thumb": 1}            # public size name -> alt_key


def padded_len(data_len: int) -> int:
    """Total bytes a needle with data_len bytes of data occupies on disk."""
    raw = HEADER_SIZE + data_len + CRC_SIZE
    return (raw + ALIGN - 1) // ALIGN * ALIGN


def pack(key: int, alt_key: int, data: bytes, flags: int = 0) -> bytes:
    raw = (HEADER.pack(MAGIC, key, alt_key, flags, 0, len(data))
           + data
           + CRC.pack(zlib.crc32(data) & 0xFFFFFFFF))
    return raw + b"\x00" * (padded_len(len(data)) - len(raw))


def crc_ok(data: bytes, crc_bytes: bytes) -> bool:
    return CRC.unpack(crc_bytes)[0] == (zlib.crc32(data) & 0xFFFFFFFF)
