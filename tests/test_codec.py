import hashlib
import io
import os
from pathlib import Path
import select
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from glyph_outline_container import CodecError, Decoder, Encoder, Limits, glyph
from oracle import block, expanded, open_pack, pack, raw, raw_record

ID = (1, 0, 0, 1)
MIN, MAX = -(2**31), 2**31 - 1
SIMPLE = {1: (0, [[(0, 0, 1)]])}
# Hand-laid fields: counts 1/1, contour size 1, deltas 0/0, run (1,1).
GOLD_BODY = bytes.fromhex('010001000100000101')
GOLD_RAW = bytes.fromhex('474f5231010000000100000000010001000000000000000000000001')
GOLD_PACK = bytes.fromhex(
    '474f433101000100000001000000000900000001000100010000010103ed5a89'
    '010000000a0000000000000016000000474f4345200000000000000010000000'
    '7967eeb032c261c6d195a2991fa3ee39d5cfb6dd5b0a227813bf7bbb91fd457269'
    'c636e7d18415b5f0f4c158c77a30f15c5ca0dd12a1fa323ebd376e53e1e26c')
SHAPES = {1: (1, [(2, ID, 0, 0), (3, ID, 0, 0), (2, ID, 0, 0)]),
          2: (1, [(4, (1, 1, 0, 1), 2, 3)]),
          3: (1, [(4, (0, 1, 1, 0), 0, 0)]),
          4: (1, [(6, (0, 1, 1, 0), 4, 5)]),
          6: (0, [[(2, 7, 0), (2, 7, 1)], [(0, 1, 0)]]),
          7: (0, [[(MIN, MAX, 0), (MAX, MIN, 0)]]),
          9: (0, [[(0, 0, 0)] * 160]), 10: (0, [])}
CLI = [sys.executable or os.readlink("/proc/self/exe"), '-B', '-m', 'glyph_outline_container']


def convert(cls, data, size=256, **options):
    output = io.BytesIO()
    session = cls(output.write, **options)
    try:
        for start in range(0, len(data), size):
            session.feed(data[start:start + size])
        session.finish()
    finally:
        session.close()
    return output.getvalue()


def independent(shapes):
    records = []
    for key, shape in sorted(shapes.items()):
        body = raw_record(key, shape)[5:]
        records.append(block(key, shape[0], body if shape[0] else GOLD_BODY, body))
    return pack(records)


def redigest(data):
    tail = len(data) - 80
    start = int.from_bytes(data[tail+4:tail+12], 'little')
    data[-64:-32] = hashlib.sha256(data[:10] + data[start:tail+16]).digest()
    data[-32:] = hashlib.sha256(data[:-32]).digest()
    return data


class CodecTests(unittest.TestCase):
    def bad(self, cls, data, category, offset=None, **kwargs):
        for chunk in (1, 7, 65536):
            with self.subTest(chunk=chunk), self.assertRaises(CodecError) as raised:
                convert(cls, data, chunk, **kwargs)
            self.assertEqual(raised.exception.category, category)
            if offset is not None:
                self.assertEqual(raised.exception.offset, offset)

    def test_golden_and_empty(self):
        self.assertEqual(raw(SIMPLE), GOLD_RAW)
        self.assertEqual(independent(SIMPLE), GOLD_PACK)
        self.assertEqual(convert(Encoder, GOLD_RAW, 1), GOLD_PACK)
        self.assertEqual(convert(Decoder, GOLD_PACK, 1), GOLD_RAW)
        self.assertEqual(open_pack(GOLD_PACK), SIMPLE)
        self.assertEqual(convert(Encoder, raw({})), pack([]))
        self.assertEqual(convert(Decoder, pack([])), raw({}))

    def test_oracle_and_hand_calculated_transform(self):
        data = convert(Encoder, raw(SHAPES), 7)
        self.assertEqual(open_pack(data), SHAPES)
        self.assertEqual(convert(Decoder, data, 1), raw(SHAPES))
        flat = expanded(SHAPES, 1)
        self.assertEqual(flat, [[(20, 10, 0), (20, 10, 1)], [(12, 8, 0)],
                                [(7, 11, 0), (7, 11, 1)], [(5, 5, 0)],
                                [(20, 10, 0), (20, 10, 1)], [(12, 8, 0)]])
        self.assertEqual(glyph(io.BytesIO(data), 1)[0], raw({1: (0, flat)}))
        self.assertLess(len(convert(Encoder, raw({9: SHAPES[9]}))), len(raw({9: SHAPES[9]})))

    def test_all_truncations(self):
        for cls, data in ((Encoder, GOLD_RAW), (Decoder, GOLD_PACK)):
            for end in range(len(data)):
                self.bad(cls, data[:end], 'truncated', end)
            self.bad(cls, data + b'X', 'trailing', len(data))
            self.bad(cls, b'Z' + data[1:], 'magic', 0)

    def test_malformed_payload_and_record_offsets(self):
        for payload, category, offset in (
            (b'\1\0\1\0\x80', 'truncated', 24),
            (b'\1\0\1\0\x81\0\0\0\1\1', 'varint', 23),
            (GOLD_BODY[:-1] + b'\2', 'flag_run', 27),
            (GOLD_BODY[:4] + b'\0' + GOLD_BODY[5:], 'endpoint', 23),
            (b'\2\0\1\0\2\xfe\xff\xff\xff\x0f\0\2\0\0\2', 'coordinate', 30),
        ):
            self.bad(Decoder, pack([block(1, 0, payload, GOLD_RAW[13:])]), category, offset)
        data = bytearray(GOLD_RAW)
        data[17] = 1
        self.bad(Encoder, data, 'endpoint', 17)
        for offset, category in [(28, 'crc'), (64, 'directory_sha'), (96, 'pack_sha')]:
            data = bytearray(GOLD_PACK)
            data[offset] ^= 1
            self.bad(Decoder, data, category, offset)
        data = bytearray(GOLD_PACK)
        data[5] = 1
        self.bad(Decoder, data, 'reserved', 5)

    def test_directory_and_intrusion(self):
        body = GOLD_RAW[13:]
        original = pack([block(1, 0, GOLD_BODY, body), block(2, 0, GOLD_BODY, body)])
        for field, value in [(74, 31), (74, 33), (66, 23)]:
            data = bytearray(original)
            data[field] = value
            redigest(data)
            self.bad(Decoder, data, 'directory', field)
            with self.assertRaises(CodecError) as error:
                glyph(io.BytesIO(data), 1)
            self.assertEqual(error.exception.category, 'directory')
        blocks = [bytearray(block(1, 0, GOLD_BODY, body)), block(2, 0, GOLD_BODY, body)]
        blocks[0][5] += 1
        data = pack(blocks)
        self.bad(Decoder, data, 'payload_tail', 28)
        with self.assertRaisesRegex(CodecError, '^directory pack 15$'):
            glyph(io.BytesIO(data), 1)

    def test_graph_errors_with_valid_checksums(self):
        self.bad(Decoder, independent({1: (1, [(1, ID, 0, 0)])}), 'cycle', 21)
        self.bad(Decoder, independent({1: (1, [(3, ID, 0, 0)])}), 'missing_reference', 21)
        self.bad(Decoder, independent({1: (1, [(2, ID, 0, 0)]), 2: (1, [(1, ID, 0, 0)])}),
                 'cycle', 52)
        chain = {i: (1, [(i+1, ID, 0, 0)]) for i in range(1, 10)}
        chain[10] = SIMPLE[1]
        self.bad(Decoder, independent(chain), 'limit_depth', 269)
        data = independent({1: (1, [(2, ID, 0, 0)] * 2), 2: SIMPLE[1]})
        self.bad(Decoder, data, 'limit_occurrences', 37, limits=Limits(occurrences=2))
        self.bad(Decoder, data, 'limit_expanded_points', 37, limits=Limits(expanded_points=1))
        self.bad(Decoder, data, 'limit_edges', 19, limits=Limits(edges=1))
        self.bad(Decoder, data, 'limit_transforms', 37, limits=Limits(transforms=1))
        self.bad(Decoder, data, 'limit_visits', limits=Limits(visits=3))
        nested = {1: (1, [(2, (0, 0, 0, 0), 0, 0)]), 2: (1, [(3, ID, 1, 0)]),
                  3: (0, [[(MAX, 0, 1)]])}
        self.bad(Encoder, raw(nested), 'transform_range', 38)
        maximum = bytes.fromhex('0100010001feffffff0f000101')
        self.bad(Decoder, pack([block(k, v[0], raw_record(k, v)[5:] if v[0] else maximum,
                                     raw_record(k, v)[5:]) for k, v in nested.items()]),
                 'transform_range', 52)

    def test_local_does_not_read_irrelevant_records(self):
        data = bytearray(convert(Encoder, raw(SHAPES)))
        start = int.from_bytes(data[-76:-68], 'little')
        entries = {k: (pos, size) for k, pos, size in struct.iter_unpack('<IQI', data[start:-80])}
        pos, span = entries[7]
        data[pos + span - 1] ^= 1

        class Traced(io.BytesIO):
            intervals = []

            def read(self, size):
                offset = self.tell()
                out = super().read(size)
                self.intervals.append((offset, offset + len(out)))
                return out

        stream = Traced(data)
        result, info = glyph(stream, 1, limits=Limits(chunk=5))
        self.assertEqual(info['scope'], 'directory_and_closure')
        self.assertEqual(info['loaded'], 5)
        self.assertEqual(result, raw({1: (0, expanded(SHAPES, 1))}))
        self.assertTrue(all(end <= pos or begin >= pos + span for begin, end in stream.intervals))
        self.bad(Decoder, data, 'crc', pos + span - 4)

    def test_short_writes_callback_failure_and_reset(self):
        output, received = bytearray(), []

        def short(view):
            output.extend(view[:2])
            return min(len(view), 2)

        decoder = Decoder(short, lambda *record: received.append(record))
        encoder = Encoder()
        for a, b in zip(GOLD_PACK, GOLD_RAW + bytes(len(GOLD_PACK) - len(GOLD_RAW))):
            decoder.feed(bytes([a]))
            if encoder.accepted < len(GOLD_RAW):
                encoder.feed(bytes([b]))
        self.assertEqual(decoder.finish()['count'], 1)
        self.assertEqual(encoder.finish()['count'], 1)
        self.assertEqual(output, GOLD_RAW)
        self.assertEqual(received, [(1, 0, GOLD_RAW[13:])])
        decoder.reset(lambda _: 0)
        with self.assertRaisesRegex(CodecError, 'write_progress output'):
            decoder.feed(GOLD_PACK)
        with self.assertRaisesRegex(CodecError, 'session_state pack'):
            decoder.finish()
        decoder.reset(receiver=lambda *_: 1 / 0)
        with self.assertRaisesRegex(CodecError, 'callback pack 19'):
            decoder.feed(GOLD_PACK)
        decoder.reset(receiver=lambda *_: decoder.reset())
        with self.assertRaisesRegex(CodecError, 'reentrant pack'):
            decoder.feed(GOLD_PACK)
        decoder.reset(receiver=lambda *record: received.append(record))
        bad = bytearray(GOLD_PACK)
        bad[28] ^= 1
        with self.assertRaisesRegex(CodecError, 'crc pack 28'):
            decoder.feed(bad)
        self.assertEqual(len(received), 1)
        decoder.reset()
        decoder.feed(GOLD_PACK)
        self.assertEqual(decoder.finish()['count'], 1)

    def test_resource_and_deadline_preflight(self):
        self.bad(Decoder, GOLD_PACK, 'limit_payload', 15, limits=Limits(payload=8))
        self.bad(Encoder, GOLD_RAW, 'limit_scratch', 13, limits=Limits(scratch=12))
        self.bad(Decoder, GOLD_PACK, 'limit_input', 6, limits=Limits(input_bytes=110))
        decoder = Decoder(deadline=time.monotonic() - 1)
        with self.assertRaisesRegex(CodecError, 'deadline pack 0'):
            decoder.feed(GOLD_PACK)

    def test_expansion_preflight_and_deadline_during_callback(self):
        empty = {1: (1, [(2, ID, 0, 0)] * 8), 2: (0, [])}
        data = convert(Encoder, raw(empty))
        self.bad(Decoder, data, 'limit_occurrences', 69, limits=Limits(occurrences=4))
        data = convert(Encoder, raw({1: (0, [[(0, 0, 0)] * 160])}))
        self.bad(Decoder, data, 'limit_output', 19, limits=Limits(input_bytes=len(data)))
        with self.assertRaisesRegex(CodecError, 'limit_output pack'):
            glyph(io.BytesIO(data), 1, limits=Limits(input_bytes=len(data)))

        def delay(*_):
            time.sleep(0.06)

        session = Decoder(receiver=delay, limits=Limits(seconds=0.05))
        with self.assertRaisesRegex(CodecError, 'deadline pack 19'):
            session.feed(GOLD_PACK)
        self.assertIsNone(session.store)
        session.reset()
        session.feed(GOLD_PACK)
        self.assertEqual(session.finish()['count'], 1)


class CLITests(unittest.TestCase):
    def test_pipe_and_blocked_eof(self):
        with tempfile.TemporaryDirectory() as name:
            target = Path(name) / 'pack'
            with subprocess.Popen(CLI + ['encode', '-', '--output', str(target), '--chunk', '2'],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                for byte in GOLD_RAW:
                    proc.stdin.write(bytes([byte]))
                    proc.stdin.flush()
                out, err = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, (out, err))
            self.assertEqual(target.read_bytes(), GOLD_PACK)
            command = CLI + ['encode', '-', '--seconds', '0.15', '--output', str(target)]
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as proc:
                try:
                    proc.stdin.write(GOLD_RAW)
                    proc.stdin.flush()
                    self.assertEqual(proc.wait(timeout=3), 1)
                    self.assertIn(b'deadline raw', proc.stderr.read())
                    self.assertEqual(target.read_bytes(), GOLD_PACK)
                    self.assertEqual(list(Path(name).glob('*.part')), [])
                finally:
                    if proc.poll() is None:
                        proc.kill()

    def test_kill_before_publish_contention_and_recovery(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            for action in ('encode', 'decode', 'glyph'):
                with self.subTest(action=action):
                    source, target = directory / 'source', directory / 'target'
                    source.write_bytes(GOLD_RAW if action == 'encode' else GOLD_PACK)
                    target.write_bytes(b'old published contents')
                    command = CLI + [action, str(source), '--output', str(target)]
                    if action == 'glyph':
                        command += ['--id', '1']
                    ready_read, ready_write = os.pipe()
                    release_read, release_write = os.pipe()
                    env = dict(os.environ, GOC_TEST_BARRIER='1', GOC_TEST_READY_FD=str(ready_write),
                               GOC_TEST_RELEASE_FD=str(release_read))
                    try:
                        with subprocess.Popen(command, env=env, pass_fds=(ready_write, release_read),
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                            try:
                                self.assertTrue(select.select([ready_read], [], [], 5)[0])
                                self.assertEqual(os.read(ready_read, 1), b'R')
                                other = subprocess.run(command, capture_output=True, timeout=5)
                                self.assertEqual(other.returncode, 1, other.stderr)
                                self.assertEqual(other.stderr, b'busy output\n')
                                os.kill(proc.pid, signal.SIGKILL)
                                killed_out, killed_err = proc.communicate(timeout=5)
                                self.assertEqual(proc.returncode, -signal.SIGKILL)
                                self.assertEqual(target.read_bytes(), b'old published contents')
                                self.assertEqual(len(list(directory.glob('*.part'))), 1)
                            finally:
                                if proc.poll() is None:
                                    proc.kill()
                    finally:
                        for fd in (ready_read, ready_write, release_read, release_write):
                            os.close(fd)
                    restarted = subprocess.run(command, capture_output=True, timeout=5)
                    self.assertEqual(restarted.returncode, 0, restarted.stderr)
                    self.assertEqual(list(directory.glob('*.part')), [])
                    self.assertEqual(target.read_bytes(), GOLD_PACK if action == 'encode' else GOLD_RAW)
                    print(f'{action}: SIGKILL {proc.pid}, exit {proc.returncode}, old bytes preserved, '
                          f'contention exit {other.returncode}, restart exit {restarted.returncode}; '
                          f'command={command!r}; killed stdout={killed_out!r}; killed stderr={killed_err!r}; '
                          f'contention stdout={other.stdout!r}; contention stderr={other.stderr!r}; '
                          f'restart stdout={restarted.stdout!r}; restart stderr={restarted.stderr!r}')

    def test_rejects_alias_and_preserves_old_on_bad_input(self):
        with tempfile.TemporaryDirectory() as name:
            src, out = Path(name) / 'src', Path(name) / 'out'
            src.write_bytes(b'bad input')
            out.write_bytes(b'old')
            cmd = CLI + ['decode', str(src), '--output']
            result = subprocess.run(cmd + [str(out)], capture_output=True, timeout=5)
            self.assertEqual(result.stderr, b'truncated pack 9\n')
            self.assertEqual(out.read_bytes(), b'old')
            out.unlink()
            out.symlink_to(src)
            self.assertEqual(subprocess.run(cmd + [str(out)], capture_output=True, timeout=5).stderr,
                             b'target_type output\n')
            out.unlink()
            os.link(src, out)
            self.assertEqual(subprocess.run(cmd + [str(out)], capture_output=True, timeout=5).stderr,
                             b'same_file output\n')
