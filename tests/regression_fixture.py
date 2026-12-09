"""Deterministic capacity-regression glyph pack (no randomness anywhere).

Glyph layout, fixed by the delivery specification:
  ID 1, 2     simple outlines, 1024 points each
  ID 20, 30   compound, identity transform referencing ID 1 twice
  ID 21, 31   compound, identity transform referencing ID 2 twice
  ID 40       compound referencing ID 2 once with a fully zero transform
"""
import io
import struct

from glyph_outline_container import Encoder
from oracle import raw

I32_MAX = 2**31 - 1
POINTS = 1024
IDENTITY = (1, 0, 0, 1)
ZERO_MATRIX = (0, 0, 0, 0)


def sample_shapes():
    outline_one = [[(index, index, 0) for index in range(POINTS)]]
    outline_two = [[(
        I32_MAX if index % 2 == 0 else -I32_MAX,
        I32_MAX if index % 2 == 0 else -I32_MAX,
        index % 2,
    ) for index in range(POINTS)]]
    return {
        1: (0, outline_one),
        2: (0, outline_two),
        20: (1, [(1, IDENTITY, 0, 0), (1, IDENTITY, 0, 0)]),
        30: (1, [(1, IDENTITY, 0, 0), (1, IDENTITY, 0, 0)]),
        21: (1, [(2, IDENTITY, 0, 0), (2, IDENTITY, 0, 0)]),
        31: (1, [(2, IDENTITY, 0, 0), (2, IDENTITY, 0, 0)]),
        40: (1, [(2, ZERO_MATRIX, 0, 0)]),
    }


def expected_outlines():
    """Independent expansion expectations for every requested ID."""
    shapes = sample_shapes()
    flat_one = [point for contour in shapes[1][1] for point in contour]
    flat_two = [point for contour in shapes[2][1] for point in contour]
    doubled_one = flat_one + flat_one
    doubled_two = flat_two + flat_two
    zeroed_two = [(0, 0, flag) for _, _, flag in flat_two]
    return {
        20: [doubled_one], 21: [doubled_two],
        30: [doubled_one], 31: [doubled_two],
        40: [zeroed_two],
    }


def build_pack(chunk=65536):
    payload = raw(sample_shapes())
    output = io.BytesIO()
    session = Encoder(output.write)
    try:
        for start in range(0, len(payload), chunk):
            session.feed(payload[start:start + chunk])
        session.finish()
    finally:
        session.close()
    return output.getvalue()


def parse_gor_points(gor):
    """Parse single-record simple GOR1 points independently of production code."""
    assert gor[:4] == b'GOR1'
    count = struct.unpack_from('<I', gor, 4)[0]
    assert count == 1
    offset = 8
    glyph_id, kind = struct.unpack_from('<IB', gor, offset)
    assert kind == 0
    offset += 5
    points, contours = struct.unpack_from('<HH', gor, offset)
    offset += 4
    offset += 2 * contours
    result = []
    for _ in range(points):
        x, y, flag = struct.unpack_from('<iiB', gor, offset)
        result.append((x, y, flag))
        offset += 9
    assert offset == len(gor)
    return glyph_id, result
