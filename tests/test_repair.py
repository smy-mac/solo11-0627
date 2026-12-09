"""Regression tests for GOCR1 repair archive/restore entries.

Covers the guaranteed damage model (any <=4096 contiguous overwrite, <=4096 tail
truncation, boundary/header/directory damage, zero-byte tiny packs, intact
copies), repair-file corruption diagnostics, cross-process/cwd CLI use,
same-file rejection, SIGKILL-before-publish reruns and second-location reuse.
The heavier seed-86271 resource campaign and the 340-glyph near-limit case live
in tools/verify_repair.py.
"""
import hashlib
import io
import json
import os
import select
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import glyph_outline_container as goc_pkg
from glyph_outline_container import CodecError, Encoder, Limits
from glyph_outline_container.cli import operate
from glyph_outline_container.repair import (
    REPAIR_BLOCK, REPAIR_MAGIC, create_repair, restore_pack)
from oracle import block, pack, raw, raw_record

ROOT = Path(goc_pkg.__file__).resolve().parents[1]
CLI = [sys.executable or os.readlink('/proc/self/exe'), '-B', '-m',
       'glyph_outline_container']
ENV = dict(os.environ, PYTHONPATH=str(ROOT))
SHA = - (1 << 31)
MAX = (1 << 31) - 1
ID = (1, 0, 0, 1)
GOLD_PACK = bytes.fromhex(
    '474f433101000100000001000000000900000001000100010000010103ed5a89'
    '010000000a0000000000000016000000474f4345200000000000000010000000'
    '7967eeb032c261c6d195a2991fa3ee39d5cfb6dd5b0a227813bf7bbb91fd457269'
    'c636e7d18415b5f0f4c158c77a30f15c5ca0dd12a1fa323ebd376e53e1e26c')
GOLD_RAW = bytes.fromhex(
    '474f5231010000000100000000010001000000000000000000000001')


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def encode_pack(shapes, chunk=4093):
    buffer = io.BytesIO()
    session = Encoder(buffer.write, limits=Limits(chunk=chunk))
    try:
        session.feed(raw(shapes))
        session.finish()
    finally:
        session.close()
    return buffer.getvalue()


def cycle_pack():
    return pack([block(1, 1, raw_record(1, (1, [(1, ID, 0, 0)]))[5:],
                       raw_record(1, (1, [(1, ID, 0, 0)]))[5:])])


def range_pack():
    nested = {1: (1, [(2, (0, 0, 0, 0), 0, 0)]),
              2: (1, [(3, ID, 1, 0)]),
              3: (0, [[(MAX, 0, 1)]])}
    records = []
    for key, shape in nested.items():
        body = raw_record(key, shape)[5:]
        payload = body if shape[0] else bytes.fromhex(
            '0100010001feffffff0f000101')
        records.append(block(key, shape[0], payload, body))
    return pack(records)


def mid_pack():
    import random
    rng = random.Random(86271)
    shapes = {}
    for glyph in range(1, 61):
        contours = []
        for _ in range(3):
            line = []
            x = y = 0
            for point in range(48):
                x += rng.randint(-400, 400)
                y += rng.randint(-400, 400)
                line.append((x, y, (glyph + point) & 1))
            contours.append(line)
        shapes[glyph] = (0, contours)
    return encode_pack(shapes)


def damage_overwrite(data, start, length, pattern=0xFF):
    damaged = bytearray(data)
    segment = damaged[start:start + length]
    damaged[start:start + length] = bytes(value ^ pattern for value in segment)
    return bytes(damaged)


class RepairCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='goc-repair-test-')
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def archive(self, data, name='pack.goc', repair_name='pack.gocr', **kwargs):
        pack = self.dir / name
        pack.write_bytes(data)
        repair = self.dir / repair_name
        result = create_repair(pack, repair, limits=Limits(), **kwargs)
        return pack, repair, result

    def restore_bytes(self, damaged, repair, digest, out_name='restored.goc',
                     **kwargs):
        damaged_path = self.dir / 'damaged.goc'
        damaged_path.write_bytes(damaged)
        out = self.dir / out_name
        result = restore_pack(damaged_path, repair, digest, out,
                              limits=Limits(), **kwargs)
        return out.read_bytes(), result

    def test_archive_rejects_graph_and_checksum_failures(self):
        for bad, category in ((cycle_pack(), 'cycle'), (range_pack(),
                                                       'transform_range')):
            with self.subTest(category=category):
                pack = self.dir / f'{category}.goc'
                pack.write_bytes(bad)
                repair = self.dir / f'{category}.gocr'
                with self.assertRaises(CodecError) as raised:
                    create_repair(pack, repair, limits=Limits())
                self.assertEqual(raised.exception.category, category)
                self.assertFalse(repair.exists())
                self.assertEqual(list(self.dir.glob('.goc-*.part')), [])

        corrupted = bytearray(GOLD_PACK)
        corrupted[28] ^= 1
        pack = self.dir / 'crc.goc'
        pack.write_bytes(bytes(corrupted))
        with self.assertRaises(CodecError) as raised:
            create_repair(pack, self.dir / 'crc.gocr', limits=Limits())
        self.assertEqual(raised.exception.category, 'crc')

    def test_repair_format_and_size_budget(self):
        pack, repair, result = self.archive(GOLD_PACK)
        data = repair.read_bytes()
        self.assertEqual(data[:4], REPAIR_MAGIC)
        self.assertEqual(data[4], 1)
        self.assertEqual(struct.unpack_from('<H', data, 6)[0], REPAIR_BLOCK)
        self.assertEqual(struct.unpack_from('<Q', data, 12)[0], len(GOLD_PACK))
        self.assertEqual(data[24:56], hashlib.sha256(GOLD_PACK).digest())
        self.assertEqual(result['pack_sha256'], sha256(GOLD_PACK))
        self.assertEqual(result['repair_bytes'], len(data))
        self.assertLessEqual(len(data) * 100,
                             28 * len(GOLD_PACK) + 12 * 1024 * 100)
        self.assertLessEqual(result['staging_peak_bytes'], 48 << 20)
        self.assertLessEqual(result['max_io_request'], 64 << 10)
        # The embedded repair self-digest covers everything before it.
        self.assertEqual(data[-32:],
                         hashlib.sha256(data[:-32]).digest())

    def test_tiny_pack_exhaustive_truncations_and_single_byte_damage(self):
        for label, original in (('gold', GOLD_PACK),
                               ('empty', pack([])),
                               ('variant128', encode_pack(
                                   {1: (0, [[(1, 0, 1)]])}))):
            with self.subTest(label=label, size=len(original)):
                _, repair, result = self.archive(original, name=f'{label}.goc',
                                                repair_name=f'{label}.gocr')
                digest = result['pack_sha256']
                # Every pure tail truncation, including zero bytes.
                for cut in range(len(original) + 1):
                    damaged = original[:len(original) - cut]
                    recovered, info = self.restore_bytes(
                        damaged, repair, digest, out_name=f'out-{label}.goc')
                    self.assertEqual(recovered, original,
                                     f'truncation cut={cut}')
                    self.assertEqual(info['recovery'],
                                     'intact' if cut == 0 else 'parity')
                # Every single-byte equal-length overwrite.
                for offset in range(len(original)):
                    damaged = damage_overwrite(original, offset, 1)
                    recovered, info = self.restore_bytes(
                        damaged, repair, digest, out_name=f'out-{label}.goc')
                    self.assertEqual(recovered, original,
                                     f'byte overwrite at {offset}')
                # A few multi-byte windows, including a full-file overwrite.
                for start, length in ((0, min(16, len(original))),
                                      (max(0, len(original) - 16), 16),
                                      (0, len(original))):
                    if start + length > len(original):
                        continue
                    damaged = damage_overwrite(original, start, length,
                                               pattern=0x3C)
                    recovered, _ = self.restore_bytes(
                        damaged, repair, digest, out_name=f'out-{label}.goc')
                    self.assertEqual(recovered, original)

    def test_mid_pack_boundary_header_directory_and_random_damage(self):
        original = mid_pack()
        self.assertGreater(len(original), 2 * REPAIR_BLOCK)
        _, repair, result = self.archive(original)
        digest = result['pack_sha256']
        n = len(original)

        cases = []
        # Every 4096 grid boundary crossed by a 4096-byte window.
        for boundary in range(REPAIR_BLOCK, n - REPAIR_BLOCK - 1, REPAIR_BLOCK):
            cases.append((f'cross-{boundary}',
                          damage_overwrite(original, boundary - 1, 4096)))
        # Header, directory and footer regions.
        cases += [
            ('header10', damage_overwrite(original, 0, 10)),
            ('header4096', damage_overwrite(original, 0, min(4096, n))),
            ('footer', damage_overwrite(original, n - 80, 80)),
            ('tail4096-overwrite', damage_overwrite(original, n - 4096, 4096)),
            ('last-byte', damage_overwrite(original, n - 1, 1)),
        ]
        # Tail truncations at the quantum edge.
        for cut in (1, 2, 4095, 4096):
            cases.append((f'trunc-{cut}', original[:n - cut]))
        # Deterministic random windows of varied lengths/positions.
        rng = __import__('random').Random(20261209)
        for _ in range(24):
            length = rng.choice([1, 2, 7, 64, 1024, 4095, 4096])
            start = rng.randrange(0, n - length + 1)
            damaged = bytearray(original)
            damaged[start:start + length] = bytes(
                rng.randrange(256) for _ in range(length))
            cases.append((f'rand-{start}-{length}', bytes(damaged)))

        for label, damaged in cases:
            with self.subTest(case=label):
                recovered, info = self.restore_bytes(
                    damaged, repair, digest, out_name='mid-out.goc')
                self.assertEqual(recovered, original)
                self.assertLessEqual(info['staging_peak_bytes'], 48 << 20)
                self.assertLessEqual(info['max_io_request'], 64 << 10)
                # The recovered artifact really passes the existing verify.
                verified = operate('verify', self.dir / 'mid-out.goc',
                                    limits=Limits())
                self.assertEqual(verified['scope'], 'full')

    def test_intact_copy_and_second_location_reuse(self):
        original = mid_pack()
        _, repair, result = self.archive(original)
        digest = result['pack_sha256']
        n = len(original)
        repair_before = repair.read_bytes()

        first = damage_overwrite(original, 12345 % max(1, n - 4096), 4096)
        recovered1, info1 = self.restore_bytes(
            first, repair, digest, out_name='copy1.goc')
        self.assertEqual(recovered1, original)
        self.assertTrue((self.dir / 'copy1.goc').exists())

        second_start = (n // 2) & ~(REPAIR_BLOCK - 1) - 1
        second = damage_overwrite(original, max(0, second_start), 4096,
                                  pattern=0x5A)
        recovered2, info2 = self.restore_bytes(
            second, repair, digest, out_name='copy2.goc')
        self.assertEqual(recovered2, original)
        self.assertNotEqual(info1['recovered_blocks'],
                             info2['recovered_blocks'])

        # The published repair file and the archived input stay untouched.
        self.assertEqual(repair.read_bytes(), repair_before)
        self.assertEqual((self.dir / 'pack.goc').read_bytes(), original)

    def test_repair_file_corruption_diagnostics_and_old_target_kept(self):
        pack_a = GOLD_PACK
        pack_b = encode_pack({1: (0, [[(1, 0, 1)]])})
        self.assertEqual(len(pack_b), len(pack_a))
        pa, ra, res_a = self.archive(pack_a, name='a.goc', repair_name='a.gocr')
        pb, rb, res_b = self.archive(pack_b, name='b.goc', repair_name='b.gocr')
        digest_a = res_a['pack_sha256']

        damaged = damage_overwrite(pack_a, 0, 32)
        damaged_path = self.dir / 'damaged.goc'
        damaged_path.write_bytes(damaged)
        output = self.dir / 'should-not-exist.goc'
        output.write_bytes(b'old target bytes')

        def expect_reject(repair_bytes, category, role, digest=digest_a,
                          out_name='should-not-exist.goc'):
            repair_path = self.dir / 'bad.gocr'
            repair_path.write_bytes(repair_bytes)
            with self.assertRaises(CodecError) as raised:
                restore_pack(damaged_path, repair_path, digest,
                             self.dir / out_name, limits=Limits())
            self.assertEqual(raised.exception.category, category)
            self.assertEqual(raised.exception.role, role)
            self.assertEqual((self.dir / out_name).read_bytes(),
                             b'old target bytes')

        good = ra.read_bytes()
        expect_reject(good[:-1], 'repair_truncated', 'repair')
        expect_reject(good[:10], 'repair_truncated', 'repair')
        expect_reject(good + b'trailing-junk', 'repair_trailing', 'repair')
        mutated = bytearray(good)
        struct.pack_into('<Q', mutated, 12, 2 ** 64 - 1)
        expect_reject(bytes(mutated), 'repair_declaration', 'repair')
        mutated = bytearray(good)
        struct.pack_into('<I', mutated, 20, 4096)
        expect_reject(bytes(mutated), 'repair_declaration', 'repair')
        mutated = bytearray(good)
        mutated[0:4] = b'NOPE'
        expect_reject(bytes(mutated), 'repair_magic', 'repair')
        mutated = bytearray(good)
        mutated[4] = 9
        expect_reject(bytes(mutated), 'repair_version', 'repair')
        mutated = bytearray(good)
        mutated[100] ^= 0x01
        expect_reject(bytes(mutated), 'repair_checksum', 'repair')
        # A legal repair from another same-length pack fails binding.
        expect_reject(rb.read_bytes(), 'repair_binding', 'digest')
        # Malformed independently saved summary.
        with self.assertRaises(CodecError) as raised:
            restore_pack(damaged_path, ra, 'zzz', output, limits=Limits())
        self.assertEqual(raised.exception.category, 'digest_format')
        self.assertEqual(output.read_bytes(), b'old target bytes')

    def test_target_same_as_input_rejected(self):
        pack, repair, result = self.archive(GOLD_PACK)
        digest = result['pack_sha256']
        with self.assertRaises(CodecError) as raised:
            create_repair(pack, pack, limits=Limits())
        self.assertEqual((raised.exception.category, raised.exception.role),
                         ('same_file', 'output'))

        damaged = self.dir / 'damaged.goc'
        damaged.write_bytes(GOLD_PACK)
        with self.assertRaises(CodecError) as raised:
            restore_pack(damaged, repair, digest, damaged, limits=Limits())
        self.assertEqual(raised.exception.category, 'same_file')
        with self.assertRaises(CodecError) as raised:
            restore_pack(damaged, repair, digest, repair, limits=Limits())
        self.assertEqual(raised.exception.category, 'same_file')

        link_target = self.dir / 'link.goc'
        link_target.symlink_to(pack)
        with self.assertRaises(CodecError) as raised:
            create_repair(pack, link_target, limits=Limits())
        self.assertEqual(raised.exception.category, 'target_type')


class RepairCLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='goc-repair-cli-')
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, args, cwd=None, env=None, timeout=60):
        return subprocess.run(CLI + args, cwd=cwd or ROOT,
                              env=env or ENV, capture_output=True,
                              timeout=timeout)

    def test_cli_cross_process_cross_cwd_roundtrip_and_verify_decode(self):
        arch_home = self.dir / 'archiver-machine'
        rest_home = self.dir / 'restorer-machine'
        arch_home.mkdir()
        rest_home.mkdir()
        pack = arch_home / 'outlines.goc'
        pack.write_bytes(GOLD_PACK)

        # Archive in one working directory using relative paths.
        proc = self.run_cli(['archive', 'outlines.goc', '--output',
                             'outlines.gocr'], cwd=arch_home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        archived = json.loads(proc.stdout)
        digest = archived['pack_sha256']
        self.assertEqual(digest, sha256(GOLD_PACK))
        repair_file = arch_home / 'outlines.gocr'
        self.assertTrue(repair_file.is_file())

        # Move only the repair file and a damaged pack to another directory;
        # the restore runs from a different cwd with relative arguments.
        damaged = rest_home / 'outlines.damaged.goc'
        damaged.write_bytes(damage_overwrite(GOLD_PACK, 0, 32))
        (rest_home / 'outlines.gocr').write_bytes(repair_file.read_bytes())
        proc = self.run_cli(
            ['restore', 'outlines.damaged.goc', '--repair', 'outlines.gocr',
             '--sha256', digest, '--output', 'restored.goc'], cwd=rest_home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        restored = json.loads(proc.stdout)
        self.assertEqual(restored['recovery'], 'parity')
        self.assertEqual((rest_home / 'restored.goc').read_bytes(), GOLD_PACK)

        verified = self.run_cli(['verify', 'restored.goc'], cwd=rest_home)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertEqual(json.loads(verified.stdout)['scope'], 'full')
        decoded = rest_home / 'restored.gor'
        decoded_proc = self.run_cli(
            ['decode', 'restored.goc', '--output', 'restored.gor'],
            cwd=rest_home)
        self.assertEqual(decoded_proc.returncode, 0, decoded_proc.stderr)
        self.assertEqual(decoded.read_bytes(), GOLD_RAW)

    def test_cli_repair_corruption_exit_codes_and_diagnostics(self):
        pack = self.dir / 'pack.goc'
        pack.write_bytes(mid_pack())
        repair = self.dir / 'pack.gocr'
        proc = self.run_cli(['archive', str(pack), '--output', str(repair)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        digest = json.loads(proc.stdout)['pack_sha256']
        damaged = self.dir / 'damaged.goc'
        damaged.write_bytes(pack.read_bytes()[:-123])

        faults = [
            (repair.read_bytes()[:-1], b'repair_truncated repair'),
            (repair.read_bytes() + b'x', b'repair_trailing repair'),
        ]
        mutated = bytearray(repair.read_bytes())
        struct.pack_into('<Q', mutated, 12, 10 ** 18)
        faults.append((bytes(mutated), b'repair_declaration repair'))
        for index, (repair_bytes, expected_stderr) in enumerate(faults):
            bad_repair = self.dir / f'bad-{index}.gocr'
            bad_repair.write_bytes(repair_bytes)
            out = self.dir / f'out-{index}.goc'
            out.write_bytes(b'keep-me')
            proc = self.run_cli(['restore', str(damaged), '--repair',
                                 str(bad_repair), '--sha256', digest,
                                 '--output', str(out)])
            self.assertNotEqual(proc.returncode, 0)
            self.assertTrue(proc.stderr.startswith(expected_stderr),
                            (expected_stderr, proc.stderr))
            self.assertEqual(out.read_bytes(), b'keep-me')

        proc = self.run_cli(['restore', str(damaged), '--repair',
                             str(repair), '--sha256', 'deadbeef',
                             '--output', str(self.dir / 'x.goc')])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b'digest_format digest', proc.stderr)

    def _barrier_kill_rerun(self, action):
        """Kill the CLI at the pre-replace barrier; old target must survive."""
        if action == 'archive':
            source = self.dir / 'pack.goc'
            source.write_bytes(GOLD_PACK)
            target = self.dir / 'repair.gocr'
            command = CLI + ['archive', str(source), '--output', str(target)]
            old_bytes = b'old-repair-bytes-' + b'x' * 64
        else:
            gold = self.dir / 'gold.goc'
            gold.write_bytes(GOLD_PACK)
            repair = self.dir / 'pack.gocr'
            archived = self.run_cli(['archive', str(gold), '--output',
                                     str(repair)])
            self.assertEqual(archived.returncode, 0, archived.stderr)
            digest = json.loads(archived.stdout)['pack_sha256']
            source = self.dir / 'damaged.goc'
            source.write_bytes(damage_overwrite(GOLD_PACK, 7, 32))
            target = self.dir / 'restored.goc'
            command = CLI + ['restore', str(source), '--repair', str(repair),
                             '--sha256', digest, '--output', str(target)]
            old_bytes = b'old-restored-pack-' + b'y' * 64
        target.write_bytes(old_bytes)

        ready_read, ready_write = os.pipe()
        release_read, release_write = os.pipe()
        barrier_env = dict(ENV, GOC_TEST_BARRIER='1',
                           GOC_TEST_READY_FD=str(ready_write),
                           GOC_TEST_RELEASE_FD=str(release_read))
        proc = subprocess.Popen(command, cwd=ROOT, env=barrier_env,
                                pass_fds=(ready_write, release_read),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            self.assertTrue(select.select([ready_read], [], [], 10)[0])
            self.assertEqual(os.read(ready_read, 1), b'R')
            # A concurrent invocation loses the cooperative lock.
            contender = self.run_cli(command[len(CLI):], timeout=10)
            self.assertEqual(contender.returncode, 1)
            self.assertEqual(contender.stderr, b'busy output\n')
            os.kill(proc.pid, signal.SIGKILL)
            killed_out, killed_err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, -signal.SIGKILL)
        finally:
            for fd in (ready_read, ready_write, release_read, release_write):
                os.close(fd)
        self.assertEqual(target.read_bytes(), old_bytes)
        parts = list(self.dir.glob('.goc-*.part'))
        self.assertEqual(len(parts), 1, parts)

        rerun = self.run_cli(command[len(CLI):], timeout=60)
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertEqual(list(self.dir.glob('.goc-*.part')), [])
        if action == 'archive':
            data = target.read_bytes()
            self.assertEqual(data[:4], REPAIR_MAGIC)
            # The republished repair actually restores the original pack.
            check = self.dir / 'after-kill.goc'
            check.write_bytes(GOLD_PACK[:0])
            digest = sha256(GOLD_PACK)
            restored = self.run_cli(
                ['restore', str(check), '--repair', str(target),
                 '--sha256', digest,
                 '--output', str(self.dir / 'after-kill.out.goc')], timeout=60)
            self.assertEqual(restored.returncode, 0, restored.stderr)
            self.assertEqual((self.dir / 'after-kill.out.goc').read_bytes(),
                             GOLD_PACK)
        else:
            self.assertEqual(target.read_bytes(), GOLD_PACK)
            verified = self.run_cli(['verify', str(target)], timeout=30)
            self.assertEqual(verified.returncode, 0, verified.stderr)
        return killed_err

    def test_archive_kill_before_publish_and_rerun(self):
        err = self._barrier_kill_rerun('archive')
        self.assertEqual(err, b'')

    def test_restore_kill_before_publish_and_rerun(self):
        err = self._barrier_kill_rerun('restore')
        self.assertEqual(err, b'')


if __name__ == '__main__':
    unittest.main(verbosity=2)
