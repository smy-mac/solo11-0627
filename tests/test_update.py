"""Regression tests for the GOCU update handoff (make-update / apply-update).

Covers the seed-86271 two-worker first-random sample capacity scenario,
byte-exact upgrade/rollback, independent ID-200 contour expectations,
single-byte chunk invariance, checksum-valid but illegal rebuilt packs,
third-version mismatch, stdin updates, same-target contention, SIGKILL
before replacement with rerun recovery, commit-uncertain semantics and
publisher-failure preservation.
"""
import copy
import errno
import importlib.util
import json
import os
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / 'tests')):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from glyph_outline_container import (CodecError, Encoder, Limits,  # noqa: E402
                                    apply_update_files, build_update)
from glyph_outline_container.update import parse_update  # noqa: E402
import test_codec  # noqa: E402
from oracle import expanded, raw  # noqa: E402

CLI = [sys.executable or os.readlink('/proc/self/exe'), '-B',
       '-m', 'glyph_outline_container']
CLEAN_ENV = {k: v for k, v in os.environ.items() if not k.startswith('GOC_TEST_')}
CLEAN_ENV['PYTHONPATH'] = str(ROOT)
MAX_UPDATE_BYTES = 3072
SEED = 86271


def run_cli(args, *, input_bytes=None, env=None, timeout=60):
    return subprocess.run(CLI + list(args), input=input_bytes,
                           capture_output=True, timeout=timeout, cwd=str(ROOT),
                           env=env or CLEAN_ENV)


def baseline_module():
    spec = importlib.util.spec_from_file_location(
        'goc_verify_baseline', ROOT / 'tools' / 'verify_baseline.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def seed_shapes(worker):
    """Old = worker's first 'random' style sample of the seed-86271 load."""
    vb = baseline_module()
    old_shapes, _key = vb.shape_fixture(worker, 1)
    new_shapes = copy.deepcopy(old_shapes)
    x, y, flag = new_shapes[3][1][0][0]
    new_shapes[3][1][0][0] = (x + 1, y, flag)   # ID 3 first contour first point
    new_shapes[4] = (0, [])                       # new empty simple glyph ID 4
    return old_shapes, new_shapes


def encode_gor(gor):
    out = bytearray()

    def writer(view):
        out.extend(view)
        return len(view)

    session = Encoder(writer)
    try:
        for start in range(0, len(gor), 4096):
            session.feed(gor[start:start + 4096])
        session.finish()
    finally:
        session.close()
    return bytes(out)


def write_seed_artifacts(directory, worker=0, *, via_cli=True):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    old_shapes, new_shapes = seed_shapes(worker)
    old_gor = raw(old_shapes)
    new_gor = raw(new_shapes)
    (directory / 'old.gor').write_bytes(old_gor)
    (directory / 'new.gor').write_bytes(new_gor)
    old_goc, new_goc = directory / 'old.goc', directory / 'new.goc'
    update = directory / 'update.gocu'
    if via_cli:
        for source, target in (('old.gor', 'old.goc'), ('new.gor', 'new.goc')):
            result = run_cli(['encode', str(directory / source), '--output',
                              str(directory / target)])
            assert result.returncode == 0, result.stderr
        result = run_cli(['make-update', str(old_goc), str(new_goc),
                          '--output', str(update)])
        assert result.returncode == 0, result.stderr
    else:
        old_goc.write_bytes(encode_gor(old_gor))
        new_goc.write_bytes(encode_gor(new_gor))
        update.write_bytes(build_update(old_goc.read_bytes(), new_goc.read_bytes()))
    return dict(old_shapes=old_shapes, new_shapes=new_shapes, old_gor=old_gor,
                new_gor=new_gor, old_goc=old_goc, new_goc=new_goc, update=update)


def expect_id200_gor(shapes):
    return raw({200: (0, expanded(shapes, 200))})


class SeedHandoffTests(unittest.TestCase):
    """The exact publisher/station handoff for both seed workers."""

    def test_both_workers_capacity_and_bidirectional_restore(self):
        with tempfile.TemporaryDirectory(prefix='goc-update-seed-') as name:
            base = Path(name)
            for worker in (0, 1):
                with self.subTest(worker=worker):
                    d = base / f'w{worker}'
                    art = write_seed_artifacts(d, worker)
                    update_bytes = art['update'].stat().st_size
                    self.assertLessEqual(update_bytes, MAX_UPDATE_BYTES,
                                         f'update {update_bytes} > {MAX_UPDATE_BYTES}')
                    meta = json.loads(run_cli([
                        'make-update', str(art['old_goc']), str(art['new_goc']),
                        '--output', str(d / 'update2.gocu')]).stdout)
                    self.assertEqual(meta['update_bytes'], update_bytes)
                    self.assertLessEqual(meta['update_bytes'], MAX_UPDATE_BYTES)

                    install = d / 'install.goc'
                    shutil.copyfile(art['old_goc'], install)

                    # Upgrade, driven with one-byte read chunks.
                    up = run_cli(['apply-update', str(art['update']), str(install),
                                  '--upgrade', '--chunk', '1'])
                    self.assertEqual(up.returncode, 0, up.stderr)
                    applied = json.loads(up.stdout)
                    self.assertEqual(applied['status'], 'applied')
                    self.assertEqual(applied['direction'], 'upgrade')
                    self.assertEqual(install.read_bytes(), art['new_goc'].read_bytes())

                    verified = run_cli(['verify', str(install)])
                    self.assertEqual(verified.returncode, 0, verified.stderr)
                    decoded = d / 'installed.gor'
                    self.assertEqual(run_cli(['decode', str(install), '--output',
                                              str(decoded)]).returncode, 0)
                    self.assertEqual(decoded.read_bytes(), art['new_gor'])

                    glyph_new = d / 'g200-new.gor'
                    g = run_cli(['glyph', str(install), '--id', '200',
                                 '--output', str(glyph_new)])
                    self.assertEqual(g.returncode, 0, g.stderr)
                    self.assertEqual(glyph_new.read_bytes(),
                                     expect_id200_gor(art['new_shapes']))

                    # Re-requesting the same upgrade reports already-current,
                    # and must not behave like a rollback.
                    again = run_cli(['apply-update', str(art['update']), str(install),
                                     '--upgrade'])
                    self.assertEqual(again.returncode, 0, again.stderr)
                    self.assertEqual(json.loads(again.stdout)['status'], 'already')
                    self.assertEqual(install.read_bytes(), art['new_goc'].read_bytes())

                    # Rollback with the SAME update file at the SAME location.
                    rb = run_cli(['apply-update', str(art['update']), str(install),
                                  '--rollback'])
                    self.assertEqual(rb.returncode, 0, rb.stderr)
                    self.assertEqual(json.loads(rb.stdout)['status'], 'applied')
                    self.assertEqual(install.read_bytes(), art['old_goc'].read_bytes())
                    restored = d / 'restored.gor'
                    self.assertEqual(run_cli(['decode', str(install), '--output',
                                              str(restored)]).returncode, 0)
                    self.assertEqual(restored.read_bytes(), art['old_gor'])
                    glyph_old = d / 'g200-old.gor'
                    g = run_cli(['glyph', str(install), '--id', '200',
                                 '--output', str(glyph_old)])
                    self.assertEqual(g.returncode, 0, g.stderr)
                    self.assertEqual(glyph_old.read_bytes(),
                                     expect_id200_gor(art['old_shapes']))

                    # Duplicate rollback is idempotent too.
                    rb_again = run_cli(['apply-update', str(art['update']),
                                         str(install), '--rollback'])
                    self.assertEqual(rb_again.returncode, 0, rb_again.stderr)
                    self.assertEqual(json.loads(rb_again.stdout)['status'], 'already')
                    self.assertEqual(install.read_bytes(), art['old_goc'].read_bytes())

                    # The update also works from unseekable stdin with chunk 1.
                    stdin_install = d / 'install-stdin.goc'
                    shutil.copyfile(art['old_goc'], stdin_install)
                    si = run_cli(['apply-update', '-', str(stdin_install),
                                  '--direction', 'upgrade', '--chunk', '1'],
                                 input_bytes=art['update'].read_bytes())
                    self.assertEqual(si.returncode, 0, si.stderr)
                    self.assertEqual(stdin_install.read_bytes(),
                                     art['new_goc'].read_bytes())

    def test_standalone_wrapper_entries(self):
        with tempfile.TemporaryDirectory(prefix='goc-wrapper-') as name:
            d = Path(name)
            art = write_seed_artifacts(d, 0)
            wrapped_update = d / 'wrapped.gocu'
            proc = subprocess.run(
                [sys.executable, '-B', str(ROOT / 'tools' / 'goc_make_update.py'),
                 str(art['old_goc']), str(art['new_goc']), '--output',
                 str(wrapped_update)], capture_output=True, timeout=60, cwd=str(ROOT),
                env=CLEAN_ENV)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(wrapped_update.read_bytes(), art['update'].read_bytes())
            install = d / 'wrapper-install.goc'
            shutil.copyfile(art['old_goc'], install)
            proc = subprocess.run(
                [sys.executable, '-B', str(ROOT / 'tools' / 'goc_apply_update.py'),
                 str(wrapped_update), str(install), '--upgrade'],
                capture_output=True, timeout=60, cwd=str(ROOT), env=CLEAN_ENV)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(install.read_bytes(), art['new_goc'].read_bytes())


class VersionMismatchTests(unittest.TestCase):
    def test_third_verified_pack_and_corrupt_install_are_mismatch(self):
        from test_codec import GOLD_PACK

        with tempfile.TemporaryDirectory(prefix='goc-mismatch-') as name:
            d = Path(name)
            art = write_seed_artifacts(d, 0)
            third = d / 'third.goc'
            third.write_bytes(GOLD_PACK)  # a fully verifyable GOC1, unrelated IDs
            target = d / 'install-third.goc'
            shutil.copyfile(third, target)
            result = run_cli(['apply-update', str(art['update']), str(target),
                              '--upgrade'])
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, b'version_mismatch install\n')
            self.assertEqual(target.read_bytes(), GOLD_PACK)

            corrupt = d / 'install-corrupt.goc'
            corrupt.write_bytes(b'not a goc package at all')
            result = run_cli(['apply-update', str(art['update']), str(corrupt),
                              '--rollback'])
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, b'version_mismatch install\n')
            self.assertEqual(corrupt.read_bytes(), b'not a goc package at all')


class UpdateCorruptionTests(unittest.TestCase):
    """Every update-side damage class must reject with stable offsets across chunks."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='goc-corrupt-')
        cls.d = Path(cls.tmp.name)
        cls.art = write_seed_artifacts(cls.d, 0)
        cls.good_update = cls.art['update'].read_bytes()
        cls.U = len(cls.good_update)
        header = struct.Struct('<4sBB32s32sQQII')
        cls.up_len = header.unpack_from(cls.good_update, 0)[8]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _variant(self, name, data):
        path = self.d / f'{name}.gocu'
        path.write_bytes(data)
        return path

    def _run_chunk_pair(self, update_path, install_name='install-base.goc',
                        direction='upgrade'):
        results = {}
        for chunk in (1, 65536):
            install = self.d / f'{install_name}-{chunk}.goc'
            shutil.copyfile(self.art['old_goc'], install)
            results[chunk] = run_cli(
                ['apply-update', str(update_path), str(install), f'--{direction}',
                 '--chunk', str(chunk)])
            self.assertEqual(install.read_bytes(), self.art['old_goc'].read_bytes(),
                             'failed apply must preserve the install bytes')
        return results

    def _assert_update_diagnostic(self, result, category=None, offset=None):
        self.assertEqual(result.returncode, 1)
        text = result.stderr.decode()
        lines = text.splitlines()
        self.assertEqual(len(lines), 1, text)
        fields = lines[0].split(' ')
        self.assertEqual(fields[1], 'update', lines[0])
        if category is not None:
            self.assertEqual(fields[0], category, lines[0])
        if offset is not None:
            self.assertEqual(int(fields[2]), offset, lines[0])
        return lines[0]

    def test_truncation_trailing_length_and_checksum(self):
        cases = [
            ('trunc-empty', self.good_update[:0], 'truncated', 0),
            ('trunc-50', self.good_update[:50], 'truncated', 50),
            ('trunc-93', self.good_update[:93], 'truncated', 93),
            ('trunc-header', self.good_update[:94], 'truncated', 94),
            ('trunc-no-trailer', self.good_update[:self.U - 32], 'truncated',
             self.U - 32),
            ('trunc-last-byte', self.good_update[:self.U - 1], 'truncated',
             self.U - 1),
            ('trailing', self.good_update + b'X', 'trailing', self.U),
            ('sha-flip', self._flip_trailer(), 'update_sha', self.U - 32),
            ('length-ceiling-up', self._mutate_header(86, struct.pack('<I', 20 << 20)),
             'length', 86),
            ('length-ceiling-old', self._mutate_header(70, struct.pack('<Q', 1 << 40)),
             'length', 70),
            ('length-overrun', self._mutate_header(86, struct.pack('<I', self.up_len + 4096)),
             'truncated', self.U),
        ]
        for name, data, category, offset in cases:
            with self.subTest(case=name):
                path = self._variant(name, data)
                pair = self._run_chunk_pair(path, install_name=name)
                first = self._assert_update_diagnostic(pair[1], category, offset)
                second = self._assert_update_diagnostic(pair[65536], category, offset)
                # Chunk size must not change success/failure or the diagnostic.
                self.assertEqual(pair[1].stderr, pair[65536].stderr)
                self.assertEqual(first, second)

    def _flip_trailer(self):
        data = bytearray(self.good_update)
        data[-1] ^= 0xFF
        return bytes(data)

    def _mutate_header(self, offset, raw):
        data = bytearray(self.good_update)
        data[offset:offset + len(raw)] = raw
        return bytes(data)

    def test_stdin_truncation_matches_file_diagnostic(self):
        cut = self.good_update[:500]
        install = self.d / 'stdin-install.goc'
        shutil.copyfile(self.art['old_goc'], install)
        stdin_result = run_cli(['apply-update', '-', str(install), '--upgrade',
                                '--chunk', '1'], input_bytes=cut)
        self._assert_update_diagnostic(stdin_result, 'truncated', 500)
        file_path = self._variant('stdin-trunc', cut)
        file_result = self._run_chunk_pair(file_path, install_name='stdin-trunc')[1]
        self.assertEqual(stdin_result.stderr, file_result.stderr)

    def test_unknown_direction_rejected(self):
        result = run_cli(['apply-update', str(self.art['update']),
                          str(self.d / 'x.goc'), '--direction', 'sideways'])
        self.assertNotEqual(result.returncode, 0)


class IllegalRebuildTests(unittest.TestCase):
    """Valid outer GOCU checksum but rebuilt pack is illegal -> pack diagnostics."""

    def _crafted_update(self, directory, source_pack, illegal_pack, name):
        update_path = directory / name
        update_path.write_bytes(build_update(source_pack, illegal_pack))
        # The update's own integrity must parse cleanly.
        spec = parse_update(update_path.read_bytes(), Limits())
        self.assertEqual(len(spec.old_sha), 32)
        install = directory / (name + '.install.goc')
        install.write_bytes(source_pack)
        return update_path, install

    def _expect_pack_error(self, update_path, install, category, offset):
        before = install.read_bytes()
        for chunk in (1, 65536):
            with self.subTest(chunk=chunk):
                result = run_cli(['apply-update', str(update_path), str(install),
                                  '--upgrade', '--chunk', str(chunk)])
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr,
                                 f'{category} pack {offset}\n'.encode(),
                                 result.stderr)
                # A rejected rebuild must never replace the install.
                self.assertEqual(install.read_bytes(), before)

    def test_illegal_directory_with_valid_update_checksum(self):
        from test_codec import GOLD_BODY, redigest
        from oracle import block, pack

        body = test_codec.GOLD_RAW[13:]
        original = pack([block(1, 0, GOLD_BODY, body),
                          block(2, 0, GOLD_BODY, body)])
        bad = bytearray(original)
        bad[74] = 31  # directory position field violation
        redigest(bad)
        with tempfile.TemporaryDirectory(prefix='goc-bad-dir-') as name:
            d = Path(name)
            upd, install = self._crafted_update(d, original, bytes(bad), 'bad-dir.gocu')
            self._expect_pack_error(upd, install, 'directory', 74)

    def test_cycle_with_valid_update_checksum(self):
        from test_codec import ID, independent

        cycle_pack = independent({1: (1, [(1, ID, 0, 0)])})
        with tempfile.TemporaryDirectory(prefix='goc-cycle-') as name:
            d = Path(name)
            from test_codec import GOLD_PACK
            upd, install = self._crafted_update(d, GOLD_PACK, cycle_pack, 'cycle.gocu')
            self._expect_pack_error(upd, install, 'cycle', 21)

    def test_edge_coordinate_overflow_with_valid_update_checksum(self):
        from test_codec import ID, MAX
        from oracle import block, pack, raw_record

        nested = {1: (1, [(2, (0, 0, 0, 0), 0, 0)]),
                  2: (1, [(3, ID, 1, 0)]),
                  3: (0, [[(MAX, 0, 1)]])}
        maximum_payload = bytes.fromhex('0100010001feffffff0f000101')
        bad_transform = pack([
            block(k, v[0], raw_record(k, v)[5:] if v[0] else maximum_payload,
                  raw_record(k, v)[5:])
            for k, v in nested.items()])
        with tempfile.TemporaryDirectory(prefix='goc-range-') as name:
            d = Path(name)
            from test_codec import GOLD_PACK
            upd, install = self._crafted_update(d, GOLD_PACK, bad_transform, 'range.gocu')
            self._expect_pack_error(upd, install, 'transform_range', 52)

    def test_compressed_coordinate_overflow_with_valid_update_checksum(self):
        from test_codec import GOLD_RAW
        from oracle import block, pack

        payload = b'\2\0\1\0\2\xfe\xff\xff\xff\x0f\0\2\0\0\2'
        bad_coord = pack([block(1, 0, payload, GOLD_RAW[13:])])
        with tempfile.TemporaryDirectory(prefix='goc-coord-') as name:
            d = Path(name)
            from test_codec import GOLD_PACK
            upd, install = self._crafted_update(d, GOLD_PACK, bad_coord, 'coord.gocu')
            self._expect_pack_error(upd, install, 'coordinate', 30)


class InstallRecoveryTests(unittest.TestCase):
    def test_contention_sigkill_before_replace_and_rerun(self):
        with tempfile.TemporaryDirectory(prefix='goc-recovery-') as name:
            d = Path(name)
            art = write_seed_artifacts(d, 0)
            target = d / 'install.goc'
            shutil.copyfile(art['old_goc'], target)

            ready_read, ready_write = os.pipe()
            release_read, release_write = os.pipe()
            env = dict(CLEAN_ENV, GOC_TEST_BARRIER='1',
                       GOC_TEST_READY_FD=str(ready_write),
                       GOC_TEST_RELEASE_FD=str(release_read))
            command = CLI + ['apply-update', str(art['update']), str(target),
                             '--upgrade']
            proc = None
            try:
                proc = subprocess.Popen(command, env=env,
                                        pass_fds=(ready_write, release_read),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        cwd=str(ROOT))
                try:
                    self.assertTrue(select.select([ready_read], [], [], 5)[0])
                    self.assertEqual(os.read(ready_read, 1), b'R')
                    contender = run_cli(['apply-update', str(art['update']),
                                         str(target), '--upgrade'])
                    self.assertEqual(contender.returncode, 1)
                    self.assertEqual(contender.stderr, b'busy output\n')
                    os.kill(proc.pid, signal.SIGKILL)
                    _out, err = proc.communicate(timeout=5)
                    self.assertEqual(proc.returncode, -signal.SIGKILL, err)
                    self.assertEqual(target.read_bytes(), art['old_goc'].read_bytes())
                    self.assertEqual(len(list(d.glob('*.part'))), 1)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
            finally:
                for fd in (ready_read, ready_write, release_read, release_write):
                    os.close(fd)

            # Resending the complete update after the pre-replace interruption
            # completes the original upgrade request.
            restarted = run_cli(['apply-update', str(art['update']), str(target),
                                  '--upgrade'])
            self.assertEqual(restarted.returncode, 0, restarted.stderr)
            self.assertEqual(list(d.glob('*.part')), [])
            self.assertEqual(target.read_bytes(), art['new_goc'].read_bytes())

            # The same update still rolls the recovered install back.
            rolled = run_cli(['apply-update', str(art['update']), str(target),
                               '--rollback'])
            self.assertEqual(rolled.returncode, 0, rolled.stderr)
            self.assertEqual(target.read_bytes(), art['old_goc'].read_bytes())

    def test_commit_uncertain_keeps_replacement_and_rerun_is_already(self):
        with tempfile.TemporaryDirectory(prefix='goc-commit-') as name:
            d = Path(name)
            art = write_seed_artifacts(d, 0, via_cli=False)
            target = d / 'install.goc'
            target.write_bytes(art['old_goc'].read_bytes())
            real_fsync = os.fsync

            def flaky_fsync(fd):
                try:
                    is_directory = stat.S_ISDIR(os.fstat(fd).st_mode)
                except OSError:
                    is_directory = False
                if is_directory:
                    raise OSError(errno.EIO, 'simulated directory fsync failure')
                return real_fsync(fd)

            with mock.patch.object(os, 'fsync', flaky_fsync):
                with self.assertRaises(CodecError) as raised:
                    apply_update_files(str(art['update']), str(target), 'upgrade',
                                       limits=Limits(seconds=30))
            self.assertEqual(raised.exception.category, 'commit_uncertain')
            self.assertEqual(raised.exception.role, 'output')
            # The replace itself happened: the target is the new pack.
            self.assertEqual(target.read_bytes(), art['new_goc'].read_bytes())

            # Existing commit-pending semantics: re-open and judge by storage.
            result = apply_update_files(str(art['update']), str(target), 'upgrade',
                                         limits=Limits(seconds=30))
            self.assertEqual(result['status'], 'already')
            self.assertEqual(target.read_bytes(), art['new_goc'].read_bytes())

    def test_publisher_failure_preserves_already_published_update(self):
        with tempfile.TemporaryDirectory(prefix='goc-pubfail-') as name:
            d = Path(name)
            art = write_seed_artifacts(d, 0)
            published = d / 'published.gocu'
            shutil.copyfile(art['update'], published)
            before = published.read_bytes()

            bad_old = d / 'bad-old.goc'
            # GOC1 magic/version/reserved/count=0 header, then missing footer.
            bad_old.write_bytes(b'GOC1\x01\x00\x00\x00\x00\x00')
            failed = run_cli(['make-update', str(bad_old), str(art['new_goc']),
                              '--output', str(published)])
            self.assertEqual(failed.returncode, 1)
            self.assertIn(b'truncated pack', failed.stderr)
            self.assertEqual(published.read_bytes(), before)

            fresh = d / 'never-created.gocu'
            failed2 = run_cli(['make-update', str(bad_old), str(art['new_goc']),
                               '--output', str(fresh)])
            self.assertEqual(failed2.returncode, 1)
            self.assertFalse(fresh.exists())
            self.assertEqual(list(d.glob('*.part')), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
