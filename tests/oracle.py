"""Independent fixtures and deliberately straightforward interpretation."""
from hashlib import sha256
from zlib import crc32
import struct


def integer(number, width, signed=False):
    return number.to_bytes(width, 'little', signed=signed)


def raw_record(key, shape):
    mode, data = shape
    prefix = integer(key, 4) + bytes([mode])
    if mode:
        return prefix + integer(len(data), 2) + b''.join(
            integer(ref, 4) + bytes(v % 256 for v in matrix) +
            integer(tx, 4, True) + integer(ty, 4, True)
            for ref, matrix, tx, ty in data)
    points = [p for contour in data for p in contour]
    ends, count = [], 0
    for contour in data:
        count += len(contour)
        ends.append(integer(count - 1, 2))
    return (prefix + integer(len(points), 2) + integer(len(data), 2) + b''.join(ends)
            + b''.join(integer(x, 4, True) + integer(y, 4, True) + bytes([flag])
                       for x, y, flag in points))


def raw(shapes):
    return b'GOR1' + integer(len(shapes), 4) + b''.join(raw_record(k, v) for k, v in sorted(shapes.items()))


def block(key, mode, payload, body):
    content = integer(key, 4) + bytes([mode]) + integer(len(payload), 4) + payload
    return content + integer(crc32(content + body), 4)


def pack(blocks):
    head = b'GOC1\x01\x00' + integer(len(blocks), 4)
    pos = len(head)
    items = []
    for data in blocks:
        items.append(data[:4] + integer(pos, 8) + integer(len(data), 4))
        pos += len(data)
    directory = b''.join(items)
    foot = b'GOCE' + integer(pos, 8) + integer(len(directory), 4)
    partial = head + b''.join(blocks) + directory + foot + sha256(head + directory + foot).digest()
    return partial + sha256(partial).digest()


class Reader:
    def __init__(self, bytes_):
        self.bytes = bytes_
        self.at = 0

    def get(self, size):
        start = self.at
        self.at += size
        if self.at > len(self.bytes):
            raise ValueError('short input')
        return self.bytes[start:self.at]

    def number(self, width, signed=False):
        return int.from_bytes(self.get(width), 'little', signed=signed)

    def variable(self):
        total = 0
        for factor in (1, 128, 16384, 2097152, 268435456):
            part = self.number(1)
            total += (part % 128) * factor
            if part < 128:
                return total
        raise ValueError('varint')


def require(condition):
    if not condition:
        raise ValueError('oracle mismatch')


def open_pack(data):
    src = Reader(data)
    require(src.get(6) == b'GOC1\1\0')
    result, entries = {}, []
    for _ in range(src.number(4)):
        start = src.at
        key = src.number(4)
        mode = src.number(1)
        payload = Reader(src.get(src.number(4)))
        if mode == 0:
            n, contours = payload.number(2), payload.number(2)
            sizes = [payload.variable() for _ in range(contours)]
            require(sum(sizes) == n)
            coordinates = []
            for size in sizes:
                line = []
                x = y = 0
                for _ in range(size):
                    values = [payload.variable(), payload.variable()]
                    dx, dy = [v // 2 if v % 2 == 0 else -(v // 2 + 1) for v in values]
                    x += dx
                    y += dy
                    line.append((x, y))
                coordinates.append(line)
            flags = []
            while len(flags) < n:
                flag = payload.number(1)
                size = payload.variable()
                require(0 < size <= n - len(flags))
                flags.extend([flag] * size)
            flag_iter = iter(flags)
            shape = (0, [[(x, y, next(flag_iter)) for x, y in line] for line in coordinates])
        else:
            require(mode == 1)
            shape = (1, [(payload.number(4), tuple(payload.number(1, True) for _ in range(4)),
                          payload.number(4, True), payload.number(4, True))
                         for _ in range(payload.number(2))])
        require(payload.at == len(payload.bytes))
        content = data[start:src.at]
        require(src.number(4) == crc32(content + raw_record(key, shape)[5:]))
        entries.append(struct.pack('<IQI', key, start, src.at - start))
        require(key not in result)
        result[key] = shape
    pos = src.at
    directory = b''.join(entries)
    require(src.get(len(directory)) == directory)
    footer = src.get(16)
    require(footer == struct.pack('<4sQI', b'GOCE', pos, len(directory)))
    require(src.get(32) == sha256(data[:10] + directory + footer).digest())
    end = src.at
    require(src.get(32) == sha256(data[:end]).digest() and src.at == len(data))
    return result


def expanded(shapes, key):
    mode, body = shapes[key]
    if not mode:
        return body
    result = []
    for ref, (a, b, c, d), tx, ty in body:
        for line in expanded(shapes, ref):
            transformed = []
            for x, y, flag in line:
                nx, ny = a*x + b*y + tx, c*x + d*y + ty
                require(-(2**31) <= nx < 2**31 and -(2**31) <= ny < 2**31)
                transformed.append((nx, ny, flag))
            result.append(transformed)
    return result
