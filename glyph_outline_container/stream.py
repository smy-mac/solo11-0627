"""Incremental sessions and seekable closure verification."""
import hashlib
import os
import tempfile

from .codec import (Budget, CodecError, COUNTS, EDGE, ENTRY, FOOT, HEADER, Limits,
                    POINT, RAW, RECORD, checksum, components, compress, counts, raw_body,
                    expand, inflate)


def header_check(data, budget, packed):
    if data[:4] != (b'GOC1' if packed else b'GOR1'):
        budget.fail('magic', 0)
    if packed:
        _, version, reserved, count = HEADER.unpack(data)
        if version != 1:
            budget.fail('version', 4)
        if reserved:
            budget.fail('reserved', 5)
    else:
        _, count = RAW.unpack(data)
    if count > budget.limits.glyphs:
        budget.fail('limit_glyphs', 6 if packed else 4)
    return count


def record_check(header, offset, budget, previous=-1):
    glyph_id, kind = int.from_bytes(header[:4], 'little'), header[4]
    if glyph_id <= previous:
        budget.fail('id_order', offset)
    if kind not in (0, 1):
        budget.fail('type', offset + 4)
    return glyph_id, kind


def unpack_body(header, payload, crc, offset, budget):
    kind = header[4]
    start = offset + RECORD.size
    if kind == 0:
        body = inflate(payload, start, budget)
    else:
        components(payload, start, budget)
        body = payload
    if crc != checksum(header, payload, body):
        budget.fail('crc', start + len(payload))
    return body


def write_all(writer, data, budget, role='output'):
    view = memoryview(data).toreadonly()
    for first in range(0, len(view), budget.limits.chunk):
        part = view[first:first + budget.limits.chunk]
        while part:
            budget.tick()
            try:
                count = writer(part)
            except CodecError:
                raise
            except OSError as exc:
                raise CodecError('io', role) from exc
            except Exception as exc:
                raise CodecError('callback', role) from exc
            if type(count) is not int or not 0 < count <= len(part):
                raise CodecError('write_progress', role)
            part = part[count:]
    budget.tick()


class Session:
    """Single-owner session. Writer accepts a bytes-like view and returns a count.

    Receiver accepts (id, type, original_body). Records remain provisional until
    finish succeeds. Bind fresh callbacks with reset after an error or success.
    """
    packed = False

    def __init__(self, writer=None, receiver=None, *, limits=None, deadline=None,
                 scratch_dir=None, scratch_reserve=0, private_output=False, backing=None):
        self.limits = limits if limits is not None else Limits()
        self.scratch_dir = scratch_dir
        if type(scratch_reserve) is not int or scratch_reserve < 0:
            raise ValueError('scratch_reserve')
        self.scratch_reserve = scratch_reserve
        self.private_output = private_output
        # A seekable read/write file used both as the writer destination and
        # as the backing store for validated bodies (decode publication only).
        # The session never opens or closes it; the caller owns its lifecycle.
        if backing is not None:
            if not self.packed:
                raise ValueError('backing')
            if writer is None:
                raise ValueError('backing')
            if not all(callable(getattr(backing, name, None))
                       for name in ('seek', 'read', 'write')):
                raise ValueError('backing')
        self.backing = backing
        self.busy = False
        self.reentered = False
        self.store = self.parser = None
        self.reset(writer, receiver, deadline=deadline)

    @property
    def backed(self):
        return self.backing is not None

    def _dispose(self):
        parser, store = self.parser, self.store
        self.parser = self.store = self.writer = self.receiver = None
        self.pending.clear()
        if parser is not None:
            parser.close()
        if store is not None:
            store.close()

    def close(self):
        if self.busy:
            self.reentered = True
            self.budget.fail('reentrant')
        self.state = 'closed'
        self._dispose()

    def reset(self, writer=None, receiver=None, *, deadline=None):
        if self.busy:
            self.reentered = True
            self.budget.fail('reentrant')
        self.pending = bytearray()
        self._dispose()
        self.state = 'failed'
        self.reentered = False
        self.budget = Budget(self.limits, 'pack' if self.packed else 'raw', deadline)
        self.writer, self.receiver = writer, receiver
        self.position = self.accepted = self.output_size = self.stored = 0
        self.scratch_peak = 0
        self.input_hash, self.output_hash = hashlib.sha256(), hashlib.sha256()
        self.raw_hash = hashlib.sha256()
        self.table = {}
        self.result = None
        try:
            if self.backed:
                # Caller's publication file holds both the output stream and
                # every validated body; no extra private data file is needed.
                self.store = None
            else:
                self.store = tempfile.TemporaryFile(dir=self.scratch_dir)
            self.parser = self._parse()
            self.needed = next(self.parser)
            self.state = 'active'
        except OSError as exc:
            self._dispose()
            raise CodecError('io', 'scratch') from exc
        except BaseException:
            self._dispose()
            raise

    def _enter(self):
        if self.busy:
            self.reentered = True
            self.budget.fail('reentrant')
        if self.state != 'active':
            self.budget.fail('session_state')
        self.busy = True

    def _abort(self):
        self.state = 'failed'
        self._dispose()
        self.table.clear()

    def _read(self, size):
        if self.position + size > self.limits.input_bytes:
            self.budget.fail('limit_input', self.limits.input_bytes)
        data = yield size
        self.position += size
        return data

    def feed(self, data):
        self._enter()
        try:
            view = memoryview(data).cast('B')
            pos = 0
            self.budget.tick(self.position)
            while pos < len(view):
                self.budget.tick(self.position)
                if self.needed is None:
                    self.budget.fail('trailing', self.position)
                size = min(self.needed - len(self.pending), len(view) - pos, self.limits.chunk)
                if self.accepted + size > self.limits.input_bytes:
                    self.budget.fail('limit_input', self.limits.input_bytes)
                part = view[pos:pos + size]
                self.pending.extend(part)
                self.input_hash.update(part)
                self.accepted += size
                pos += size
                if len(self.pending) == self.needed:
                    complete = bytes(self.pending)
                    self.pending.clear()
                    self.needed = self.parser.send(complete)
        except OSError as exc:
            self._abort()
            raise CodecError('io', 'scratch') from exc
        except BaseException:
            self._abort()
            raise
        finally:
            self.busy = False

    def finish(self):
        self._enter()
        try:
            self.budget.tick(self.accepted)
            if self.needed is not None:
                self.budget.fail('truncated', self.accepted)
            for glyph_id in self.table:
                expand(glyph_id, self._load, self.budget, self.table)
            self.budget.tick(self.accepted)
            self.result = dict(count=self.count, input_sha256=self.input_hash.hexdigest(),
                               output_sha256=self.output_hash.hexdigest(),
                               raw_sha256=self.raw_hash.hexdigest(), output_bytes=self.output_size,
                               scratch_peak=self.scratch_peak)
            self._dispose()
            self.state = 'finished'
            return self.result
        except OSError as exc:
            self._abort()
            raise CodecError('io', 'output' if self.backed else 'scratch') from exc
        except BaseException:
            self._abort()
            raise
        finally:
            self.busy = False

    def _scratch(self, stored, output, offset):
        # Private data-file logical length: the body store plus, for a
        # private publication session, the unpublished output stream. With an
        # output-backed session both live in the same file, so it is counted
        # only once via its output length.
        if self.backed:
            used = output if self.private_output else 0
        else:
            used = stored + self.scratch_reserve
            if self.private_output:
                used += output
        if used > self.scratch_peak:
            self.scratch_peak = used
        if used > self.limits.scratch:
            self.budget.fail('limit_scratch', offset)

    def _check_output(self, size, offset):
        if size > self.limits.input_bytes:
            self.budget.fail('limit_output', offset)

    def _write_output(self, data):
        size = self.writer(data)
        if self.reentered:
            self.budget.fail('reentrant')
        return size

    def _emit(self, data):
        size = self.output_size + len(data)
        self._check_output(size, self.position)
        self._scratch(self.stored, size, self.position)
        if self.writer is not None:
            write_all(self._write_output, data, self.budget)
        self.output_hash.update(data)
        self.output_size = size

    def _record(self, glyph_id, kind, body, source, start, span):
        if self.backed:
            # The header and body are emitted into the backing output stream
            # below; remember where the body will land so _load can read it
            # back. The prospective length is checked before any write.
            body_start = self.output_size + (5 if self.packed else 0)
            self._scratch(0, body_start + len(body), source)
            self.table[glyph_id] = (kind, body_start, len(body), source, start, span)
        else:
            self._scratch(self.stored + len(body), self.output_size, source)
            self.store.seek(self.stored)
            write_all(self.store.write, body, self.budget, 'scratch')
            self.table[glyph_id] = (kind, self.stored, len(body), source, start, span)
            self.stored += len(body)
        header = glyph_id.to_bytes(4, 'little') + bytes([kind])
        self.raw_hash.update(header)
        self.raw_hash.update(body)
        if self.packed:
            self._emit(header)
            self._emit(body)
        if self.receiver is not None:
            try:
                self.receiver(glyph_id, kind, body)
            except CodecError:
                raise
            except Exception as exc:
                raise CodecError('callback', self.budget.role, source) from exc
            if self.reentered:
                self.budget.fail('reentrant', source)
            self.budget.tick(source)

    def _load(self, glyph_id):
        kind, start, length, offset, _, _ = self.table[glyph_id]
        try:
            if self.backed:
                self.backing.seek(start)
                return kind, read_exact(self.backing, length, start, self.budget), offset
            self.store.seek(start)
            return kind, read_exact(self.store, length, start, self.budget), offset
        except OSError as exc:
            if self.backed:
                raise CodecError('io', 'output') from exc
            raise

    def _parse(self):
        header = yield from self._read(HEADER.size if self.packed else RAW.size)
        self.count = count = header_check(header, self.budget, self.packed)
        if self.packed and HEADER.size + count * (RECORD.size + 4 + ENTRY.size) + 80 > self.limits.input_bytes:
            self.budget.fail('limit_input', 6)
        if not self.packed and RAW.size + count * 9 > self.limits.input_bytes:
            self.budget.fail('limit_input', 4)
        if not self.packed:
            self._check_output(HEADER.size + count * (13 + 4 + ENTRY.size) + 80, 4)
        raw_header = RAW.pack(b'GOR1', count)
        self.raw_hash.update(raw_header)
        pack_header = header if self.packed else HEADER.pack(b'GOC1', 1, 0, count)
        self._emit(raw_header if self.packed else pack_header)
        pack_hash = hashlib.sha256(pack_header)
        previous = -1
        for index in range(count):
            start = self.position if self.packed else self.output_size
            position = self.position
            record = yield from self._read(RECORD.size if self.packed else 5)
            glyph_id, kind = record_check(record, position, self.budget, previous)
            previous = glyph_id
            source = self.position
            if self.packed:
                length = RECORD.unpack(record)[2]
                available = (self.limits.input_bytes - self.position - 4 - count * ENTRY.size - 80
                             - (count - index - 1) * (RECORD.size + 4))
                if length > self.limits.payload or length > available:
                    self.budget.fail('limit_payload', position + 5)
                payload = yield from self._read(length) if length else _empty()
                crc = yield from self._read(4)
                if kind == 0 and len(payload) >= 4:
                    points, contours = counts(payload[:4], source, self.budget, 0)
                    body_size = 4 + 2 * contours + POINT.size * points
                else:
                    body_size = len(payload)
                next_output = self.output_size + 5 + body_size
                self._check_output(next_output, source)
                self._scratch(self.stored + body_size, next_output, source)
                body = unpack_body(record, payload, crc, position, self.budget)
                for data in (record, payload, crc):
                    pack_hash.update(data)
            else:
                prefix = yield from self._read(4 if kind == 0 else 2)
                size = counts(prefix, source, self.budget, kind, charge=False)
                if kind == 0:
                    points, contours = size
                    length = 2 * contours + POINT.size * points
                else:
                    length = EDGE.size * size
                    if length + 2 > self.limits.payload:
                        self.budget.fail('limit_payload', source)
                self._scratch(self.stored + len(prefix) + length, self.output_size, source)
                tail = yield from self._read(length) if length else _empty()
                body = prefix + tail
                if kind == 0:
                    payload = compress(body, source, self.budget)
                else:
                    components(body, source, self.budget)
                    payload = body
                if len(payload) > self.limits.payload:
                    self.budget.fail('limit_payload', source)
                record = RECORD.pack(glyph_id, kind, len(payload))
                crc = checksum(record, payload, body)
                if self.output_size + RECORD.size + len(payload) + 4 + count * ENTRY.size + 80 > self.limits.input_bytes:
                    self.budget.fail('limit_output', source)
                self._scratch(self.stored + len(body), self.output_size + 13 + len(payload), source)
                for data in (record, payload, crc):
                    self._emit(data)
                    pack_hash.update(data)
            self._record(glyph_id, kind, body, source, start, RECORD.size + len(payload) + 4)
        directory_start = self.position if self.packed else self.output_size
        directory_hash = hashlib.sha256(pack_header)
        for glyph_id, (_, _, _, _, start, span) in self.table.items():
            expected = ENTRY.pack(glyph_id, start, span)
            if self.packed:
                position = self.position
                item = yield from self._read(ENTRY.size)
                for first, last in ((0, 4), (4, 12), (12, 16)):
                    if item[first:last] != expected[first:last]:
                        self.budget.fail('directory', position + first)
            else:
                self._emit(expected)
            directory_hash.update(expected)
            pack_hash.update(expected)
        footer = FOOT.pack(b'GOCE', directory_start, count * ENTRY.size)
        directory_hash.update(footer)
        digest = directory_hash.digest()
        pack_hash.update(footer)
        pack_hash.update(digest)
        for expected, category in ((footer[:4], 'footer_magic'), (footer[4:12], 'directory'),
                                   (footer[12:], 'directory'), (digest, 'directory_sha'),
                                   (pack_hash.digest(), 'pack_sha')):
            if self.packed:
                position = self.position
                received = yield from self._read(len(expected))
                if received != expected:
                    self.budget.fail(category, position)
            else:
                self._emit(expected)
        yield None


def _empty():
    yield from ()
    return b''


class Encoder(Session):
    """Convert incremental GOR1 to GOC1."""


class Decoder(Session):
    """Convert incremental GOC1 to GOR1."""
    packed = True


def read_exact(stream, length, offset, budget):
    result = bytearray()
    while len(result) < length:
        budget.tick(offset + len(result))
        maximum = min(length - len(result), budget.limits.chunk)
        part = stream.read(maximum)
        if part is None or len(part) > maximum:
            budget.fail('read_progress', offset + len(result))
        if not part:
            budget.fail('truncated', offset + len(result))
        result.extend(part)
    return bytes(result)


def glyph(stream, glyph_id, *, limits=None, deadline=None):
    """Read directory plus reachable records from a stable seekable pack."""
    limits = Limits() if limits is None else limits
    budget = Budget(limits, 'pack', deadline)

    def at(offset, length):
        stream.seek(offset, os.SEEK_SET)
        return read_exact(stream, length, offset, budget)

    try:
        size = stream.seek(0, os.SEEK_END)
        if size > limits.input_bytes:
            budget.fail('limit_input', limits.input_bytes)
        header = at(0, HEADER.size)
        count = header_check(header, budget, True)
        if size < HEADER.size + 80:
            budget.fail('truncated', size)
        tail_start = size - 80
        tail = at(tail_start, 80)
        magic, start, length = FOOT.unpack_from(tail)
        if magic != b'GOCE':
            budget.fail('footer_magic', tail_start)
        if length != count * ENTRY.size:
            budget.fail('directory', tail_start + 12)
        if start < HEADER.size or start + length != tail_start:
            budget.fail('directory', tail_start + 4)
        directory = at(start, length)
        if hashlib.sha256(header + directory + tail[:16]).digest() != tail[16:48]:
            budget.fail('directory_sha', tail_start + 16)
        entries = {}
        previous, end = -1, HEADER.size
        for index, (key, position, span) in enumerate(ENTRY.iter_unpack(directory)):
            offset = start + index * ENTRY.size
            budget.tick(offset)
            if key <= previous:
                budget.fail('id_order', offset)
            if position != end:
                budget.fail('directory', offset + 4)
            if not 13 <= span <= limits.payload + 13 or position + span > start:
                budget.fail('directory', offset + 12)
            entries[key] = position, span
            previous, end = key, position + span
        if end != start:
            budget.fail('directory', tail_start + 4)
        if glyph_id not in entries:
            budget.fail('glyph_missing')
        with tempfile.TemporaryFile() as store:
            cached = {}
            used = 0

            def load(key):
                nonlocal used
                if key in cached:
                    kind, pos, length, source = cached[key]
                    store.seek(pos)
                    return kind, read_exact(store, length, pos, budget), source
                pos, span = entries[key]
                record = at(pos, RECORD.size)
                actual, kind = record_check(record, pos, budget)
                if actual != key:
                    budget.fail('directory', pos)
                length = RECORD.unpack(record)[2]
                if length + 13 != span:
                    budget.fail('directory', pos + 5)
                source = pos + RECORD.size
                payload = at(source, length)
                crc = at(source + length, 4)
                body = unpack_body(record, payload, crc, pos, budget)
                if used + len(body) > limits.scratch:
                    budget.fail('limit_scratch', source)
                store.seek(used)
                write_all(store.write, body, budget, 'scratch')
                cached[key] = kind, used, len(body), source
                used += len(body)
                return kind, body, source

            ends, points = expand(glyph_id, load, budget, entries, output=True)
        data = RAW.pack(b'GOR1', 1) + glyph_id.to_bytes(4, 'little') + b'\0' + raw_body(ends, points)
        return data, dict(count=1, loaded=len(cached), directory_count=count,
                          output_sha256=hashlib.sha256(data).hexdigest(),
                          output_bytes=len(data), scope='directory_and_closure')
    except OSError as exc:
        raise CodecError('io', 'pack') from exc
