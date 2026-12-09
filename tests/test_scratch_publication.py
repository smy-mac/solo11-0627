"""Regression tests for bounded-scratch decode publication and top-down transforms."""
import hashlib
import io
import os
from pathlib import Path
import select
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from glyph_outline_container import CodecError, Decoder, Encoder, Limits, glyph
from large_fixture import (FORGE_OFFSET, GOC_SIZE, GOR_SIZE, SCRATCH_19MIB, forged_goc,
                           legal_goc, legal_gor)
from oracle import expanded, open_pack, raw

CLI = [sys.executable or os.readlink('/proc/self/exe'), '-B', '-m',
       'glyph_outline_container']
TIGHT = Limits(scratch=SCRATCH_19MIB)
MIN, MAX = -(2 ** 31), 2 ** 31 - 1


def feed(session, data, chunk=1 << 14):
    for start in range(0, len(data), chunk):
        session.feed(data[start:start + chunk])


def decode_bytes(data, limits=None, chunk=1 << 14):
    buf = io.BytesIO()
    session = Decoder(buf.write, limits=limits)
    try:
        feed(session, data, chunk)
        result = session.finish()
    finally:
        session.close()
    return buf.getvalue(), result


class LargeFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gor = legal_gor()
        cls.goc = legal_goc()
        cls.forged = forged_goc()

    def test_sizes_and_independent_roundtrip(self):
        self.assertEqual(len(self.gor), GOR_SIZE)
        self.assertEqual(len(self.goc), GOC_SIZE)
        self.assertEqual(len(self.forged), GOC_SIZE)
        # Independent oracle reads the pack and reproduces every definition.
        shapes = open_pack(self.goc)
        self.assertEqual(len(shapes), 422)
        self.assertEqual(raw(shapes), self.gor)
        # Decode at the tight scratch limit reproduces the GOR1 byte-for-byte.
        for chunk in (1, 7, 4096, 65536):
            decoded, result = decode_bytes(self.goc, TIGHT, chunk)
            self.assertEqual(decoded, self.gor)
            self.assertLessEqual(result['scratch_peak'], SCRATCH_19MIB)
        # Re-encoding the published GOR1 reproduces the original pack exactly.
        buf = io.BytesIO()
        encoder = Encoder(buf.write)
        feed(encoder, decoded)
        encoder.finish()
        encoder.close()
        self.assertEqual(buf.getvalue(), self.goc)

    def test_backed_decode_counts_single_output_file(self):
        # A seekable backing file doubles as the body store, so the only
        # private data file is the output itself and its peak equals GOR_SIZE.
        backing = io.BytesIO()
        session = Decoder(backing.write, limits=TIGHT, private_output=True,
                          backing=backing)
        try:
            feed(session, self.goc)
            result = session.finish()
            self.assertIsNone(session.store)
        finally:
            session.close()
        self.assertEqual(backing.getvalue(), self.gor)
        self.assertEqual(result['scratch_peak'], GOR_SIZE)
        self.assertLessEqual(result['scratch_peak'], SCRATCH_19MIB)

    def test_nonbacked_decode_uses_body_store_and_tight_cap_rejects(self):
        # Without a backing, validated bodies occupy a separate private store.
        decoded, result = decode_bytes(self.goc, TIGHT)
        self.assertEqual(decoded, self.gor)
        self.assertEqual(result['scratch_peak'], GOR_SIZE - 2118)
        # A smaller cap is rejected before it would be exceeded.
        with self.assertRaises(CodecError) as raised:
            decode_bytes(self.goc, Limits(scratch=1 << 20))
        self.assertEqual(raised.exception.category, 'limit_scratch')
        self.assertEqual(raised.exception.role, 'pack')

    def test_glyph_id_one_two_ordered_contours(self):
        data, info = glyph(io.BytesIO(self.goc), 1, limits=TIGHT)
        points, contours = struct.unpack_from('<HH', data, 13)
        ends = struct.unpack_from('<HH', data, 17)
        self.assertEqual((points, contours, ends), (8192, 2, (4095, 8191)))
        base = 21
        first = [struct.unpack_from('<iiB', data, base + 9 * i) for i in range(4096)]
        second = [struct.unpack_from('<iiB', data, base + 9 * (4096 + i))
                  for i in range(4096)]
        # Contour 1: leaf (k,k) via ID 2 identity then ID 1's -MAX x translation.
        self.assertEqual(first[0], (-(2 ** 31) + 2, 1, 0))
        self.assertEqual(first[-1], (-(2 ** 31) + 4097, 4096, 0))
        # Contour 2: leaf referenced directly with no translation.
        self.assertEqual(second[0], (1, 1, 0))
        self.assertEqual(second[-1], (4096, 4096, 0))
        self.assertTrue(all(p[2] == 0 for p in first + second))
        self.assertEqual(info['scope'], 'directory_and_closure')

    def test_forgery_rejected_transform_range_68(self):
        for chunk in (1, 7, 65536):
            with self.assertRaises(CodecError) as raised:
                decode_bytes(self.forged, TIGHT, chunk)
            self.assertEqual((raised.exception.category, raised.exception.role,
                              raised.exception.offset),
                             ('transform_range', 'pack', FORGE_OFFSET))
        # Verify-only (no writer, temp body store) reports the identical diagnostic.
        session = Decoder(limits=TIGHT)
        with self.assertRaises(CodecError) as raised:
            feed(session, self.forged, 7)
            session.finish()
        self.assertEqual((raised.exception.category, raised.exception.offset),
                         ('transform_range', FORGE_OFFSET))
        session.close()


class TopDownTransformTests(unittest.TestCase):
    def _pack(self, shapes):
        buf = io.BytesIO()
        encoder = Encoder(buf.write)
        encoder.feed(raw(shapes))
        encoder.finish()
        encoder.close()
        return buf.getvalue()

    def test_outer_translation_accumulates_top_down(self):
        identity = (1, 0, 0, 1)
        # Each edge keeps points in i32; the boundary result is reached via accumulation.
        shapes = {3: (0, [[(10, 1, 0)]]),
                  2: (1, [(3, identity, 5, 0)]),
                  1: (1, [(2, identity, MAX - 15, 0)])}
        pack = self._pack(shapes)
        data, _ = glyph(io.BytesIO(pack), 1)
        self.assertEqual(data, raw({1: (0, expanded(shapes, 1))}))
        base = 17 + 2
        self.assertEqual(struct.unpack_from('<iiB', data, base), (MAX, 1, 0))

    def test_inner_overflow_cannot_be_rescued_by_outer(self):
        identity = (1, 0, 0, 1)
        shapes = {3: (0, [[(MAX, 5, 0)]]),
                  2: (1, [(3, identity, 10, 0)]),       # MAX+10 overflows here
                  1: (1, [(2, identity, -10, 0)])}
        with self.assertRaises(CodecError) as raised:
            self._pack(shapes)
        self.assertEqual(raised.exception.category, 'transform_range')

    def test_matrix_composition_matches_oracle(self):
        shapes = {4: (0, [[(3, 4, 1), (5, -2, 0)]]),
                  3: (1, [(4, (1, 1, 0, 1), 2, -1)]),
                  2: (1, [(3, (0, 1, -1, 0), -3, 7)]),
                  1: (1, [(2, (2, 0, 0, 2), 10, -10)])}
        pack = self._pack(shapes)
        data, _ = glyph(io.BytesIO(pack), 1)
        self.assertEqual(data, raw({1: (0, expanded(shapes, 1))}))


class MalformedPublicationTests(unittest.TestCase):
    """Diagnostics and preservation are chunk-invariant under the tight cap."""

    def _decode(self, data, limits=None):
        seen = set()
        for chunk in (1, 7, 65536):
            with self.assertRaises(CodecError) as raised:
                decode_bytes(data, limits or TIGHT, chunk)
            seen.add((raised.exception.category, raised.exception.role,
                      raised.exception.offset))
        self.assertEqual(len(seen), 1)
        return next(iter(seen))

    def test_truncation_trailing_and_digest_damage(self):
        from gold import GOLD_PACK
        self.assertEqual(self._decode(GOLD_PACK[:40])[0], 'truncated')
        self.assertEqual(self._decode(GOLD_PACK + b'Q')[0], 'trailing')
        damaged = bytearray(GOLD_PACK)
        damaged[-1] ^= 1
        self.assertEqual(self._decode(bytes(damaged))[0], 'pack_sha')
        damaged = bytearray(GOLD_PACK)
        damaged[28] ^= 1
        self.assertEqual(self._decode(bytes(damaged))[0], 'crc')

    def test_illegal_payload_and_fake_directory(self):
        from gold import GOLD_BODY, GOLD_PACK, GOLD_RAW
        from oracle import block, pack as oracle_pack
        bad_payload = bytearray(GOLD_PACK)
        bad_payload[27] = 2
        self.assertEqual(self._decode(bytes(bad_payload))[0], 'flag_run')
        body, payload = GOLD_RAW[13:], GOLD_BODY
        original = bytearray(oracle_pack([block(1, 0, payload, body),
                                          block(2, 0, payload, body)]))
        tail = len(original) - 80
        start = int.from_bytes(original[tail + 4:tail + 12], 'little')
        original[74] = 31
        original[-64:-32] = hashlib.sha256(
            bytes(original[:10]) + bytes(original[start:tail + 16])).digest()
        original[-32:] = hashlib.sha256(bytes(original[:-32])).digest()
        category, role, offset = self._decode(bytes(original))
        self.assertEqual((category, role), ('directory', 'pack'))

    def test_tightened_expansion_limits(self):
        identity = (1, 0, 0, 1)
        edge = struct.Struct('<I4bii')
        compound = struct.pack('<H', 2) + edge.pack(2, *identity, 0, 0) + edge.pack(
            2, *identity, 0, 0)
        leaf = (struct.pack('<HH', 1, 1) + struct.pack('<H', 0)
                + struct.pack('<iiB', 0, 0, 1))
        gor = (b'GOR1' + struct.pack('<I', 2) + struct.pack('<I', 1) + b'\x01'
               + compound + struct.pack('<I', 2) + b'\x00' + leaf)
        buf = io.BytesIO()
        encoder = Encoder(buf.write)
        encoder.feed(gor)
        encoder.finish()
        encoder.close()
        pack = buf.getvalue()
        for limit, expected in (
                (Limits(scratch=SCRATCH_19MIB, occurrences=1), 'limit_occurrences'),
                (Limits(scratch=SCRATCH_19MIB, expanded_points=1), 'limit_expanded_points'),
                (Limits(scratch=SCRATCH_19MIB, transforms=1), 'limit_transforms'),
                (Limits(scratch=SCRATCH_19MIB, visits=3), 'limit_visits')):
            self.assertEqual(self._decode(pack, limit)[0], expected)


class PublicationSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gor = legal_gor()
        cls.goc = legal_goc()
        cls.forged = forged_goc()

    def _workdir(self):
        return tempfile.mkdtemp(prefix='goc-pub-')

    def test_file_and_stdin_publish_under_cap(self):
        for use_stdin in (False, True):
            work = self._workdir()
            source = Path(work) / 'in.goc'
            target = Path(work) / 'out.gor'
            source.write_bytes(self.goc)
            command = CLI + ['decode', '-' if use_stdin else str(source), '--output',
                             str(target), '--scratch', str(SCRATCH_19MIB)]
            if use_stdin:
                proc = subprocess.run(command, input=self.goc, capture_output=True)
            else:
                proc = subprocess.run(command, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(target.read_bytes(), self.gor)
            self.assertEqual(list(Path(work).glob('*.part')), [])

    def test_forgery_preserves_old_target(self):
        work = self._workdir()
        target = Path(work) / 'out.gor'
        target.write_bytes(b'old published contents')
        proc = subprocess.run(
            CLI + ['decode', '-', '--output', str(target), '--scratch',
                   str(SCRATCH_19MIB)], input=self.forged, capture_output=True)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr, b'transform_range pack 68\n')
        self.assertEqual(target.read_bytes(), b'old published contents')
        self.assertEqual(list(Path(work).glob('*.part')), [])

    def test_target_stable_while_pipe_open(self):
        work = self._workdir()
        target = Path(work) / 'out.gor'
        # Pre-publish so there is a readable old target to observe.
        subprocess.run(CLI + ['decode', '-', '--output', str(target), '--scratch',
                              str(SCRATCH_19MIB)], input=self.goc, check=True,
                       capture_output=True)
        before = target.read_bytes()
        proc = subprocess.Popen(
            CLI + ['decode', '-', '--output', str(target), '--scratch',
                   str(SCRATCH_19MIB), '--seconds', '30'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        proc.stdin.write(self.goc)
        proc.stdin.flush()
        try:
            for _ in range(5):
                time.sleep(0.1)
                self.assertEqual(target.read_bytes(), before)
            self.assertTrue(list(Path(work).glob('*.part')))
        finally:
            proc.stdin.close()
        self.assertEqual(proc.wait(timeout=30), 0)
        proc.stdout.close()
        proc.stderr.close()
        self.assertEqual(target.read_bytes(), self.gor)
        self.assertEqual(list(Path(work).glob('*.part')), [])

    def test_write_fault_preserves_old_target(self):
        work = self._workdir()
        source = Path(work) / 'in.goc'
        target = Path(work) / 'out.gor'
        source.write_bytes(self.goc)
        target.write_bytes(b'OLD-WRITE')
        os.chmod(work, 0o500)
        try:
            proc = subprocess.run(
                CLI + ['decode', str(source), '--output', str(target), '--scratch',
                       str(SCRATCH_19MIB)], capture_output=True)
        finally:
            os.chmod(work, 0o700)
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(proc.stderr.startswith(b'io output'))
        self.assertEqual(target.read_bytes(), b'OLD-WRITE')

    def test_sigkill_then_rerun_publishes(self):
        work = self._workdir()
        source = Path(work) / 'in.goc'
        target = Path(work) / 'out.gor'
        source.write_bytes(self.goc)
        target.write_bytes(b'OLD-KILL')
        ready_read, ready_write = os.pipe()
        release_read, release_write = os.pipe()
        env = dict(os.environ, GOC_TEST_BARRIER='1',
                   GOC_TEST_READY_FD=str(ready_write),
                   GOC_TEST_RELEASE_FD=str(release_read))
        command = CLI + ['decode', str(source), '--output', str(target),
                         '--scratch', str(SCRATCH_19MIB)]
        try:
            with subprocess.Popen(command, env=env, pass_fds=(ready_write, release_read),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                self.assertTrue(select.select([ready_read], [], [], 10)[0])
                self.assertEqual(os.read(ready_read, 1), b'R')
                contention = subprocess.run(command, capture_output=True)
                self.assertEqual(contention.returncode, 1)
                self.assertEqual(contention.stderr, b'busy output\n')
                os.kill(proc.pid, signal.SIGKILL)
                proc.communicate(timeout=10)
            self.assertEqual(target.read_bytes(), b'OLD-KILL')
            self.assertEqual(len(list(Path(work).glob('*.part'))), 1)
        finally:
            for fd in (ready_read, ready_write, release_read, release_write):
                os.close(fd)
        restarted = subprocess.run(command, capture_output=True)
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        self.assertEqual(target.read_bytes(), self.gor)
        self.assertEqual(list(Path(work).glob('*.part')), [])


class MeasuredScratchTests(unittest.TestCase):
    """Two concurrent decode processes measured externally from /proc/<pid>/fd."""

    @classmethod
    def setUpClass(cls):
        cls.gor = legal_gor()
        cls.goc = legal_goc()
        cls.forged = forged_goc()

    @staticmethod
    def _private_data_bytes(pid):
        """Sum logical sizes of held private publication data files (.part/deleted)."""
        total = 0
        for fd_path in Path(f'/proc/{pid}/fd').glob('*'):
            try:
                link = os.readlink(fd_path)
                info = os.stat(fd_path)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if '.part' in os.path.basename(link) or 'deleted' in link:
                total += info.st_size
        return total

    def test_two_pipes_measured_peak_within_cap(self):
        work = Path(tempfile.mkdtemp(prefix='goc-measured-'))
        old_bytes = b'previously-published-target' * 64
        targets = {}
        procs = {}
        for tag, blob in (('legal', self.goc), ('forged', self.forged)):
            target = work / tag / 'restored.gor'
            target.parent.mkdir(parents=True)
            target.write_bytes(old_bytes)
            proc = subprocess.Popen(
                CLI + ['decode', '-', '--output', str(target), '--scratch',
                       str(SCRATCH_19MIB), '--chunk', '4096'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            procs[tag] = (proc, blob, target)
            targets[tag] = target

        peaks = {tag: 0 for tag in procs}
        stop = threading.Event()

        def sample(pid, tag):
            while not stop.is_set():
                peaks[tag] = max(peaks[tag], self._private_data_bytes(pid))
                time.sleep(0.001)

        threads = [threading.Thread(target=sample, args=(proc.pid, tag), daemon=True)
                   for tag, (proc, _, _) in procs.items()]
        for thread in threads:
            thread.start()

        blobs = {tag: blob for tag, (_, blob, _) in procs.items()}
        cursors = {tag: 0 for tag in procs}
        pending = set(procs)
        try:
            while pending:
                for tag in list(pending):
                    proc = procs[tag][0]
                    if cursors[tag] < len(blobs[tag]):
                        end = min(cursors[tag] + 65536, len(blobs[tag]))
                        try:
                            proc.stdin.write(blobs[tag][cursors[tag]:end])
                            proc.stdin.flush()
                        except BrokenPipeError:
                            pass
                        cursors[tag] = end
                    elif not proc.stdin.closed:
                        proc.stdin.close()
                    if proc.poll() is not None:
                        pending.discard(tag)
                if pending:
                    time.sleep(0.002)
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=5)

        outcomes = {}
        for tag, (proc, _, target) in procs.items():
            proc.wait(timeout=60)
            stderr = proc.stderr.read().decode().strip()
            proc.stdout.close()
            proc.stderr.close()
            outcomes[tag] = (proc.returncode, stderr, target.read_bytes(), peaks[tag])

        legal_rc, legal_err, legal_bytes, legal_peak = outcomes['legal']
        forged_rc, forged_err, forged_bytes, forged_peak = outcomes['forged']
        self.assertEqual((legal_rc, legal_err), (0, ''))
        self.assertEqual(legal_bytes, self.gor)
        self.assertEqual((forged_rc, forged_err), (1, 'transform_range pack 68'))
        self.assertEqual(forged_bytes, old_bytes)
        # Every measured operation stays under the 19 MiB private-data cap.
        self.assertLessEqual(max(legal_peak, forged_peak), SCRATCH_19MIB)
        # The external measurement corroborates the single output-file peak.
        self.assertEqual(legal_peak, GOR_SIZE)
        self.assertEqual(list(work.rglob('*.part')), [])


if __name__ == '__main__':
    unittest.main()
