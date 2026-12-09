"""Deterministic large GOC1/GOR1 fixture for scratch-budgeted publication.

The pack holds glyphs 1..422. IDs 3..422 are simple glyphs with a single
4096-point contour whose x and y both start at 1 and increment by 1, all
flags 0. ID 1 references ID 2 (translation -2**31+1) then ID 3 (no
translation); ID 2 references ID 3 with no translation. Every linear matrix
is the identity. Sizes are part of the contract:

* GOR1 stream ............ 15,487,570 bytes
* GOC1 pack ............... 3,456,800 bytes

The "forged" pack changes ID 2's edge translation to +2**31-1 and repairs
the record CRC plus both tail digests. ID 1's outer translation would pull
the final coordinates back into range, but ID 2's edge overflows on its
child's actual points, so decode must fail ``transform_range pack 68``.
"""
import hashlib
import struct
import zlib
from functools import lru_cache

EDGE = struct.Struct('<I4bii')
IDENTITY = (1, 0, 0, 1)
GOR_SIZE = 15_487_570
GOC_SIZE = 3_456_800
GLYPH_COUNT = 422
POINTS_PER_GLYPH = 4096
FORGE_OFFSET = 68
SCRATCH_19MIB = 19 * 1024 * 1024


def simple_body(points=POINTS_PER_GLYPH):
    body = struct.pack('<HH', points, 1) + struct.pack('<H', points - 1)
    body += b''.join(struct.pack('<iiB', i, i, 0) for i in range(1, points + 1))
    return body


def composite_body(edges):
    body = struct.pack('<H', len(edges))
    for ref, tx, ty in edges:
        body += EDGE.pack(ref, *IDENTITY, tx, ty)
    return body


@lru_cache(maxsize=None)
def legal_gor():
    out = b'GOR1' + struct.pack('<I', GLYPH_COUNT)
    out += struct.pack('<I', 1) + b'\x01' + composite_body(
        [(2, -(2 ** 31) + 1, 0), (3, 0, 0)])
    out += struct.pack('<I', 2) + b'\x01' + composite_body([(3, 0, 0)])
    leaf = simple_body()
    for glyph_id in range(3, GLYPH_COUNT + 1):
        out += struct.pack('<I', glyph_id) + b'\x00' + leaf
    assert len(out) == GOR_SIZE
    return out


def _encode(raw_bytes):
    import io
    from glyph_outline_container import Encoder
    buf = io.BytesIO()
    session = Encoder(buf.write)
    try:
        for start in range(0, len(raw_bytes), 1 << 14):
            session.feed(raw_bytes[start:start + (1 << 14)])
        session.finish()
    finally:
        session.close()
    return bytearray(buf.getvalue())


@lru_cache(maxsize=None)
def legal_goc():
    pack = _encode(legal_gor())
    assert len(pack) == GOC_SIZE
    return bytes(pack)


@lru_cache(maxsize=None)
def forged_goc():
    """Legal pack with ID 2's translation flipped to +(2**31-1), checksums repaired."""
    pack = bytearray(legal_goc())
    record_one_length = struct.unpack_from('<I', pack, 15)[0]
    record_two = 10 + 9 + record_one_length + 4
    assert record_two + 11 == FORGE_OFFSET
    payload_length = struct.unpack_from('<I', pack, record_two + 5)[0]
    tx_field = record_two + 9 + 2 + 10
    struct.pack_into('<i', pack, tx_field, 2 ** 31 - 1)
    header_payload = bytes(pack[record_two:record_two + 9 + payload_length])
    # Composite body equals its payload, so CRC covers header+payload+body.
    crc = zlib.crc32(header_payload + header_payload[9:]) & 0xffffffff
    struct.pack_into('<I', pack, record_two + 9 + payload_length, crc)
    tail = len(pack) - 80
    directory_start = int.from_bytes(pack[tail + 4:tail + 12], 'little')
    pack[-64:-32] = hashlib.sha256(
        bytes(pack[:10]) + bytes(pack[directory_start:tail + 16])).digest()
    pack[-32:] = hashlib.sha256(bytes(pack[:-32])).digest()
    assert len(pack) == GOC_SIZE
    return bytes(pack)
