import io
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import unittest

from glyph_outline_container import CodecError, Decoder, Encoder, Limits, distribute, glyph, receive
from oracle import block, pack, raw, raw_record
from regression_fixture import (POINTS, build_pack, expected_outlines,
                                parse_gor_points, sample_shapes)


def independent(shapes):
    """Build a valid pack directly from raw shapes (oracle-side construction)."""
    from glyph_outline_container.codec import Budget, compress
    from glyph_outline_container import Limits
    records = []
    budget = Budget(Limits(), 'source')
    for key, shape in sorted(shapes.items()):
        body = raw_record(key, shape)[5:]
        payload = body if shape[0] else bytes(compress(body, 0, budget))
        records.append(block(key, shape[0], payload, body))
    return pack(records)

CLI = [sys.executable or os.readlink('/proc/self/exe'), '-B', '-m', 'glyph_outline_container']
ID = (1, 0, 0, 1)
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
          7: (0, [[(-(2**31), 2**31 - 1, 0), (2**31 - 1, -(2**31), 0)]]),
          9: (0, [[(0, 0, 0)] * 160]), 10: (0, [])}


def encode_gor(shapes):
    output = io.BytesIO()
    session = Encoder(output.write)
    try:
        session.feed(raw(shapes))
        session.finish()
    finally:
        session.close()
    return output.getvalue()


def decode_all(data, limits=None):
    output = io.BytesIO()
    records = {}
    session = Decoder(output.write, lambda i, k, b: records.__setitem__(i, (k, bytes(b))),
                      limits=limits)
    try:
        session.feed(data)
        info = session.finish()
    finally:
        session.close()
    return output.getvalue(), records, info


class DispatchFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / 'source.goc'
        self.source.write_bytes(encode_gor(SHAPES))
        self.out = self.root / 'delivery'
        self.out.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def _deliver(self, ids, max_packs=2, transfer_cap=16 << 20, decode_cap=16 << 20):
        return distribute(self.source, self.out, ids, max_packs, transfer_cap, decode_cap)

    def subpacks(self, manifest):
        return [(self.out / item['file']).read_bytes() for item in manifest['packs']]


class CapacityRegressionTests(DispatchFixture, unittest.TestCase):
    def test_fixed_sample_scenarios(self):
        sample = self.root / 'sample.goc'
        sample.write_bytes(build_pack())
        manifest = distribute(sample, self.out, [20, 21, 30, 31], 2, 13000, 28000)
        self.assertEqual(len(manifest['packs']), 2)
        for item in manifest['packs']:
            self.assertLessEqual(item['transfer_bytes'], 13000)
            self.assertLessEqual(item['decode_bytes'], 28000)
            data = (self.out / item['file']).read_bytes()
            # Every delivered file is an independent valid GOC1 v1.
            gor, records, _ = decode_all(data)
            self.assertEqual(len(data), item['transfer_bytes'])
            self.assertEqual(len(gor), item['decode_bytes'])
        # Independent outline expectations for every assigned ID.
        source_bytes = sample.read_bytes()
        outlines = expected_outlines()
        for item in manifest['packs']:
            data = (self.out / item['file']).read_bytes()
            for glyph_id in item['ids']:
                from_source, _ = glyph(io.BytesIO(source_bytes), glyph_id)
                from_subpack, _ = glyph(io.BytesIO(data), glyph_id)
                self.assertEqual(from_subpack, from_source)
                got_id, points = parse_gor_points(from_subpack)
                self.assertEqual(got_id, glyph_id)
                self.assertEqual([points], outlines[glyph_id])
                self.assertEqual(len(points), 2 * POINTS)

        single = self.root / 'single'
        single.mkdir()
        ok = distribute(sample, single, [40], 1, 4500, 9500)
        self.assertEqual(ok['packs'][0]['transfer_bytes'], 4221)
        self.assertLessEqual(ok['packs'][0]['decode_bytes'], 9500)
        data = (single / 'subpack-0.goc').read_bytes()
        from_source, _ = glyph(io.BytesIO(source_bytes), 40)
        from_subpack, _ = glyph(io.BytesIO(data), 40)
        self.assertEqual(from_subpack, from_source)
        got_id, points = parse_gor_points(from_subpack)
        self.assertEqual((got_id, [points]), (40, outlines[40]))

        tight = self.root / 'tight'
        tight.mkdir()
        with self.assertRaisesRegex(CodecError, '^capacity source$'):
            distribute(sample, tight, [40], 1, 4220, 9500)
        self.assertEqual(list(tight.iterdir()), [])

    def test_fixed_sample_actual_point_values(self):
        sample = self.root / 'sample.goc'
        sample.write_bytes(build_pack())
        manifest = distribute(sample, self.out, [20, 21, 30, 31], 2, 13000, 28000)
        expected = expected_outlines()
        for item in manifest['packs']:
            data = (self.out / item['file']).read_bytes()
            for glyph_id in item['ids']:
                gor, _ = glyph(io.BytesIO(data), glyph_id)
                _, points = parse_gor_points(gor)
                self.assertEqual(points, expected[glyph_id][0])
        # Direct check of the deterministic raw outlines.
        shapes = sample_shapes()
        self.assertEqual(shapes[1][1][0][:3], [(0, 0, 0), (1, 1, 0), (2, 2, 0)])
        self.assertEqual(shapes[2][1][0][:4], [
            (2147483647, 2147483647, 0), (-2147483647, -2147483647, 1),
            (2147483647, 2147483647, 0), (-2147483647, -2147483647, 1)])


class DispatchSearchTests(DispatchFixture, unittest.TestCase):
    def test_every_request_assigned_once_each_pack_nonempty(self):
        # A cap below any feasible single-pack size forces the two-pack split.
        manifest = distribute(self.source, self.out, [1, 2, 3, 4], 2, 300, 16 << 20)
        assigned = [glyph_id for item in manifest['packs'] for glyph_id in item['ids']]
        self.assertEqual(sorted(assigned), [1, 2, 3, 4])
        self.assertTrue(all(item['ids'] for item in manifest['packs']))
        self.assertEqual(len(manifest['packs']), 2)
        for item in manifest['packs']:
            self.assertLessEqual(item['transfer_bytes'], 300)

    def test_single_pack_keeps_original_definitions_and_dependencies(self):
        manifest = distribute(self.source, self.out, [1, 2], 1, 16 << 20, 16 << 20)
        self.assertEqual(len(manifest['packs']), 1)
        data = self.subpacks(manifest)[0]
        _, sub_records, _ = decode_all(data)
        _, src_records, _ = decode_all(self.source.read_bytes())
        # Requested glyphs and their transitive deps keep original bodies.
        for glyph_id in (1, 2, 3, 4, 6):
            self.assertEqual(sub_records[glyph_id], src_records[glyph_id])

    def test_shared_dependency_delivered_in_both_packs(self):
        # Large simple leaves make flattening too big, so compounds must keep
        # their original form and each subpack carries the shared dependency.
        big = {
            6: (0, [[(index, -index, index % 2) for index in range(400)]]),
            2: (1, [(6, ID, 0, 0), (6, ID, 0, 0)]),
            3: (1, [(6, ID, 0, 0), (6, ID, 0, 0)]),
        }
        big_source = self.root / 'big.goc'
        big_source.write_bytes(encode_gor(big))
        single_out = self.root / 'big-single'
        single_out.mkdir()
        single = distribute(big_source, single_out, [2, 3], 1, 16 << 20, 16 << 20)
        one_pack_size = single['packs'][0]['transfer_bytes']
        manifest = distribute(big_source, self.out, [2, 3], 2,
                              one_pack_size - 1, 16 << 20)
        self.assertEqual(len(manifest['packs']), 2)
        assigned_seen = set()
        for item, data in zip(manifest['packs'], self.subpacks(manifest)):
            _, records, _ = decode_all(data)
            self.assertIn(6, records)  # both compounds carry the shared leaf
            for glyph_id in item['ids']:
                self.assertEqual(records[glyph_id][0], 1)  # original compound kept
                assigned_seen.add(glyph_id)
        self.assertEqual(assigned_seen, {2, 3})
        source_glyph, _ = glyph(io.BytesIO(big_source.read_bytes()), 6)
        for data in self.subpacks(manifest):
            sub_glyph, _ = glyph(io.BytesIO(data), 6)
            self.assertEqual(sub_glyph, source_glyph)

    def test_glyph_outputs_byte_identical_source_vs_subpack(self):
        requested = [1, 2, 4, 9]
        manifest = distribute(self.source, self.out, requested, 2, 16 << 20, 16 << 20)
        source_bytes = self.source.read_bytes()
        for item in manifest['packs']:
            data = (self.out / item['file']).read_bytes()
            for glyph_id in item['ids']:
                expected, _ = glyph(io.BytesIO(source_bytes), glyph_id)
                actual, _ = glyph(io.BytesIO(data), glyph_id)
                self.assertEqual(actual, expected)

    def test_compound_may_be_flattened_but_stays_equivalent(self):
        # A tiny transfer cap forces the flattening route for ID 40-style data.
        sample = self.root / 'sample.goc'
        sample.write_bytes(build_pack())
        target = self.root / 'flat'
        target.mkdir()
        manifest = distribute(sample, target, [40], 1, 4500, 9500)
        data = (target / manifest['packs'][0]['file']).read_bytes()
        _, records, _ = decode_all(data)
        self.assertEqual(records[40][0], 0)  # shipped as an equivalent simple glyph
        source_glyph, _ = glyph(io.BytesIO(sample.read_bytes()), 40)
        sub_glyph, _ = glyph(io.BytesIO(data), 40)
        self.assertEqual(sub_glyph, source_glyph)
        # No other records: flattening removed the dependency entirely.
        self.assertEqual(set(records), {40})

    def test_flatten_route_dropped_when_it_breaks_v1_point_cap(self):
        # Two references to a 3000-point leaf expand to 6000 points, which no
        # single simple glyph may hold (4096 cap): keep the original compound.
        shapes = {
            1: (0, [[(index, index, 0) for index in range(3000)]]),
            5: (1, [(1, ID, 0, 0), (1, ID, 0, 0)]),
        }
        source = self.root / 'wide.goc'
        source.write_bytes(encode_gor(shapes))
        target = self.root / 'wide-out'
        target.mkdir()
        manifest = distribute(source, target, [5], 1, 16 << 20, 16 << 20)
        data = (target / manifest['packs'][0]['file']).read_bytes()
        _, records, _ = decode_all(data)
        self.assertEqual(records[5][0], 1)  # original compound definition kept
        self.assertIn(1, records)            # leaf shipped as a transitive dependency
        source_glyph, _ = glyph(io.BytesIO(source.read_bytes()), 5)
        sub_glyph, _ = glyph(io.BytesIO(data), 5)
        self.assertEqual(sub_glyph, source_glyph)

    def test_deterministic_across_chunk_sizes_and_runs(self):
        results = []
        for chunk in (1, 3, 4096, 65536):
            directory = self.root / f'chunk-{chunk}'
            directory.mkdir()
            manifest = distribute(self.source, directory, [1, 2, 3, 4, 6], 2,
                                  16 << 20, 16 << 20, limits=Limits(chunk=chunk))
            results.append((manifest['assignments'],
                            [self.root.joinpath(f'chunk-{chunk}', p['file']).read_bytes()
                             for p in manifest['packs']]))
        reference = results[0]
        for other in results[1:]:
            self.assertEqual(other[0], reference[0])
            self.assertEqual(other[1], reference[1])
        # Re-running into a fresh directory yields identical bytes.
        again = self.root / 'again'
        again.mkdir()
        manifest = distribute(self.source, again, [1, 2, 3, 4, 6], 2, 16 << 20, 16 << 20)
        self.assertEqual([(again / p['file']).read_bytes() for p in manifest['packs']],
                         reference[1])

    def test_missing_id_distinct_from_capacity_and_bad_source(self):
        with self.assertRaisesRegex(CodecError, '^glyph_missing source$'):
            distribute(self.source, self.out, [99], 1, 16 << 20, 16 << 20)
        with self.assertRaisesRegex(CodecError, '^capacity source$'):
            distribute(self.source, self.out, [9], 1, 1, 16 << 20)
        bad = self.root / 'bad.goc'
        bad.write_bytes(b'not a pack at all')
        with self.assertRaises(CodecError) as raised:
            distribute(bad, self.out, [1], 1, 16 << 20, 16 << 20)
        self.assertEqual(raised.exception.role, 'source')
        self.assertEqual(raised.exception.category, 'magic')
        self.assertEqual(raised.exception.offset, 0)

    def test_creates_nested_output_directory(self):
        nested = self.root / 'a' / 'b' / 'delivery'
        manifest = distribute(self.source, nested, [1, 6], 1, 16 << 20, 16 << 20)
        self.assertTrue((nested / 'dispatch.json').is_file())
        self.assertTrue((nested / manifest['packs'][0]['file']).is_file())

    def test_no_publication_on_failure_preserves_previous_batch(self):
        first = distribute(self.source, self.out, [1, 2], 1, 16 << 20, 16 << 20)
        published = [(self.out / p['file']).read_bytes() for p in first['packs']]
        manifest_before = (self.out / 'dispatch.json').read_bytes()
        with self.assertRaises(CodecError):
            distribute(self.source, self.out, [9], 1, 1, 16 << 20)
        self.assertEqual([(self.out / p['file']).read_bytes() for p in first['packs']],
                         published)
        self.assertEqual((self.out / 'dispatch.json').read_bytes(), manifest_before)
        # Same valid input re-runs and delivers again.
        rerun = distribute(self.source, self.out, [1, 2], 1, 16 << 20, 16 << 20)
        self.assertEqual([(self.out / p['file']).read_bytes() for p in rerun['packs']],
                         published)


class ReceiveTests(DispatchFixture, unittest.TestCase):
    def _deliver(self, ids, max_packs=2):
        manifest = distribute(self.source, self.out, ids, max_packs, 16 << 20, 16 << 20)
        return manifest

    def test_receive_publishes_definition_stream_and_reencodes(self):
        manifest = self._deliver([2, 4])
        item = manifest['packs'][0]
        ids = item['ids']
        subpack = self.out / item['file']
        output = self.root / 'station.gor'
        info = receive(subpack, output, ids, 16 << 20, 16 << 20)
        self.assertEqual(info['decode_bytes'], output.stat().st_size)
        gor = output.read_bytes()
        # Re-encode the published definition stream, then expand the assigned ID.
        re_pack = self.root / 'reencoded.goc'
        re_data = encode_gor(_shapes_from_gor(gor))
        re_pack.write_bytes(re_data)
        for glyph_id in ids:
            before, _ = glyph(io.BytesIO(self.source.read_bytes()), glyph_id)
            after, _ = glyph(io.BytesIO(re_data), glyph_id)
            self.assertEqual(after, before)

    def test_footer_corruption_rejected_and_first_result_stays_usable(self):
        # Two independent compounds sharing a dependency; force two packs.
        manifest = distribute(self.source, self.out, [2, 3], 2, 180, 16 << 20)
        self.assertEqual(len(manifest['packs']), 2)
        first_item, second_item = manifest['packs']
        first_out = self.root / 'first.gor'
        receive(self.out / first_item['file'], first_out, first_item['ids'],
                16 << 20, 16 << 20)
        first_bytes = first_out.read_bytes()

        good_second = (self.out / second_item['file']).read_bytes()
        corrupted = bytearray(good_second)
        corrupted[-1] ^= 0x01  # damage inside the whole-pack SHA-256 field
        corrupt_path = self.root / 'corrupt.goc'
        corrupt_path.write_bytes(corrupted)
        second_out = self.root / 'second.gor'
        second_out.write_bytes(b'previous station file')
        with self.assertRaises(CodecError) as raised:
            receive(corrupt_path, second_out, second_item['ids'], 16 << 20, 16 << 20)
        self.assertEqual(raised.exception.category, 'pack_sha')
        self.assertEqual(raised.exception.role, 'subpack')
        self.assertEqual(raised.exception.offset, len(corrupted) - 32)
        # Footer failure must not replace the station's existing file.
        self.assertEqual(second_out.read_bytes(), b'previous station file')
        self.assertEqual(first_out.read_bytes(), first_bytes)

        # Resend the intact second subpack: it verifies independently.
        receive(self.out / second_item['file'], second_out, second_item['ids'],
                16 << 20, 16 << 20)
        self.assertNotEqual(second_out.read_bytes(), b'previous station file')
        gor, records, _ = decode_all((self.out / second_item['file']).read_bytes())
        self.assertEqual(second_out.read_bytes(), gor)
        for glyph_id in second_item['ids']:
            expected, _ = glyph(io.BytesIO(self.source.read_bytes()), glyph_id)
            actual, _ = glyph(io.BytesIO((self.out / second_item['file']).read_bytes()),
                              glyph_id)
            self.assertEqual(actual, expected)

    def test_receive_checks_capacity_and_id_presence(self):
        manifest = self._deliver([6])
        item = manifest['packs'][0]
        subpack = self.out / item['file']
        output = self.root / 'x.gor'
        with self.assertRaisesRegex(CodecError, '^capacity subpack$'):
            receive(subpack, output, item['ids'], 10, 16 << 20)
        with self.assertRaisesRegex(CodecError, '^glyph_missing subpack$'):
            receive(subpack, output, [item['ids'][0] + 100], 16 << 20, 16 << 20)
        self.assertFalse(output.exists())

    def test_receive_malformed_inputs_role_and_offsets(self):
        good = GOLD_PACK
        cases = [
            (good[:-1], 'truncated', len(good) - 1),
            (good + b'X', 'trailing', len(good)),
        ]
        output = self.root / 'out.gor'
        for data, category, offset in cases:
            path = self.root / f'case-{category}.goc'
            path.write_bytes(data)
            with self.assertRaises(CodecError) as raised:
                receive(path, output, [1], 16 << 20, 16 << 20)
            self.assertEqual((raised.exception.category, raised.exception.role,
                              raised.exception.offset), (category, 'subpack', offset))
        # Bad CRC.
        bad_crc = bytearray(good)
        bad_crc[28] ^= 1
        path = self.root / 'crc.goc'
        path.write_bytes(bad_crc)
        with self.assertRaisesRegex(CodecError, '^crc subpack 28$'):
            receive(path, output, [1], 16 << 20, 16 << 20)
        # Valid-CRC illegal reference graph (self cycle).
        cycle = independent({1: (1, [(1, ID, 0, 0)])})
        path = self.root / 'cycle.goc'
        path.write_bytes(cycle)
        with self.assertRaisesRegex(CodecError, '^cycle subpack 21$'):
            receive(path, output, [1], 16 << 20, 16 << 20)
        self.assertFalse(output.exists())

    def test_receive_single_byte_chunks_matches_large_chunks(self):
        manifest = self._deliver([2, 4, 6])
        item = manifest['packs'][0]
        subpack = self.out / item['file']
        normal = self.root / 'normal.gor'
        tiny = self.root / 'tiny.gor'
        receive(subpack, normal, item['ids'], 16 << 20, 16 << 20)
        receive(subpack, tiny, item['ids'], 16 << 20, 16 << 20, limits=Limits(chunk=1))
        self.assertEqual(tiny.read_bytes(), normal.read_bytes())


def _shapes_from_gor(gor):
    """Parse a full GOR1 stream back into the oracle shape dictionary."""
    import struct
    assert gor[:4] == b'GOR1'
    count = struct.unpack_from('<I', gor, 4)[0]
    pos = 8
    shapes = {}
    for _ in range(count):
        glyph_id, kind = struct.unpack_from('<IB', gor, pos)
        pos += 5
        if kind == 0:
            points_n, contours_n = struct.unpack_from('<HH', gor, pos)
            pos += 4
            ends = list(struct.unpack_from(f'<{contours_n}H', gor, pos))
            pos += 2 * contours_n
            points = [struct.unpack_from('<iiB', gor, pos + 9 * i)
                      for i in range(points_n)]
            pos += 9 * points_n
            contours = []
            start = 0
            for end in ends:
                contours.append(list(points[start:end + 1]))
                start = end + 1
            assert not contours or points_n == ends[-1] + 1
            shapes[glyph_id] = (0, contours)
        else:
            # Compound body: u16 component count, then 16-byte edges (I + 4b + 2i).
            number = struct.unpack_from('<H', gor, pos)[0]
            pos += 2
            edges = []
            for _ in range(number):
                ref, a, b, c, d, tx, ty = struct.unpack_from('<I4bii', gor, pos)
                pos += 16
                edges.append((ref, (a, b, c, d), tx, ty))
            shapes[glyph_id] = (1, edges)
    assert pos == len(gor), (pos, len(gor))
    return shapes


class DispatchMalformedSourceTests(DispatchFixture, unittest.TestCase):
    def test_source_role_on_every_error_class(self):
        output = self.root / 'unused'
        cases = [
            (GOLD_PACK[:-5], 'truncated'),
            (bytearray(GOLD_PACK) + b'junk', 'trailing'),
        ]
        for data, category in cases:
            path = self.root / f'src-{category}.goc'
            path.write_bytes(bytes(data))
            with self.assertRaises(CodecError) as raised:
                distribute(path, output, [1], 1, 16 << 20, 16 << 20)
            self.assertEqual(raised.exception.role, 'source')
            self.assertEqual(raised.exception.category, category)
        cycle = self.root / 'cycle.goc'
        cycle.write_bytes(independent({1: (1, [(1, ID, 0, 0)])}))
        with self.assertRaisesRegex(CodecError, '^cycle source 21$'):
            distribute(cycle, output, [1], 1, 16 << 20, 16 << 20)


class CLIDispatchTests(DispatchFixture, unittest.TestCase):
    def test_cli_distribute_and_receive_roundtrip(self):
        sample = self.root / 'sample.goc'
        sample.write_bytes(build_pack())
        command = CLI + ['distribute', str(sample), '--out-dir', str(self.out),
                         '--max-packs', '2', '--transfer-cap', '13000',
                         '--decode-cap', '28000']
        for glyph_id in (20, 21, 30, 31):
            command += ['--id', str(glyph_id)]
        result = subprocess.run(command, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads(result.stdout)
        for item in manifest['packs']:
            subpack = self.out / item['file']
            station = self.root / f"station-{item['index']}.gor"
            command = CLI + ['receive', str(subpack), '--output', str(station),
                             '--transfer-cap', '13000', '--decode-cap', '28000']
            for glyph_id in item['ids']:
                command += ['--id', str(glyph_id)]
            received = subprocess.run(command, capture_output=True, timeout=20)
            self.assertEqual(received.returncode, 0, received.stderr)
            info = json.loads(received.stdout)
            self.assertEqual(info['transfer_bytes'], item['transfer_bytes'])
            self.assertEqual(info['decode_bytes'], item['decode_bytes'])

    def test_cli_distinguishable_diagnostics(self):
        missing = subprocess.run(
            CLI + ['distribute', str(self.source), '--out-dir', str(self.out),
                   '--max-packs', '1', '--transfer-cap', '1000000',
                   '--decode-cap', '1000000', '--id', '999'],
            capture_output=True, timeout=20)
        self.assertEqual(missing.stderr, b'glyph_missing source\n')
        capacity = subprocess.run(
            CLI + ['distribute', str(self.source), '--out-dir', str(self.out),
                   '--max-packs', '1', '--transfer-cap', '10',
                   '--decode-cap', '1000000', '--id', '9'],
            capture_output=True, timeout=20)
        self.assertEqual(capacity.stderr, b'capacity source\n')
        bad = self.root / 'bad.goc'
        bad.write_bytes(b'xxxx' + GOLD_PACK[4:])
        invalid = subprocess.run(
            CLI + ['distribute', str(bad), '--out-dir', str(self.out),
                   '--max-packs', '1', '--transfer-cap', '1000000',
                   '--decode-cap', '1000000', '--id', '1'],
            capture_output=True, timeout=20)
        self.assertEqual(invalid.stderr, b'magic source 0\n')

    def test_sigkill_before_publish_then_rerun(self):
        command = CLI + ['distribute', str(self.source), '--out-dir', str(self.out),
                         '--max-packs', '1', '--transfer-cap', '16777216',
                         '--decode-cap', '16777216', '--id', '1', '--id', '2']
        ready_read, ready_write = os.pipe()
        release_read, release_write = os.pipe()
        env = dict(os.environ, GOC_TEST_BARRIER='1', GOC_TEST_READY_FD=str(ready_write),
                   GOC_TEST_RELEASE_FD=str(release_read))
        try:
            with subprocess.Popen(command, env=env, pass_fds=(ready_write, release_read),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                self.assertTrue(select.select([ready_read], [], [], 5)[0])
                self.assertEqual(os.read(ready_read, 1), b'R')
                os.kill(proc.pid, signal.SIGKILL)
                proc.communicate(timeout=5)
            # Nothing was published.
            self.assertEqual(list(self.out.iterdir()), [])
        finally:
            for fd in (ready_read, ready_write, release_read, release_write):
                os.close(fd)
        restarted = subprocess.run(
            CLI + ['distribute', str(self.source), '--out-dir', str(self.out),
                   '--max-packs', '1', '--transfer-cap', '16777216',
                   '--decode-cap', '16777216', '--id', '1', '--id', '2'],
            capture_output=True, timeout=20)
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        manifest = json.loads(restarted.stdout)
        self.assertTrue((self.out / 'dispatch.json').exists())
        for item in manifest['packs']:
            self.assertTrue((self.out / item['file']).exists())

    def test_sigkill_during_receive_keeps_station_file(self):
        manifest = self._deliver([6])
        item = manifest['packs'][0]
        station = self.root / 'station.gor'
        station.write_bytes(b'station incumbent')
        command = CLI + ['receive', str(self.out / item['file']),
                         '--output', str(station), '--transfer-cap', '16777216',
                         '--decode-cap', '16777216', '--id', str(item['ids'][0])]
        ready_read, ready_write = os.pipe()
        release_read, release_write = os.pipe()
        env = dict(os.environ, GOC_TEST_BARRIER='1', GOC_TEST_READY_FD=str(ready_write),
                   GOC_TEST_RELEASE_FD=str(release_read))
        try:
            with subprocess.Popen(command, env=env, pass_fds=(ready_write, release_read),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                self.assertTrue(select.select([ready_read], [], [], 5)[0])
                os.read(ready_read, 1)
                os.kill(proc.pid, signal.SIGKILL)
                proc.communicate(timeout=5)
        finally:
            for fd in (ready_read, ready_write, release_read, release_write):
                os.close(fd)
        self.assertEqual(station.read_bytes(), b'station incumbent')
        self.assertEqual(list(self.root.glob('*.part')), [])
        restarted = subprocess.run(command, capture_output=True, timeout=20)
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        self.assertNotEqual(station.read_bytes(), b'station incumbent')


if __name__ == '__main__':
    unittest.main()
