"""Regression tests for the two-source GOC1 merge entry."""
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from oracle import pack, raw_record, block  # noqa: E402
from glyph_outline_container import CodecError, Limits, glyph  # noqa: E402
from glyph_outline_container.cli import operate  # noqa: E402
from glyph_outline_container.merge import merge_files  # noqa: E402
from glyph_outline_container.codec import Budget, compress  # noqa: E402

CLI = [sys.executable or os.readlink('/proc/self/exe'), '-B', '-m',
       'glyph_outline_container']
IDENTITY = (1, 0, 0, 1)


def contour(n, flags=None):
    return [[(i, i, (i & 1) if flags is None else flags[i]) for i in range(n)]]


BIG = contour(128)
SMALL = contour(8)

LEFT_SHAPES = {
    10: (0, BIG),
    11: (0, SMALL),
    20: (1, [(11, IDENTITY, 0, 0)]),
    30: (1, [(10, IDENTITY, 0, 0)]),
}
RIGHT_SHAPES = {
    20: (0, SMALL),
    21: (0, BIG),
    10: (1, [(21, IDENTITY, 0, 0)]),
    40: (1, [(20, IDENTITY, 0, 0)]),
}


def write_pack(shapes, path):
    blocks = []
    for key, shape in sorted(shapes.items()):
        body = raw_record(key, shape)[5:]
        if shape[0] == 0:
            payload = compress(body, 0, Budget(Limits(), 'test'))
        else:
            payload = body
        blocks.append(block(key, shape[0], payload, body))
    path.write_bytes(pack(blocks))
    return path


def glyph_bytes(path, gid, limits=None):
    with open(path, 'rb') as stream:
        data, _info = glyph(stream, gid, limits=limits or Limits())
    return data


class MergeFixtureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.left = write_pack(LEFT_SHAPES, self.directory / 'left.goc')
        self.right = write_pack(RIGHT_SHAPES, self.directory / 'right.goc')

    def tearDown(self):
        self.tmp.cleanup()

    def merge(self, name, **limits_kwargs):
        output = self.directory / name
        limits = Limits(**limits_kwargs)
        result = merge_files(self.left, self.right, output, limits=limits)
        return output, result

    def test_prescribed_depth_one_forces_cross_choice(self):
        output, result = self.merge('merged-d1.goc', depth=1)
        self.assertEqual(result['count'], 6)
        self.assertEqual(result['left_count'], 4)
        self.assertEqual(result['right_count'], 4)
        self.assertEqual(result['overlap_count'], 2)
        self.assertEqual(result['differing_overlaps'], 2)
        self.assertEqual(result['combinations'], 4)
        self.assertEqual(result['chosen_mask'], 2)
        self.assertEqual(result['selection'], {'10': 'left', '20': 'right'})
        # The published package passes the same whole-package verification.
        checked = operate('verify', str(output), limits=Limits(depth=1))
        self.assertEqual(checked['count'], 6)
        # Every ID of every source expands identically in the merge.
        for source, ids in ((self.left, (10, 11, 20, 30)),
                            (self.right, (10, 20, 21, 40))):
            for gid in ids:
                self.assertEqual(glyph_bytes(source, gid, Limits(depth=1)),
                                 glyph_bytes(output, gid, Limits(depth=1)),
                                 msg=f'glyph {source.name}:{gid}')

    def test_depth_two_picks_first_combo_and_chunk_independent(self):
        output2, result2 = self.merge('merged-d2.goc', depth=2)
        self.assertEqual(result2['chosen_mask'], 0)
        self.assertEqual(result2['selection'], {'10': 'left', '20': 'left'})
        operate('verify', str(output2), limits=Limits(depth=2))
        for chunk in (1, 7, 4096, 65536):
            chunked = self.directory / f'd2-c{chunk}.goc'
            merge_files(self.left, self.right, chunked,
                        limits=Limits(depth=2, chunk=chunk))
            self.assertEqual(chunked.read_bytes(), output2.read_bytes(),
                             msg=f'chunk {chunk} changed output')
        d1, _ = self.merge('merged-d1.goc', depth=1)
        self.assertNotEqual(d1.read_bytes(), output2.read_bytes())
        # Depth-1 output is also chunk independent.
        c1 = self.directory / 'd1-c1.goc'
        merge_files(self.left, self.right, c1, limits=Limits(depth=1, chunk=1))
        self.assertEqual(c1.read_bytes(), d1.read_bytes())

    def test_flag_change_in_one_overlap_is_conflict_with_id(self):
        mutated = dict(RIGHT_SHAPES)
        mutated[20] = (0, [contour(8, flags=[1, 1, 0, 1, 0, 1, 0, 1])[0]])
        conflict_right = write_pack(mutated, self.directory / 'conflict-right.goc')
        # The mutated source itself is a legal package under depth 1.
        operate('verify', str(conflict_right), limits=Limits(depth=1))
        target = self.directory / 'conflict-out.goc'
        with self.assertRaises(CodecError) as raised:
            merge_files(self.left, conflict_right, target,
                        limits=Limits(depth=1))
        self.assertEqual(raised.exception.category, 'merge_conflict')
        self.assertIn('id=20', str(raised.exception))
        self.assertFalse(target.exists())

    def test_cyclic_unadopted_definition_is_source_error_with_verify_offset(self):
        cyclic_right = write_pack({
            20: (0, SMALL), 21: (0, BIG),
            10: (1, [(10, IDENTITY, 0, 0)]),
            40: (1, [(20, IDENTITY, 0, 0)]),
        }, self.directory / 'cycle-right.goc')
        with self.assertRaises(CodecError) as verify_error:
            operate('verify', str(cyclic_right), limits=Limits(depth=1))
        self.assertEqual(verify_error.exception.category, 'cycle')
        self.assertEqual(verify_error.exception.offset, 21)
        target = self.directory / 'cycle-out.goc'
        with self.assertRaises(CodecError) as merge_error:
            merge_files(self.left, cyclic_right, target,
                        limits=Limits(depth=1))
        exc = merge_error.exception
        self.assertEqual(exc.category, 'cycle')
        self.assertEqual(exc.offset, 21)
        self.assertIn('right', exc.role)
        self.assertIn(str(cyclic_right), exc.role)
        self.assertFalse(target.exists())

    def test_truncated_source_labels_input_and_matches_verify_offset(self):
        bad = self.directory / 'bad-left.goc'
        bad.write_bytes(self.left.read_bytes()[:100])
        with self.assertRaises(CodecError) as verify_error:
            operate('verify', str(bad), limits=Limits())
        target = self.directory / 'bad-out.goc'
        with self.assertRaises(CodecError) as merge_error:
            merge_files(bad, self.right, target, limits=Limits())
        exc = merge_error.exception
        self.assertEqual(exc.category, verify_error.exception.category)
        self.assertEqual(exc.offset, verify_error.exception.offset)
        self.assertIn('left', exc.role)
        self.assertIn(str(bad), exc.role)

    def test_no_compliant_combo_is_distinct_unsat_diagnosis(self):
        tight = Limits(depth=1, visits=15)
        # Both sources individually pass the shared tightened limits.
        operate('verify', str(self.left), limits=tight)
        operate('verify', str(self.right), limits=tight)
        target = self.directory / 'unsat.goc'
        with self.assertRaises(CodecError) as raised:
            merge_files(self.left, self.right, target, limits=tight)
        self.assertEqual(raised.exception.category, 'merge_unsat')
        self.assertFalse(target.exists())
        # The same inputs with generous limits deliver.
        ok, result = self.merge('sat.goc', depth=1, visits=1 << 20)
        self.assertEqual(result['count'], 6)
        operate('verify', str(ok), limits=Limits(depth=1, visits=1 << 20))

    def test_differing_overlap_quota_boundary(self):
        def quota_pair(count):
            left_shapes = {i: (0, [[(0, 0, 1)]]) for i in range(1, count + 1)}
            right_shapes = {}
            for i in range(1, count + 1):
                right_shapes[i] = (1, [(100 + i, IDENTITY, 0, 0)])
                right_shapes[100 + i] = (0, [[(0, 0, 1)]])
            lp = write_pack(left_shapes, self.directory / f'q{count}-l.goc')
            rp = write_pack(right_shapes, self.directory / f'q{count}-r.goc')
            return lp, rp
        lp9, rp9 = quota_pair(9)
        with self.assertRaises(CodecError) as raised:
            merge_files(lp9, rp9, self.directory / 'q9.goc')
        self.assertEqual(raised.exception.category, 'merge_quota')
        lp8, rp8 = quota_pair(8)
        out8 = self.directory / 'q8.goc'
        result = merge_files(lp8, rp8, out8)
        self.assertEqual(result['differing_overlaps'], 8)
        self.assertEqual(result['count'], 16)
        operate('verify', str(out8))

    def test_target_cannot_be_either_input_or_symlink(self):
        with self.assertRaises(CodecError) as raised:
            merge_files(self.left, self.right, self.left)
        self.assertEqual(raised.exception.category, 'same_file')
        with self.assertRaises(CodecError) as raised:
            merge_files(self.left, self.right, self.right)
        self.assertEqual(raised.exception.category, 'same_file')
        link = self.directory / 'link-target.goc'
        link.symlink_to(self.directory / 'some-other-file')
        with self.assertRaises(CodecError) as raised:
            merge_files(self.left, self.right, link)
        self.assertEqual(raised.exception.category, 'target_type')

    def test_remerge_with_source_is_consistent_and_byte_stable(self):
        merged, result = self.merge('merged-d1.goc', depth=1)
        self.assertEqual(result['chosen_mask'], 2)
        remerged = self.directory / 'remerge.goc'
        result2 = merge_files(merged, self.left, remerged,
                              limits=Limits(depth=1))
        # First argument (the published pack) supplies every shared choice,
        # so the re-merge reproduces the published bytes exactly.
        self.assertEqual(remerged.read_bytes(), merged.read_bytes())
        self.assertEqual(result2['count'], 6)
        operate('verify', str(remerged), limits=Limits(depth=1))
        for gid in (10, 11, 20, 21, 30, 40):
            self.assertEqual(glyph_bytes(merged, gid, Limits(depth=1)),
                             glyph_bytes(remerged, gid, Limits(depth=1)))

    def test_cli_subprocess_end_to_end_and_json(self):
        output = self.directory / 'cli-merged.goc'
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        proc = subprocess.run(
            CLI + ['merge', str(self.left), str(self.right),
                   '--output', str(output), '--depth', '1'],
            capture_output=True, env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        result = json.loads(proc.stdout)
        self.assertEqual(result['action'], 'merge')
        self.assertEqual(result['count'], 6)
        self.assertTrue(output.read_bytes()[:4] == b'GOC1')
        verify = subprocess.run(
            CLI + ['verify', str(output), '--depth', '1'],
            capture_output=True, env=env, timeout=60)
        self.assertEqual(verify.returncode, 0, verify.stderr.decode())
        bad = subprocess.run(
            CLI + ['merge', str(self.left), str(self.right),
                   '--output', str(self.left), '--depth', '1'],
            capture_output=True, env=env, timeout=60)
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(bad.stderr, b'same_file output\n')


class MergePublicationDurabilityTests(unittest.TestCase):
    def test_kill_before_replace_preserves_target_and_rerun_publishes(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            left = write_pack(LEFT_SHAPES, directory / 'left.goc')
            right = write_pack(RIGHT_SHAPES, directory / 'right.goc')
            target = directory / 'target.goc'
            target.write_bytes(b'old published contents')
            command = CLI + ['merge', str(left), str(right),
                             '--output', str(target), '--depth', '1']
            ready_read, ready_write = os.pipe()
            release_read, release_write = os.pipe()
            env = dict(os.environ, PYTHONPATH=str(ROOT), GOC_TEST_BARRIER='1',
                       GOC_TEST_READY_FD=str(ready_write),
                       GOC_TEST_RELEASE_FD=str(release_read))
            try:
                with subprocess.Popen(command, env=env,
                                      pass_fds=(ready_write, release_read),
                                      stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as proc:
                    try:
                        self.assertTrue(select.select([ready_read], [], [], 10)[0])
                        self.assertEqual(os.read(ready_read, 1), b'R')
                        contender = subprocess.run(
                            command, capture_output=True, timeout=30,
                            env=dict(os.environ, PYTHONPATH=str(ROOT)))
                        self.assertEqual(contender.returncode, 1)
                        self.assertEqual(contender.stderr, b'busy output\n')
                        os.kill(proc.pid, signal.SIGKILL)
                        killed_out, killed_err = proc.communicate(timeout=10)
                        self.assertEqual(proc.returncode, -signal.SIGKILL)
                        self.assertEqual(target.read_bytes(),
                                         b'old published contents')
                        self.assertEqual(len(list(directory.glob('*.part'))), 1)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
            finally:
                for fd in (ready_read, ready_write, release_read, release_write):
                    os.close(fd)
            restarted = subprocess.run(
                command, capture_output=True, timeout=60,
                env=dict(os.environ, PYTHONPATH=str(ROOT)))
            self.assertEqual(restarted.returncode, 0, restarted.stderr.decode())
            self.assertEqual(list(directory.glob('*.part')), [])
            self.assertNotEqual(target.read_bytes(), b'old published contents')
            verify = subprocess.run(
                CLI + ['verify', str(target), '--depth', '1'],
                capture_output=True,
                env=dict(os.environ, PYTHONPATH=str(ROOT)), timeout=60)
            self.assertEqual(verify.returncode, 0, verify.stderr.decode())


if __name__ == '__main__':
    unittest.main()
