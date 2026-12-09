"""Binary records and bounded outline expansion."""
import struct
import time
import zlib
from dataclasses import dataclass, fields

RAW = struct.Struct('<4sI')
HEADER = struct.Struct('<4sBBI')
RECORD = struct.Struct('<IBI')
ENTRY = struct.Struct('<IQI')
FOOT = struct.Struct('<4sQI')
COUNTS = struct.Struct('<HH')
POINT = struct.Struct('<iiB')
EDGE = struct.Struct('<I4bii')
U32 = struct.Struct('<I')
I32_MIN, I32_MAX = -(1 << 31), (1 << 31) - 1


class CodecError(ValueError):
    def __init__(self, category, role, offset=None):
        self.category, self.role, self.offset = category, role, offset
        super().__init__(f'{category} {role}' + ('' if offset is None else f' {offset}'))


@dataclass(frozen=True)
class Limits:
    glyphs: int = 4096
    points: int = 4096
    components: int = 64
    edges: int = 16384
    depth: int = 8
    expanded_points: int = 16384
    occurrences: int = 4096
    visits: int = 1 << 20
    transforms: int = 1 << 22
    input_bytes: int = 16 << 20
    payload: int = 64 << 10
    scratch: int = 48 << 20
    chunk: int = 64 << 10
    seconds: float = 60

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if field.name == 'seconds':
                valid = type(value) in (float, int) and 0 < value <= field.default
            else:
                valid = type(value) is int and int(field.name == 'chunk') <= value <= field.default
            if not valid:
                raise ValueError(field.name)


class Budget:
    def __init__(self, limits, role, deadline=None):
        self.limits, self.role = limits, role
        self.deadline = time.monotonic() + limits.seconds if deadline is None else deadline
        self.edges = self.visits = self.transforms = 0

    def fail(self, category, offset=None):
        raise CodecError(category, self.role, offset)

    def tick(self, offset=None):
        if time.monotonic() >= self.deadline:
            self.fail('deadline', offset)

    def charge(self, name, amount, offset):
        total = getattr(self, name) + amount
        if total > getattr(self.limits, name):
            self.fail('limit_' + name, offset)
        setattr(self, name, total)


class Cursor:
    def __init__(self, data, offset, budget):
        self.data, self.offset, self.budget = data, offset, budget
        self.pos = 0

    def tell(self):
        return self.offset + self.pos

    def take(self, size):
        end = self.pos + size
        if end > len(self.data):
            self.budget.fail('truncated', self.offset + len(self.data))
        result = self.data[self.pos:end]
        self.pos = end
        return result

    def unpack(self, layout):
        return layout.unpack(self.take(layout.size))

    def var(self, maximum, category='varint'):
        start = self.tell()
        value = 0
        for index in range(5):
            byte = self.take(1)[0]
            value |= (byte & 127) << (7 * index)
            if byte < 128:
                if index and byte == 0:
                    self.budget.fail('varint', start)
                if value > maximum:
                    self.budget.fail(category, start)
                return value
        self.budget.fail('varint', start)


def varint(value):
    result = bytearray()
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return result


def counts(data, offset, budget, kind, charge=True):
    if kind == 0:
        points, contours = COUNTS.unpack(data)
        if points > budget.limits.points:
            budget.fail('limit_points', offset)
        if contours > points or bool(points) != bool(contours):
            budget.fail('contours', offset + 2)
        return points, contours
    number = int.from_bytes(data, 'little')
    if not number:
        budget.fail('components', offset)
    if number > budget.limits.components:
        budget.fail('limit_components', offset)
    if charge:
        budget.charge('edges', number, offset)
    return number


def raw_outline(body, offset, budget):
    cursor = Cursor(body, offset, budget)
    points, contours = counts(cursor.take(4), offset, budget, 0)
    ends = []
    previous = -1
    for index in range(contours):
        start = cursor.tell()
        end = int.from_bytes(cursor.take(2), 'little')
        if not previous < end < points or (index == contours - 1 and end != points - 1):
            budget.fail('endpoint', start)
        ends.append(end)
        previous = end
    outline = []
    for _ in range(points):
        point = cursor.unpack(POINT)
        if point[2] > 1:
            budget.fail('flag', cursor.tell() - 1)
        outline.append(point)
    return ends, outline


def raw_body(ends, points):
    return (COUNTS.pack(len(points), len(ends)) +
            struct.pack(f'<{len(ends)}H', *ends) +
            b''.join(POINT.pack(*point) for point in points))


def components(body, offset, budget, charge=True):
    cursor = Cursor(body, offset, budget)
    result = []
    for _ in range(counts(cursor.take(2), offset, budget, 1, charge)):
        start = cursor.tell()
        edge = cursor.unpack(EDGE)
        for index, coefficient in enumerate(edge[1:5]):
            if not -2 <= coefficient <= 2:
                budget.fail('matrix', start + 4 + index)
        result.append((start, edge))
    if cursor.pos != len(body):
        budget.fail('payload_tail', cursor.tell())
    return result


def compress(body, offset, budget):
    ends, points = raw_outline(body, offset, budget)
    payload = bytearray(body[:4])

    def add(data):
        if len(payload) + len(data) > budget.limits.payload:
            budget.fail('limit_payload', offset)
        payload.extend(data)

    previous = -1
    for end in ends:
        add(varint(end - previous))
        previous = end
    start = 0
    for end in ends:
        x0 = y0 = 0
        for index in range(start, end + 1):
            x, y, _ = points[index]
            for delta in (x - x0, y - y0):
                add(varint(2 * delta if delta >= 0 else -2 * delta - 1))
            x0, y0 = x, y
        start = end + 1
    last = None
    length = 0
    for _, _, flag in points:
        if flag != last and length:
            add(bytes([last]) + varint(length))
            length = 0
        last = flag
        length += 1
    if length:
        add(bytes([last]) + varint(length))
    return payload


def inflate(payload, offset, budget):
    cursor = Cursor(payload, offset, budget)
    total, contours = counts(cursor.take(4), offset, budget, 0)
    remaining = total
    lengths = []
    ends = []
    for index in range(contours):
        start = cursor.tell()
        length = cursor.var(remaining - (contours - index - 1), 'endpoint')
        if not length or (index == contours - 1 and length != remaining):
            budget.fail('endpoint', start)
        remaining -= length
        lengths.append(length)
        ends.append(total - remaining - 1)
    coordinates = []
    for length in lengths:
        x = y = 0
        for _ in range(length):
            parts = []
            for previous in (x, y):
                start = cursor.tell()
                value = cursor.var(2 * ((1 << 32) - 1))
                coordinate = previous + ((value >> 1) ^ -(value & 1))
                if not I32_MIN <= coordinate <= I32_MAX:
                    budget.fail('coordinate', start)
                parts.append(coordinate)
            x, y = parts
            coordinates.append((x, y))
    flags = bytearray()
    previous = None
    while len(flags) < total:
        start = cursor.tell()
        flag = cursor.take(1)[0]
        if flag > 1 or flag == previous:
            budget.fail('flag_run', start)
        start = cursor.tell()
        length = cursor.var(total - len(flags), 'flag_run')
        if not length:
            budget.fail('flag_run', start)
        flags.extend(bytes([flag]) * length)
        previous = flag
    if cursor.pos != len(payload):
        budget.fail('payload_tail', cursor.tell())
    return raw_body(ends, [(x, y, flag) for (x, y), flag in zip(coordinates, flags)])


def checksum(header, payload, body):
    return U32.pack(zlib.crc32(body, zlib.crc32(payload, zlib.crc32(header))))


def expand(root, load, budget, known, output=False):
    """Preflight each occurrence before allocating the root's flattened outline."""
    path = set()
    total_points = total_contours = total_occurrences = 0
    planned_transforms = 0

    def plan(glyph_id, depth, incoming):
        nonlocal total_points, total_contours, total_occurrences, planned_transforms
        budget.tick(incoming)
        if glyph_id in path:
            budget.fail('cycle', incoming)
        if glyph_id not in known:
            budget.fail('missing_reference', incoming)
        if depth > budget.limits.depth:
            budget.fail('limit_depth', incoming)
        total_occurrences += 1
        if total_occurrences > budget.limits.occurrences:
            budget.fail('limit_occurrences', incoming)
        budget.charge('visits', 1, incoming)
        kind, body, offset = load(glyph_id)
        if kind == 0:
            anchor = offset if incoming is None else incoming
            number, contours = COUNTS.unpack_from(body)
            total_contours += contours
            total_points += number
            if total_points > budget.limits.expanded_points:
                budget.fail('limit_expanded_points', anchor)
            planned_transforms += number * depth
            if budget.transforms + planned_transforms > budget.limits.transforms:
                budget.fail('limit_transforms', anchor)
            return
        path.add(glyph_id)
        for position, edge in components(body, offset, budget, charge=False):
            plan(edge[0], depth + 1, position)
        path.remove(glyph_id)

    ends, points = [], []

    def materialize(glyph_id, incoming, outer_a=1, outer_b=0, outer_c=0, outer_d=1,
                    outer_tx=0, outer_ty=0):
        """Flatten top-down, carrying the affine transform accumulated from the
        root. i32 is a property of points, so range is checked only when the
        accumulated transform is applied to a real leaf point; intermediate
        matrix/translation components are allowed arbitrary integer magnitude.
        An outer translation can therefore keep final points in range while
        an edge that overflows on its child's actual points still fails."""
        budget.tick(incoming)
        budget.charge('visits', 1, incoming)
        kind, body, offset = load(glyph_id)
        if kind == 0:
            local_ends, local_points = raw_outline(body, offset, budget)
            starts_at = len(points)
            transformed = []
            for x, y, flag in local_points:
                nx = outer_a * x + outer_b * y + outer_tx
                ny = outer_c * x + outer_d * y + outer_ty
                if not (I32_MIN <= nx <= I32_MAX and I32_MIN <= ny <= I32_MAX):
                    budget.fail('transform_range', incoming)
                transformed.append((nx, ny, flag))
            ends.extend(starts_at + end for end in local_ends)
            points.extend(transformed)
            return
        for position, (child, a, b, c, d, tx, ty) in components(body, offset, budget, charge=False):
            first = len(points)
            # The child edge is applied first, then the transform accumulated
            # above it: p' = M0*(M*p + t) + t0 = (M0*M)*p + (M0*t + t0).
            next_a = outer_a * a + outer_b * c
            next_b = outer_a * b + outer_b * d
            next_c = outer_c * a + outer_d * c
            next_d = outer_c * b + outer_d * d
            next_tx = outer_a * tx + outer_b * ty + outer_tx
            next_ty = outer_c * tx + outer_d * ty + outer_ty
            materialize(child, position, next_a, next_b, next_c, next_d, next_tx, next_ty)
            budget.charge('transforms', len(points) - first, position)

    plan(root, 0, None)
    if budget.visits + total_occurrences > budget.limits.visits:
        budget.fail('limit_visits')
    if output and 17 + 9 * total_points + 2 * total_contours > budget.limits.input_bytes:
        budget.fail('limit_output')
    materialize(root, None)
    budget.tick()
    return ends, points
