#!/usr/bin/env python3
"""Repair-feature resource regression (seed 86271 workloads).

Campaign layout (mirrors tools/verify_baseline.py methodology):

* Warmup round plus three formal rounds.  Each round spawns two independent
  worker processes; every worker handles the six seed-86271 baseline glyph
  packs (the three baseline styles, each twice) end to end: encode the GOC1,
  archive a GOCR1 repair file, damage a copy under the guaranteed model,
  restore byte-exactly, then check production verify and decode output.
* Resource ceilings are judged from the maxima over all formal rounds and
  both operations (archive / restore):
    - repair logical length <= 0.28 * pack_bytes + 12 KiB
    - private staging peak <= 48 MiB (unpublished artifacts + verify staging)
    - every data read/write request <= 64 KiB
  Worker PID lifetime peak RSS is reaped with wait4 like the baseline.
* A separate near-limit case builds 340 simple glyphs, each with one 4096
  point contour (coordinates alternate between +/-2147483647 with equal sign,
  flags alternate from 0) and restores two differently damaged copies with
  one published repair file.
* Small-pack hostile coverage (exhaustive truncations/single-byte damage and
  repair-file corruption diagnostics) plus SIGKILL-before-publish reruns for
  both entries live in tests/test_repair.py and are executed as the unit
  regression step of this script.

Outputs a JSON report on stdout and optionally --report-dir/report.json.
Runs fully offline with the Python 3.11 standard library.
"""
import argparse
import hashlib
import json
import os
import platform
import random
import select
import shutil
import signal
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT))

import verify_baseline as vb  # noqa: E402
from glyph_outline_container import Limits  # noqa: E402
from glyph_outline_container.cli import operate  # noqa: E402
from glyph_outline_container.repair import (  # noqa: E402
    STAGING_LIMIT, IO_LIMIT, create_repair, restore_pack)

PYTHON = sys.executable or os.readlink('/proc/self/exe')
SEED = 86271
CASES = ('smooth', 'random', 'shared') * 2
CHUNKS = (4093, 8191, 1021)
ROUND_COUNT = 4          # index 0 is warmup, 1..3 are formal
PACKS_PER_WORKER = 6
WORKERS_PER_ROUND = 2
REPAIR_SIZE_EXTRA = 12 * 1024
UNIT_COMMAND = [PYTHON, '-B', '-m', 'unittest', 'discover', '-s', 'tests']


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Damage planning
# ---------------------------------------------------------------------------

def plan_damage(worker, index, pack_bytes):
    """Return (kind, descriptor, corrupted_bytes_builder seed params)."""
    rng = random.Random(SEED + 7919 * worker + 104729 * index)
    n = pack_bytes
    quantum = 4096
    if index == 0 and n > 2 * quantum + 1:
        # 4096-byte window whose start sits one byte before a grid boundary,
        # so the corruption spans two 4096-byte coding blocks.
        boundaries = [b for b in range(quantum, n - quantum, quantum)]
        boundary = rng.choice(boundaries) if boundaries else quantum
        start = max(0, boundary - 1)
        length = min(quantum, n - start)
        return ('cross_boundary_overwrite', dict(start=start, length=length),
                'xor_ff')
    if index == 1:
        length = rng.choice([1, 7, 100, 4095, quantum, rng.randint(1, quantum)])
        length = min(length, n)
        start = rng.randrange(0, n - length + 1)
        return ('random_overwrite', dict(start=start, length=length), 'random')
    if index == 2:
        cut = rng.choice([1, 2, 100, 4095, quantum, rng.randint(1, quantum)])
        cut = min(cut, n)
        return ('tail_truncation', dict(cut=cut), None)
    if index == 3:
        length = min(quantum, n)
        return ('header_overwrite', dict(start=0, length=length), 'random')
    if index == 4:
        cut = min(quantum, n)
        return ('tail_truncation_4096', dict(cut=cut), None)
    # index == 5: overwrite hugging the final 4096 grid boundary / tail.
    last_boundary = max(0, ((n - 1) // quantum) * quantum)
    start = max(0, last_boundary - rng.randint(1, min(quantum - 1,
                                                      max(1, last_boundary))))
    length = min(quantum, n - start)
    return ('tail_region_overwrite', dict(start=start, length=length), 'xor_5a')


def apply_damage(original, plan):
    kind, desc, style = plan
    n = len(original)
    if kind.startswith('tail_truncation'):
        return original[:n - desc['cut']], dict(kind=kind, **desc)
    start, length = desc['start'], desc['length']
    damaged = bytearray(original)
    segment = bytes(damaged[start:start + length])
    if style == 'random':
        rng = random.Random(SEED + start * 131 + length * 17)
        replacement = bytes(rng.randrange(256) for _ in range(length))
    elif style == 'xor_ff':
        replacement = bytes(value ^ 0xFF for value in segment)
    else:
        replacement = bytes(value ^ 0x5A for value in segment)
    damaged[start:start + length] = replacement
    return bytes(damaged), dict(kind=kind, **desc)


# ---------------------------------------------------------------------------
# Worker process: six packs, archive + damage + restore + independent checks
# ---------------------------------------------------------------------------

def worker_main(directory, worker, gate, ready):
    vb.imports(ROOT)
    os.write(ready, b'R')
    os.close(ready)
    if not select.select([gate], [], [], 120)[0]:
        raise TimeoutError('start barrier')
    if os.read(gate, 1) != b'':
        raise RuntimeError('invalid barrier release')
    os.close(gate)

    packs = []
    for index in range(PACKS_PER_WORKER):
        stem = directory / f'w{worker}-{index}'
        raw_path = directory / f'{worker}-{index}.raw'
        raw_bytes = raw_path.read_bytes()
        limits = Limits(chunk=CHUNKS[index % len(CHUNKS)])

        goc_path = stem.with_suffix('.goc')
        repair_path = stem.with_suffix('.gocr')
        damaged_path = stem.with_suffix('.damaged.goc')
        restored_path = stem.with_suffix('.restored.goc')
        decoded_path = stem.with_suffix('.decoded.gor')

        encode_result = operate('encode', raw_path, goc_path, limits=limits)
        original = goc_path.read_bytes()
        pack_digest = sha256_bytes(original)
        assert encode_result['output_sha256'] == pack_digest

        archive_info = create_repair(goc_path, repair_path, limits=limits)
        repair_bytes = repair_path.stat().st_size
        assert repair_bytes == archive_info['repair_bytes']
        assert repair_bytes * 100 <= 28 * len(original) + REPAIR_SIZE_EXTRA * 100

        plan = plan_damage(worker, index, len(original))
        damaged, damage_desc = apply_damage(original, plan)
        damaged_path.write_bytes(damaged)

        restore_info = restore_pack(
            damaged_path, repair_path, pack_digest, restored_path,
            limits=limits)
        restored = restored_path.read_bytes()
        byte_match = restored == original
        assert byte_match, f'{stem.name}: restored bytes differ'
        assert restore_info['output_sha256'] == pack_digest

        verified = operate('verify', restored_path, limits=limits)
        assert verified['scope'] == 'full'

        operate('decode', restored_path, decoded_path, limits=limits)
        decode_match = decoded_path.read_bytes() == raw_bytes
        assert decode_match, f'{stem.name}: decode does not match GOR1 fixture'

        packs.append(dict(
            worker=worker, index=index, style=CASES[index],
            pack_bytes=len(original), repair_bytes=repair_bytes,
            repair_ratio=(repair_bytes / (0.28 * len(original) + 12288)),
            damage=damage_desc, damaged_bytes=len(damaged),
            byte_match=byte_match, verify_scope=verified['scope'],
            verify_count=verified['count'], decode_match=decode_match,
            archive=dict(staging_peak_bytes=archive_info['staging_peak_bytes'],
                         max_io_request=archive_info['max_io_request']),
            restore=dict(staging_peak_bytes=restore_info['staging_peak_bytes'],
                         max_io_request=restore_info['max_io_request']),
        ))
    completed_ns = time.monotonic_ns()
    print(json.dumps(dict(pid=os.getpid(), worker=worker,
                          completed_ns=completed_ns, packs=packs)), flush=True)


def kill_pid(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def round_run(directory, round_index, deadline, evidence):
    gate_read, gate_write = os.pipe()
    ready_read, ready_write = os.pipe()
    pending = set()
    processes = []
    report = dict(round=round_index, workers=processes)
    evidence.append(report)
    start = None
    try:
        for worker in range(WORKERS_PER_ROUND):
            command = [PYTHON, '-B', str(ROOT / 'tools' / 'verify_repair.py'),
                       '--worker', str(directory), str(worker),
                       str(gate_read), str(ready_write)]
            info = dict(command=command)
            processes.append(info)
            pid = os.fork()
            if pid == 0:
                try:
                    os.close(gate_write)
                    os.close(ready_read)
                    os.set_inheritable(gate_read, True)
                    os.set_inheritable(ready_write, True)
                    for fd, suffix in ((1, 'stdout'), (2, 'stderr')):
                        with (directory / f'worker-{worker}.{suffix}').open('wb') as log:
                            os.dup2(log.fileno(), fd)
                    os.chdir(ROOT)
                    os.execv(PYTHON, command)
                except BaseException as exc:  # pragma: no cover - child bootstrap
                    os.write(2, f'{exc!r}\n'.encode())
                    os._exit(127)
            info['pid'] = pid
            pending.add(pid)
        os.close(ready_write)
        ready_write = None
        tickets = b''
        while len(tickets) != WORKERS_PER_ROUND:
            if not select.select([ready_read], [], [],
                                 max(0, deadline - time.monotonic()))[0]:
                raise TimeoutError('worker ready deadline')
            part = os.read(ready_read, WORKERS_PER_ROUND - len(tickets))
            if not part:
                raise RuntimeError('worker stopped before start')
            tickets += part
        if tickets != b'RR':
            raise RuntimeError('invalid ready signal')
        start = time.monotonic_ns()
        os.close(gate_write)
        gate_write = None
        statuses = {}
        usages = {}
        while pending:
            if time.monotonic() >= deadline:
                raise TimeoutError('round deadline')
            for pid in tuple(pending):
                done, status, usage = os.wait4(pid, os.WNOHANG)
                if done:
                    statuses[pid] = status
                    usages[pid] = usage
                    pending.remove(pid)
                    if status != 0:
                        raise RuntimeError(
                            f'worker {pid} failed status={status}; '
                            f'see {directory}/worker-*.stderr')
            if pending:
                time.sleep(0.005)
    finally:
        for pid in pending:
            kill_pid(pid)
        for pid in pending:
            _, status, usage = os.wait4(pid, 0)
            statuses[pid] = status
            usages[pid] = usage
        for fd in (gate_read, gate_write, ready_read, ready_write):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        unit = {'Linux': 1, 'Darwin': 1024}.get(platform.system(), 1)
        if unit is None:
            raise RuntimeError('unknown wait4 RSS unit')
        for worker, info in enumerate(processes):
            pid = info['pid']
            info['exit'] = os.waitstatus_to_exitcode(statuses[pid])
            info['rss_kib'] = usages[pid].ru_maxrss / unit
            for suffix in ('stdout', 'stderr'):
                log = directory / f'worker-{worker}.{suffix}'
                info[suffix] = log.read_text(errors='replace') if log.exists() else ''
    worker_results = []
    for info in processes:
        result = json.loads(info['stdout'].strip().splitlines()[-1])
        if (result['pid'] != info['pid']
                or len(result['packs']) != PACKS_PER_WORKER):
            raise RuntimeError('incomplete worker evidence')
        info.update(rss_kib=info['rss_kib'], completed_ns=result['completed_ns'])
        worker_results.extend(result['packs'])
    seconds = (max(info['completed_ns'] for info in processes) - start) / 1e9
    report.update(seconds=seconds,
                  packs=WORKERS_PER_ROUND * PACKS_PER_WORKER,
                  packs_per_second=(WORKERS_PER_ROUND * PACKS_PER_WORKER) / seconds,
                  peak_rss_kib=max(info['rss_kib'] for info in processes),
                  packs_evidence=worker_results)
    return report


def controller_check_outputs(directory, cases):
    """Independent oracle/CLI verification of every artifact on disk."""
    from oracle import open_pack, raw as oracle_raw
    for item in cases:
        worker, index = item['worker'], item['case']
        stem = directory / f'w{worker}-{index}'
        raw_bytes = (directory / f'{worker}-{index}.raw').read_bytes()
        shapes, _ = vb.shape_fixture(worker, index)
        assert oracle_raw(shapes) == raw_bytes, 'fixture drift'
        goc_bytes = stem.with_suffix('.goc').read_bytes()
        assert open_pack(goc_bytes) == shapes, f'oracle pack mismatch {stem.name}'
        restored = stem.with_suffix('.restored.goc').read_bytes()
        assert restored == goc_bytes, f'byte mismatch {stem.name}'
        decoded = stem.with_suffix('.decoded.gor').read_bytes()
        assert decoded == raw_bytes, f'decode mismatch {stem.name}'
        proc = subprocess.run(
            [PYTHON, '-B', '-m', 'glyph_outline_container', 'verify',
             str(stem.with_suffix('.restored.goc'))],
            cwd=ROOT, env=dict(os.environ, PYTHONPATH=str(ROOT)),
            capture_output=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout)['scope'] == 'full'


# ---------------------------------------------------------------------------
# Near-limit 340 x 4096 coordinate-extreme fixture
# ---------------------------------------------------------------------------

def near_limit_main(directory):
    from oracle import raw as oracle_raw
    neg, pos = -2147483647, 2147483647
    shapes = {}
    for glyph in range(1, 341):
        points = []
        for point in range(4096):
            value = pos if point % 2 == 0 else neg
            points.append((value, value, point % 2))
        shapes[glyph] = (0, [points])
    gor_bytes = oracle_raw(shapes)
    gor_path = directory / 'near-340.gor'
    gor_path.write_bytes(gor_bytes)
    t0 = time.monotonic()
    encoded = operate('encode', gor_path, directory / 'near-340.goc',
                      limits=Limits())
    encode_seconds = time.monotonic() - t0
    goc_path = directory / 'near-340.goc'
    original = goc_path.read_bytes()
    assert len(original) <= Limits().input_bytes
    digest = sha256_bytes(original)

    t0 = time.monotonic()
    archive_info = create_repair(goc_path, directory / 'near-340.gocr',
                                 limits=Limits())
    archive_seconds = time.monotonic() - t0
    repair_bytes = (directory / 'near-340.gocr').stat().st_size
    assert repair_bytes * 100 <= 28 * len(original) + REPAIR_SIZE_EXTRA * 100

    results = []
    n = len(original)
    middle_boundary = (n // 2 // 4096) * 4096
    damages = [
        ('cross_boundary_middle',
         apply_damage(original, ('cross_boundary_overwrite',
                                 dict(start=max(0, middle_boundary - 1),
                                      length=4096), 'xor_ff'))[0]),
        ('tail_trunc_4096', original[:n - 4096]),
        ('header_overwrite',
         apply_damage(original, ('header_overwrite',
                                 dict(start=0, length=4096), 'random'))[0]),
    ]
    for label, damaged in damages:
        damaged_path = directory / f'near-{label}.damaged.goc'
        restored_path = directory / f'near-{label}.restored.goc'
        damaged_path.write_bytes(damaged)
        t0 = time.monotonic()
        info = restore_pack(damaged_path, directory / 'near-340.gocr',
                            digest, restored_path, limits=Limits())
        restore_seconds = time.monotonic() - t0
        assert restored_path.read_bytes() == original, label
        verified = operate('verify', restored_path, limits=Limits())
        assert verified['scope'] == 'full'
        decoded_path = directory / f'near-{label}.gor'
        operate('decode', restored_path, decoded_path, limits=Limits())
        assert decoded_path.read_bytes() == gor_bytes
        results.append(dict(label=label, damaged_bytes=len(damaged),
                            recovery=info['recovery'],
                            recovered_blocks=info['recovered_blocks'],
                            staging_peak_bytes=info['staging_peak_bytes'],
                            max_io_request=info['max_io_request'],
                            restore_seconds=round(restore_seconds, 3)))

    import resource
    report = dict(kind='near-limit-340x4096', gor_bytes=len(gor_bytes),
                  pack_bytes=len(original), repair_bytes=repair_bytes,
                  repair_bound=(28 * len(original) + REPAIR_SIZE_EXTRA) / 100,
                  encode_seconds=round(encode_seconds, 3),
                  archive_seconds=round(archive_seconds, 3),
                  archive_staging_peak=archive_info['staging_peak_bytes'],
                  archive_max_io=archive_info['max_io_request'],
                  rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                  damages=results, passed=True)
    print(json.dumps(report, sort_keys=True), flush=True)
    return 0


def run_near_limit(workspace, report):
    directory = workspace / 'near-limit'
    directory.mkdir()
    proc = subprocess.run(
        [PYTHON, '-B', str(ROOT / 'tools' / 'verify_repair.py'),
         '--near-limit', str(directory)],
        cwd=ROOT, capture_output=True, text=True, timeout=600)
    (directory / 'near.stderr').write_text(proc.stderr)
    if proc.returncode != 0:
        report['near_limit'] = dict(exit=proc.returncode, stderr=proc.stderr[-4000:])
        raise RuntimeError('near-limit stage failed: ' + proc.stderr[-2000:])
    lines = [line for line in proc.stdout.strip().splitlines() if line]
    evidence = json.loads(lines[-1])
    assert evidence['passed']
    for damage in evidence['damages']:
        assert damage['staging_peak_bytes'] <= STAGING_LIMIT
        assert damage['max_io_request'] <= IO_LIMIT
    assert evidence['archive_staging_peak'] <= STAGING_LIMIT
    assert evidence['archive_max_io'] <= IO_LIMIT
    assert evidence['repair_bytes'] <= evidence['repair_bound'] + 1
    report['near_limit'] = evidence
    print(f"near-limit: pack={evidence['pack_bytes']} repair={evidence['repair_bytes']} "
          f"rss={evidence['rss_kib']} KiB damages={len(evidence['damages'])}", flush=True)


# ---------------------------------------------------------------------------
# Compact hostile small-pack spot checks (the full matrix + barrier reruns are
# executed by tests/test_repair.py in the unit step)
# ---------------------------------------------------------------------------

def hostile_spot_checks(workspace, report):
    from test_codec import GOLD_PACK
    directory = workspace / 'hostile'
    directory.mkdir()
    pack = directory / 'small.goc'
    pack.write_bytes(GOLD_PACK)
    repair = directory / 'small.gocr'
    archived = create_repair(pack, repair, limits=Limits())
    digest = archived['pack_sha256']
    assert archived['repair_bytes'] * 100 <= 28 * len(GOLD_PACK) + REPAIR_SIZE_EXTRA * 100

    truncations = 0
    for cut in range(len(GOLD_PACK) + 1):
        damaged = GOLD_PACK[:len(GOLD_PACK) - cut]
        dpath = directory / 't.damaged.goc'
        dpath.write_bytes(damaged)
        out = directory / 't.out.goc'
        info = restore_pack(dpath, repair, digest, out, limits=Limits())
        assert out.read_bytes() == GOLD_PACK
        assert info['staging_peak_bytes'] <= STAGING_LIMIT
        truncations += 1

    flips = 0
    for offset in range(0, len(GOLD_PACK), 1):
        damaged = bytearray(GOLD_PACK)
        damaged[offset] ^= 0xFF
        dpath = directory / 'f.damaged.goc'
        dpath.write_bytes(bytes(damaged))
        out = directory / 'f.out.goc'
        restore_pack(dpath, repair, digest, out, limits=Limits())
        assert out.read_bytes() == GOLD_PACK
        flips += 1

    # Repair-file corruption classes must be rejected with source diagnostics.
    good = repair.read_bytes()

    def mutate(fn):
        buffer = bytearray(good)
        fn(buffer)
        return bytes(buffer)

    faults = [
        ('truncated', good[:-1], 'repair_truncated'),
        ('trailing', good + b'junk', 'repair_trailing'),
        ('over_limit', mutate(lambda b: struct.pack_into('<Q', b, 12, 2 ** 63)),
         'repair_declaration'),
        ('bad_magic', mutate(lambda b: b.__setitem__(slice(0, 4), b'XXXX')),
         'repair_magic'),
        ('checksum', mutate(lambda b: b.__setitem__(100, b[100] ^ 1)),
         'repair_checksum'),
    ]
    diagnostics = {}
    damaged = directory / 'h.damaged.goc'
    damaged.write_bytes(GOLD_PACK)
    for label, bad_bytes, category in faults:
        bad_repair = directory / f'bad-{label}.gocr'
        bad_repair.write_bytes(bad_bytes)
        out = directory / f'bad-{label}.out.goc'
        out.write_bytes(b'old')
        try:
            restore_pack(damaged, bad_repair, digest, out, limits=Limits())
        except Exception as exc:  # CodecError expected
            assert type(exc).__name__ == 'CodecError', exc
            assert exc.category == category, (label, exc.category)
            assert out.read_bytes() == b'old'
            diagnostics[label] = f'{exc.category} {exc.role}'
        else:
            raise AssertionError(f'{label} repair was accepted')

    report['hostile_spot'] = dict(truncations=truncations, single_byte_flips=flips,
                                  repair_faults=diagnostics, passed=True)
    print(f'hostile spot: {truncations} truncations + {flips} flips restored; '
          f'repair faults rejected: {sorted(diagnostics)}', flush=True)


def run_unit_suite(report):
    result = dict(command=' '.join(UNIT_COMMAND), cwd=str(ROOT))
    report['unit_tests'] = result
    proc = subprocess.run(UNIT_COMMAND, cwd=ROOT, capture_output=True, text=True,
                         timeout=600)
    result.update(exit=proc.returncode, stdout=proc.stdout[-20000:],
                  stderr=proc.stderr[-20000:])
    if proc.returncode != 0:
        report['error'] = 'unit suite failed'
        print(proc.stdout[-4000:], file=sys.stderr)
        print(proc.stderr[-4000:], file=sys.stderr)
        raise RuntimeError('unit regression suite failed')
    print('unit suite: OK (discover -s tests)', flush=True)


def environment():
    return dict(machine=os.uname().machine, node=os.uname().nodename,
                python=sys.version.split()[0],
                cgroup_cpu_max=Path('/sys/fs/cgroup/cpu.max').read_text().strip()
                if Path('/sys/fs/cgroup/cpu.max').exists() else 'unknown',
                cgroup_memory_max=Path('/sys/fs/cgroup/memory.max').read_text().strip()
                if Path('/sys/fs/cgroup/memory.max').exists() else 'unknown',
                network='offline-by-design (stdlib only)')


def aggregate(report):
    formal = report['rounds'][1:]
    assert len(formal) == 3
    all_packs = [pack for round_report in formal
                 for pack in round_report['packs_evidence']]
    assert len(all_packs) == 3 * WORKERS_PER_ROUND * PACKS_PER_WORKER == 36

    max_repair_ratio = max(p['repair_ratio'] for p in all_packs)
    size_violations = [p for p in all_packs
                       if p['repair_bytes'] * 100
                       > 28 * p['pack_bytes'] + REPAIR_SIZE_EXTRA * 100]
    staging_archive = max(p['archive']['staging_peak_bytes'] for p in all_packs)
    staging_restore = max(p['restore']['staging_peak_bytes'] for p in all_packs)
    io_archive = max(p['archive']['max_io_request'] for p in all_packs)
    io_restore = max(p['restore']['max_io_request'] for p in all_packs)
    rss_max = max(r['peak_rss_kib'] for r in formal)
    throughput = statistics.median(
        [r['packs_per_second'] for r in formal])

    checks = {
        'all_packs_byte_identical': all(p['byte_match'] for p in all_packs),
        'all_packs_verify_full': all(p['verify_scope'] == 'full' for p in all_packs),
        'all_packs_decode_matches_gor': all(p['decode_match'] for p in all_packs),
        'repair_size_within_28pct_plus_12kib': not size_violations,
        'archive_staging_peak_within_48mib': staging_archive <= STAGING_LIMIT,
        'restore_staging_peak_within_48mib': staging_restore <= STAGING_LIMIT,
        'archive_io_request_within_64kib': io_archive <= IO_LIMIT,
        'restore_io_request_within_64kib': io_restore <= IO_LIMIT,
        'worker_rss_within_2048mib': rss_max < 2048 * 1024,
    }
    measurements = [
        dict(name='repair_size_max_ratio', value=round(max_repair_ratio, 6),
             unit='fraction of (0.28N+12KiB) bound', limit=1.0),
        dict(name='archive_staging_peak_bytes', value=staging_archive,
             unit='bytes', limit=STAGING_LIMIT),
        dict(name='restore_staging_peak_bytes', value=staging_restore,
             unit='bytes', limit=STAGING_LIMIT),
        dict(name='archive_max_io_request_bytes', value=io_archive,
             unit='bytes', limit=IO_LIMIT),
        dict(name='restore_max_io_request_bytes', value=io_restore,
             unit='bytes', limit=IO_LIMIT),
        dict(name='formal_worker_peak_rss_kib', value=rss_max, unit='KiB',
             limit=2048 * 1024),
        dict(name='packs_per_second_median', value=round(throughput, 3),
             unit='packs/s (12 packs per round)'),
    ]
    report['measurements'] = measurements
    report['checks'] = [dict(name=name, passed=passed)
                        for name, passed in checks.items()]
    report['resource_verdict'] = all(checks.values())
    print('resource maxima (formal rounds): '
          f'repair_ratio={max_repair_ratio:.4f} '
          f'staging_archive={staging_archive}B staging_restore={staging_restore}B '
          f'io=max({io_archive},{io_restore})B rss={rss_max}KiB '
          f'throughput={throughput:.2f} packs/s verdict={report["resource_verdict"]}',
          flush=True)
    if not report['resource_verdict']:
        raise RuntimeError('resource limits violated: '
                           + json.dumps(checks, sort_keys=True))


def run_campaign(report, workspace, deadline_seconds=1200):
    hard_deadline = time.monotonic() + deadline_seconds
    for index in range(ROUND_COUNT):
        round_dir = workspace / f'round-{index}'
        round_dir.mkdir()
        cases = vb.fixtures(round_dir)
        if index == 0:
            report['workload']['inputs'] = cases
        elif cases != report['workload']['inputs']:
            raise RuntimeError('fixture repeat mismatch')
        item = round_run(round_dir, index, min(time.monotonic() + 240, hard_deadline),
                         report['rounds'])
        controller_check_outputs(round_dir, cases)
        item.update(index=index, warmup=index == 0, controller_oracle_passed=True)
        print(f"round {index}{' (warmup)' if index == 0 else ''}: "
              f"{item['packs_per_second']:.2f} packs/s, peak RSS "
              f"{item['peak_rss_kib']:.0f} KiB", flush=True)


def expire_regression(signum, frame):
    raise TimeoutError('repair regression hard deadline')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--report-dir', type=Path)
    args = parser.parse_args()
    report = dict(kind='goc-repair-resource-v1', seed=SEED,
                  command='python3 -B tools/verify_repair.py',
                  environment=environment(), rounds=[],
                  workload=dict(styles=list(CASES), workers=WORKERS_PER_ROUND,
                                packs_per_worker=PACKS_PER_WORKER,
                                warmup_rounds=1, formal_rounds=3,
                                damage_quantum=4096),
                  checks=[], measurements=[])
    exit_code = 0
    old_handler = signal.signal(signal.SIGALRM, expire_regression)
    signal.setitimer(signal.ITIMER_REAL, 1500)
    try:
        run_unit_suite(report)
        with tempfile.TemporaryDirectory(prefix='goc-repair-regression-') as name:
            workspace = Path(name)
            run_campaign(report, workspace)
            aggregate(report)
            run_near_limit(workspace, report)
            hostile_spot_checks(workspace, report)
        report['exit'] = 0
        print('REPAIR REGRESSION PASSED', flush=True)
    except Exception as exc:
        report['exit'] = 1
        report['error'] = traceback.format_exc()
        print(str(exc), file=sys.stderr)
        exit_code = 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
    data = json.dumps(report, ensure_ascii=False, allow_nan=False, sort_keys=True)
    if args.report_dir:
        args.report_dir.mkdir(parents=True, exist_ok=True)
        (args.report_dir / 'repair-report.json').write_text(data + '\n',
                                                             encoding='utf-8')
        (args.report_dir / 'repair-report.sha256').write_text(
            hashlib.sha256((data + '\n').encode()).hexdigest() + '\n')
    print(data, flush=True)
    return exit_code


if __name__ == '__main__':
    if sys.argv[1:2] == ['--worker']:
        worker_main(Path(sys.argv[2]), int(sys.argv[3]),
                    int(sys.argv[4]), int(sys.argv[5]))
    elif sys.argv[1:2] == ['--near-limit']:
        raise SystemExit(near_limit_main(Path(sys.argv[2])))
    else:
        raise SystemExit(main())
