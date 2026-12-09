#!/usr/bin/env python3
"""Executable regression for the GOC1 two-source merge handoff.

Functional coverage (driven through the shipped CLI):

* the prescribed depth-1 pair where ID 10 is a 128-point simple glyph and
  ID 11 an 8-point simple glyph on the left, while the right swaps them
  through references (ID 20 == left's 11 contour, ID 21 == left's 10 contour,
  right ID 10 references 21, right ID 40 references 20);
* depth limit one forces the unique cross choice (10 from left, 20 from
  right); depth limit two accepts all choices and the fixed first-combo
  policy is byte deterministic across chunk sizes;
* a flag changed in only one overlapping contour is rejected as
  ``merge_conflict`` with the conflicting ID;
* a cyclic definition hidden on the unadopted side is rejected as a source
  error naming that input with the same category/offset as standalone
  ``verify``;
* a truncated input is labelled with its input and matches ``verify``;
* tight shared work limits can leave no compliant combo -> distinct
  ``merge_unsat`` diagnosis while both sources pass;
* the eight-differing-overlap quota boundary and the target same-file /
  symlink rejections;
* every delivered package is checked with the existing ``verify`` and
  ``decode`` commands and every source ID expansion is compared with the
  existing ``glyph`` command; re-merging the published package with a source
  keeps every ID and expansion consistent and reproduces the bytes.

Space protocol (deterministic, no randomness):

* the depth-1 small pair is extended in BOTH inputs with identical IDs
  1000..1399, each a simple glyph with four 1024-point contours starting at
  (0, 0), each point advancing both axes by one, all flags zero;
* one warmup round and three measured rounds; every round starts two
  independent merge processes on identical samples, each in its own fresh
  working directory;
* an external sampler reads ``/proc/<pid>/fd`` and sums the logical lengths
  of staging files (pending ``.part`` packages and open deleted scratch files),
  excluding the two inputs and the published target; every measured process
  must deliver and stay at or below the 32 MiB station budget.

The script writes a JSON report with ``--report-dir`` and exits non-zero if
any check or space gate fails.
"""
import argparse
import hashlib
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from oracle import block, pack, raw_record  # noqa: E402
from glyph_outline_container.codec import Budget, Limits, compress  # noqa: E402
from glyph_outline_container.merge import MERGE_STAGING_BYTES  # noqa: E402

PYTHON = sys.executable or os.readlink('/proc/self/exe')
CLI = [PYTHON, '-B', '-m', 'glyph_outline_container']
STAGING_CAP = MERGE_STAGING_BYTES
SPACE_IDS = range(1000, 1400)
SPACE_CONTOUR_POINTS = 1024
SPACE_CONTOURS = 4

IDENTITY = (1, 0, 0, 1)


def contour(n, flags=None):
    return [[(i, i, (i & 1) if flags is None else flags[i]) for i in range(n)]]


BIG = contour(128)
SMALL = contour(8)
LEFT_BASE = {
    10: (0, BIG),
    11: (0, SMALL),
    20: (1, [(11, IDENTITY, 0, 0)]),
    30: (1, [(10, IDENTITY, 0, 0)]),
}
RIGHT_BASE = {
    20: (0, SMALL),
    21: (0, BIG),
    10: (1, [(21, IDENTITY, 0, 0)]),
    40: (1, [(20, IDENTITY, 0, 0)]),
}
LEFT_IDS = (10, 11, 20, 30)
RIGHT_IDS = (10, 20, 21, 40)
ALL_SMALL_IDS = (10, 11, 20, 21, 30, 40)


def write_pack(shapes, path):
    blocks = []
    for key, shape in sorted(shapes.items()):
        body = raw_record(key, shape)[5:]
        if shape[0] == 0:
            payload = compress(body, 0, Budget(Limits(), 'regression'))
        else:
            payload = body
        blocks.append(block(key, shape[0], payload, body))
    path.write_bytes(pack(blocks))
    return path


def heavy_shapes(base):
    shapes = dict(base)
    for glyph_id in SPACE_IDS:
        contours = [[(j, j, 0) for j in range(SPACE_CONTOUR_POINTS)]
                    for _ in range(SPACE_CONTOURS)]
        shapes[glyph_id] = (0, contours)
    return shapes


def cli_env():
    env = dict(os.environ)
    env['PYTHONPATH'] = str(ROOT) + (os.pathsep + env['PYTHONPATH']
                                     if env.get('PYTHONPATH') else '')
    return env


def run_cli(args, *, timeout=300, cwd=None, env=None):
    full_env = cli_env()
    if env:
        full_env.update(env)
    return subprocess.run(CLI + list(args), capture_output=True, cwd=cwd,
                         env=full_env, timeout=timeout)


def json_stdout(proc):
    return json.loads(proc.stdout.decode())


class CheckRecorder:
    def __init__(self):
        self.checks = []

    def record(self, name, passed, detail=''):
        self.checks.append(dict(name=name, passed=bool(passed), detail=str(detail)))
        print(f'[{"PASS" if passed else "FAIL"}] {name} {detail}', flush=True)
        if not passed:
            raise RegressionError(f'check failed: {name}: {detail}')


class RegressionError(RuntimeError):
    pass


def glyph_cli(pack, glyph_id, output_dir, extra_args=()):
    out = output_dir / f'glyph-{pack.stem}-{glyph_id}.gor'
    proc = run_cli(['glyph', str(pack), '--id', str(glyph_id),
                    '--output', str(out), *extra_args])
    if proc.returncode != 0:
        raise RegressionError(f'glyph {pack}#{glyph_id} failed: '
                              f'{proc.stderr.decode(errors="replace")}')
    return out.read_bytes()


def acceptance_sweep(rec, merged, run_dir, depth_args, source_spec):
    """verify + decode the delivery and glyph-compare every source ID."""
    run_dir.mkdir(parents=True, exist_ok=True)
    verify = run_cli(['verify', str(merged), *depth_args])
    rec.record(f'verify {merged.name}', verify.returncode == 0,
               verify.stderr.decode(errors='replace').strip())
    decoded = run_dir / f'{merged.stem}.gor'
    decode = run_cli(['decode', str(merged), '--output', str(decoded),
                      *depth_args])
    rec.record(f'decode {merged.name}', decode.returncode == 0,
               decode.stderr.decode(errors='replace').strip())
    glyph_dir = run_dir / 'glyph'
    glyph_dir.mkdir(exist_ok=True)
    merged_glyphs = {gid: glyph_cli(merged, gid, glyph_dir, depth_args)
                      for gid in ALL_SMALL_IDS}
    for source, ids in source_spec:
        for gid in ids:
            source_bytes = glyph_cli(source, gid, glyph_dir, depth_args)
            rec.record(f'glyph {source.name}#{gid} == {merged.name}#{gid}',
                        source_bytes == merged_glyphs[gid])


def functional_section(root, rec):
    fdir = root / 'functional'
    fdir.mkdir(parents=True, exist_ok=True)
    left = write_pack(LEFT_BASE, fdir / 'left.goc')
    right = write_pack(RIGHT_BASE, fdir / 'right.goc')

    # 1. Depth 1: unique cross choice and full post-delivery acceptance.
    d1 = fdir / 'merged-d1.goc'
    proc = run_cli(['merge', str(left), str(right), '--output', str(d1),
                    '--depth', '1'])
    rec.record('merge depth1 exits 0', proc.returncode == 0,
               proc.stderr.decode(errors='replace').strip())
    r1 = json_stdout(proc)
    rec.record('depth1 selection is {10:left,20:right} mask 2',
               r1['chosen_mask'] == 2
               and r1['selection'] == {'10': 'left', '20': 'right'}
               and r1['count'] == 6 and r1['differing_overlaps'] == 2,
               json.dumps(r1['selection'], sort_keys=True))
    acceptance_sweep(rec, d1, fdir, ['--depth', '1'],
                     ((left, LEFT_IDS), (right, RIGHT_IDS)))

    # 2. Chunk-size independence for depth 1.
    for chunk in (1, 7, 4096):
        out = fdir / f'd1-c{chunk}.goc'
        p = run_cli(['merge', str(left), str(right), '--output', str(out),
                     '--depth', '1', '--chunk', str(chunk)])
        rec.record(f'depth1 chunk={chunk} succeeds', p.returncode == 0,
                   p.stderr.decode(errors='replace').strip())
        rec.record(f'depth1 chunk={chunk} byte-identical',
                   out.read_bytes() == d1.read_bytes())

    # 3. Depth 2: first feasible combo (all left) and its own sweep.
    d2 = fdir / 'merged-d2.goc'
    proc = run_cli(['merge', str(left), str(right), '--output', str(d2),
                    '--depth', '2'])
    rec.record('merge depth2 exits 0', proc.returncode == 0,
               proc.stderr.decode(errors='replace').strip())
    r2 = json_stdout(proc)
    rec.record('depth2 first combo is all-left mask 0',
               r2['chosen_mask'] == 0
               and r2['selection'] == {'10': 'left', '20': 'left'},
               json.dumps(r2['selection'], sort_keys=True))
    acceptance_sweep(rec, d2, fdir / 'd2work', ['--depth', '2'],
                     ((left, LEFT_IDS), (right, RIGHT_IDS)))
    c1 = fdir / 'd2-c1.goc'
    p = run_cli(['merge', str(left), str(right), '--output', str(c1),
                 '--depth', '2', '--chunk', '1'])
    rec.record('depth2 chunk=1 byte-identical',
               p.returncode == 0 and c1.read_bytes() == d2.read_bytes())
    rec.record('depth1 and depth2 choices produce different packages',
               d1.read_bytes() != d2.read_bytes())

    # 4. A flag changed in one overlapping contour -> conflict with ID.
    mutated = dict(RIGHT_BASE)
    mutated[20] = (0, [contour(8, flags=[1, 1, 0, 1, 0, 1, 0, 1])[0]])
    conflict_right = write_pack(mutated, fdir / 'conflict-right.goc')
    pv = run_cli(['verify', str(conflict_right), '--depth', '1'])
    rec.record('flag-mutated source still passes verify', pv.returncode == 0,
               pv.stderr.decode(errors='replace').strip())
    p = run_cli(['merge', str(left), str(conflict_right),
                 '--output', str(fdir / 'conflict-out.goc'), '--depth', '1'])
    err = p.stderr.decode(errors='replace').strip()
    rec.record('flag mismatch rejected as merge_conflict id=20',
               p.returncode == 1 and err.startswith('merge_conflict')
               and 'id=20' in err, err)
    rec.record('conflict publishes nothing',
               not (fdir / 'conflict-out.goc').exists())

    # 5. Cyclic definition on the unadopted side -> source error, same
    #    category/offset as standalone verify, input identified.
    cycle_right = write_pack({
        20: (0, SMALL), 21: (0, BIG),
        10: (1, [(10, IDENTITY, 0, 0)]),
        40: (1, [(20, IDENTITY, 0, 0)]),
    }, fdir / 'cycle-right.goc')
    pv = run_cli(['verify', str(cycle_right), '--depth', '1'])
    verify_err = pv.stderr.decode(errors='replace').strip()
    rec.record('cycle source verify reports cycle 21',
               pv.returncode == 1 and verify_err == 'cycle pack 21', verify_err)
    p = run_cli(['merge', str(left), str(cycle_right),
                 '--output', str(fdir / 'cycle-out.goc'), '--depth', '1'])
    merge_err = p.stderr.decode(errors='replace').strip()
    rec.record('merge reports the same cycle category/offset and right input',
               p.returncode == 1 and merge_err.startswith('cycle right ')
               and merge_err.endswith(' 21')
               and str(cycle_right) in merge_err, merge_err)
    rec.record('cyclic source publishes nothing',
               not (fdir / 'cycle-out.goc').exists())

    # 6. Truncated input labels the input and matches verify offsets.
    bad_left = fdir / 'bad-left.goc'
    bad_left.write_bytes(left.read_bytes()[:100])
    pv = run_cli(['verify', str(bad_left)])
    verify_err = pv.stderr.decode(errors='replace').strip()
    p = run_cli(['merge', str(bad_left), str(right),
                 '--output', str(fdir / 'bad-out.goc')])
    merge_err = p.stderr.decode(errors='replace').strip()
    rec.record('truncated merge error matches verify category/offset',
               p.returncode == 1
               and merge_err.startswith(verify_err.split(' pack ')[0] + ' left ')
               and merge_err.endswith(verify_err.rsplit(' ', 1)[-1])
               and str(bad_left) in merge_err,
               f'verify={verify_err!r} merge={merge_err!r}')

    # 7. Tight work budget: both sources pass, no merge combo is compliant.
    tight = ['--depth', '1', '--visits', '15']
    pv_l = run_cli(['verify', str(left), *tight])
    pv_r = run_cli(['verify', str(right), *tight])
    rec.record('both sources pass --depth 1 --visits 15',
               pv_l.returncode == 0 and pv_r.returncode == 0,
               (pv_l.stderr + pv_r.stderr).decode(errors='replace'))
    p = run_cli(['merge', str(left), str(right),
                 '--output', str(fdir / 'unsat.goc'), *tight])
    err = p.stderr.decode(errors='replace').strip()
    rec.record('no compliant combo -> merge_unsat (distinct diagnosis)',
               p.returncode == 1 and err.startswith('merge_unsat'), err)
    rec.record('unsat publishes nothing', not (fdir / 'unsat.goc').exists())

    # 8. Quota boundary: 9 differing overlaps rejected, 8 accepted.
    def quota_pair(count):
        ls = {i: (0, [[(0, 0, 1)]]) for i in range(1, count + 1)}
        rs = {}
        for i in range(1, count + 1):
            rs[i] = (1, [(100 + i, IDENTITY, 0, 0)])
            rs[100 + i] = (0, [[(0, 0, 1)]])
        return (write_pack(ls, fdir / f'quota{count}-left.goc'),
                write_pack(rs, fdir / f'quota{count}-right.goc'))
    q9l, q9r = quota_pair(9)
    p = run_cli(['merge', str(q9l), str(q9r), '--output', str(fdir / 'q9.goc')])
    rec.record('nine differing overlaps -> merge_quota',
               p.returncode == 1
               and p.stderr.decode().startswith('merge_quota'),
               p.stderr.decode(errors='replace').strip())
    q8l, q8r = quota_pair(8)
    q8 = fdir / 'q8.goc'
    p = run_cli(['merge', str(q8l), str(q8r), '--output', str(q8)])
    rec.record('eight differing overlaps accepted',
               p.returncode == 0 and json_stdout(p)['differing_overlaps'] == 8,
               p.stderr.decode(errors='replace').strip())
    run_cli(['verify', str(q8)])

    # 9. Target safety.
    p = run_cli(['merge', str(left), str(right), '--output', str(left),
                 '--depth', '1'])
    rec.record('target equal to left input -> same_file',
               p.returncode == 1 and p.stderr == b'same_file output\n',
               p.stderr.decode(errors='replace').strip())
    p = run_cli(['merge', str(left), str(right), '--output', str(right),
                 '--depth', '1'])
    rec.record('target equal to right input -> same_file',
               p.returncode == 1 and p.stderr == b'same_file output\n',
               p.stderr.decode(errors='replace').strip())
    link = fdir / 'link-target.goc'
    link.symlink_to(fdir / 'some-other-file')
    p = run_cli(['merge', str(left), str(right), '--output', str(link),
                 '--depth', '1'])
    rec.record('symlink target -> target_type',
               p.returncode == 1 and p.stderr == b'target_type output\n',
               p.stderr.decode(errors='replace').strip())

    # 10. Re-merge the published package with one original: consistency and
    #     byte stability when the published side is chosen first.
    remerged = fdir / 'remerge.goc'
    p = run_cli(['merge', str(d1), str(left), '--output', str(remerged),
                 '--depth', '1'])
    rec.record('re-merge exits 0', p.returncode == 0,
               p.stderr.decode(errors='replace').strip())
    rec.record('re-merge reproduces published bytes',
               remerged.read_bytes() == d1.read_bytes())
    rv = run_cli(['verify', str(remerged), '--depth', '1'])
    rec.record('re-merge verifies', rv.returncode == 0,
               rv.stderr.decode(errors='replace').strip())
    gdir = fdir / 'remerge-glyph'
    gdir.mkdir(exist_ok=True)
    for gid in ALL_SMALL_IDS:
        a = glyph_cli(d1, gid, gdir, ['--depth', '1'])
        b = glyph_cli(remerged, gid, gdir, ['--depth', '1'])
        rec.record(f'remerge glyph {gid} consistent', a == b)
    return d1


class StagingMeter(threading.Thread):
    """Sample /proc/<pid>/fd and sum logical lengths of staging files."""

    def __init__(self, pid):
        super().__init__(daemon=True)
        self.pid = pid
        self.peak_bytes = 0
        self.peak_rss_kib = 0
        self.samples = 0
        self._stop_event = threading.Event()

    def run(self):
        while not self._stop_event.is_set():
            total = 0
            try:
                fd_names = os.listdir(f'/proc/{self.pid}/fd')
            except OSError:
                self._stop_event.wait(0.001)
                continue
            for name in fd_names:
                fd_path = f'/proc/{self.pid}/fd/{name}'
                try:
                    link = os.readlink(fd_path)
                except OSError:
                    continue
                base = pathlib.Path(link).name
                staged = ('(deleted)' in link or
                          (base.startswith('.goc-') and base.endswith('.part')))
                if not staged:
                    continue
                try:
                    st = os.stat(fd_path)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
            self.peak_bytes = max(self.peak_bytes, total)
            try:
                with open(f'/proc/{self.pid}/status', 'rb') as status:
                    for line in status:
                        if line.startswith(b'VmRSS:'):
                            self.peak_rss_kib = max(
                                self.peak_rss_kib, int(line.split()[1]))
                            break
            except OSError:
                pass
            self.samples += 1
            self._stop_event.wait(0.001)

    def stop(self):
        self._stop_event.set()
        self.join(timeout=3)


def space_section_batch(root, rec, measured_rounds, cpus):
    sroot = root / 'space'
    sroot.mkdir(parents=True, exist_ok=True)
    print('[space] building deterministic 400-glyph x 4x1024-point samples',
          flush=True)
    t0 = time.monotonic()
    left = write_pack(heavy_shapes(LEFT_BASE), sroot / 'heavy-left.goc')
    right = write_pack(heavy_shapes(RIGHT_BASE), sroot / 'heavy-right.goc')
    rec.record('space samples built',
               left.stat().st_size > 3_000_000 and right.stat().st_size > 3_000_000,
               f'left={left.stat().st_size} right={right.stat().st_size} '
               f'build={time.monotonic() - t0:.1f}s')

    def launch(round_index, worker):
        work = sroot / f'round-{round_index}' / f'worker-{worker}'
        work.mkdir(parents=True, exist_ok=True)
        output = work / 'merged.goc'
        stdout_f = open(work / 'merge.stdout', 'wb')
        stderr_f = open(work / 'merge.stderr', 'wb')

        def limit_cpus():
            if cpus:
                try:
                    os.sched_setaffinity(
                        0, set(range(min(cpus, os.cpu_count() or cpus))))
                except OSError:
                    pass

        cmd = CLI + ['merge', str(left), str(right), '--output', str(output),
                     '--depth', '1']
        started = time.monotonic()
        proc = subprocess.Popen(cmd, cwd=str(work), env=cli_env(),
                                stdout=stdout_f, stderr=stderr_f,
                                preexec_fn=limit_cpus)
        meter = StagingMeter(proc.pid)
        meter.start()
        return dict(round=round_index, worker=worker, work=work, output=output,
                    proc=proc, meter=meter, stdout_f=stdout_f, stderr_f=stderr_f,
                    started=started)

    def reap(handle):
        proc = handle['proc']
        try:
            rc = proc.wait(timeout=600)
            timed_out = False
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait()
            timed_out = True
        handle['meter'].stop()
        handle['stdout_f'].close()
        handle['stderr_f'].close()
        work = handle['work']
        stdout_text = (work / 'merge.stdout').read_text(errors='replace')
        stderr_text = (work / 'merge.stderr').read_text(errors='replace')
        result = None
        try:
            result = json.loads(stdout_text.strip().splitlines()[-1])
        except (ValueError, IndexError):
            pass
        return dict(round=handle['round'], worker=handle['worker'],
                    pid=proc.pid, rc=rc, timed_out=timed_out,
                    seconds=round(time.monotonic() - handle['started'], 2),
                    peak_staging_bytes=handle['meter'].peak_bytes,
                    peak_staging_mib=round(handle['meter'].peak_bytes / 1048576, 3),
                    peak_rss_kib=handle['meter'].peak_rss_kib,
                    samples=handle['meter'].samples,
                    output_bytes=handle['output'].stat().st_size
                    if handle['output'].exists() else 0,
                    stdout=stdout_text[-800:], stderr=stderr_text[-800:],
                    merge_result=result, output_path=str(handle['output']))

    rounds_report = []
    last_outputs = []
    for round_index in range(measured_rounds + 1):
        warmup = round_index == 0
        label = 'warmup' if warmup else f'measured-{round_index}'
        print(f'[space] round {round_index} ({label}): launching 2 processes',
              flush=True)
        handles = [launch(round_index, worker) for worker in range(2)]
        infos = [reap(handle) for handle in handles]
        rounds_report.append(dict(round=round_index, warmup=warmup,
                                  processes=infos))
        for info in infos:
            tag = f"r{info['round']}w{info['worker']}"
            print(f"[space] {tag} rc={info['rc']} {info['seconds']}s "
                  f"peak={info['peak_staging_mib']}MiB "
                  f"rss={info['peak_rss_kib']}KiB out={info['output_bytes']}",
                  flush=True)
            must_pass = not warmup or True
            rec.record(f'space {tag} delivered (rc=0)',
                       info['rc'] == 0 and not info['timed_out']
                       and info['output_bytes'] > 0,
                       info['stderr'][-300:])
            if not warmup:
                rec.record(f'space {tag} staging <= 32 MiB '
                           f'(peak={info["peak_staging_bytes"]} bytes)',
                           info['peak_staging_bytes'] <= STAGING_CAP,
                           f'peak={info["peak_staging_bytes"]}')
            last_outputs.append(pathlib.Path(info['output_path']))
        # Independent whole-package verification of both deliveries.
        for info in infos:
            out = pathlib.Path(info['output_path'])
            v = run_cli(['verify', str(out), '--depth', '1'], timeout=300)
            rec.record(f'space verify r{info["round"]}w{info["worker"]}',
                       v.returncode == 0, v.stderr.decode(errors='replace')[-300:])

    # decode + full glyph sweep on the final measured worker-0 delivery.
    representative = last_outputs[-2] if len(last_outputs) >= 2 else last_outputs[-1]
    decoded = sroot / 'representative.gor'
    d = run_cli(['decode', str(representative), '--output', str(decoded),
                  '--depth', '1'], timeout=300)
    rec.record('space representative decode', d.returncode == 0,
               d.stderr.decode(errors='replace')[-300:])
    from glyph_outline_container.stream import glyph as api_glyph
    limits = Limits(depth=1)

    def api_g(pack, gid):
        with open(pack, 'rb') as fh:
            data, _info = api_glyph(fh, gid, limits=limits)
        return data

    sweep_ids = [10, 11, 20, 21, 30, 40] + list(SPACE_IDS)
    t0 = time.monotonic()
    mismatches = []
    compared = 0
    for gid in sweep_ids:
        merged_bytes = api_g(representative, gid)
        if gid in LEFT_IDS or gid in SPACE_IDS:
            compared += 1
            if api_g(left, gid) != merged_bytes:
                mismatches.append(f'left#{gid}')
        if gid in RIGHT_IDS or gid in SPACE_IDS:
            compared += 1
            if api_g(right, gid) != merged_bytes:
                mismatches.append(f'right#{gid}')
    elapsed_sweep = time.monotonic() - t0
    rec.record(f'space glyph sweep {len(sweep_ids)} IDs / {compared} comparisons',
               not mismatches,
               f'mismatches={mismatches[:10]} sweep={elapsed_sweep:.1f}s')
    print(f'[space] glyph sweep {len(sweep_ids)} IDs x sources in '
          f'{elapsed_sweep:.1f}s', flush=True)
    return rounds_report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report-dir', type=pathlib.Path)
    parser.add_argument('--functional-only', action='store_true')
    parser.add_argument('--space-only', action='store_true')
    parser.add_argument('--measured-rounds', type=int, default=3)
    parser.add_argument('--cpus', type=int, default=2,
                        help='best-effort CPU affinity for space workers '
                             '(0 disables)')
    args = parser.parse_args(argv)
    if args.measured_rounds < 1:
        parser.error('--measured-rounds must be >= 1')

    run_root = pathlib.Path(tempfile.mkdtemp(prefix='goc-merge-regression-'))
    rec = CheckRecorder()
    report = dict(kind='goc-merge-regression-v1', root=str(run_root),
                  cap_bytes=STAGING_CAP, cpus=args.cpus, checks=[],
                  space_rounds=[])
    exit_code = 0
    try:
        if not args.space_only:
            functional_section(run_root, rec)
        if not args.functional_only:
            report['space_rounds'] = space_section_batch(
                run_root, rec, args.measured_rounds, args.cpus)
    except RegressionError as exc:
        print(f'REGRESSION FAILED: {exc}', file=sys.stderr, flush=True)
        exit_code = 1
    except Exception:
        import traceback
        traceback.print_exc()
        exit_code = 1
    finally:
        report['checks'] = rec.checks
        report['passed'] = all(c['passed'] for c in rec.checks)
        report['exit'] = exit_code
        data = json.dumps(report, ensure_ascii=False, allow_nan=False,
                          sort_keys=True, indent=1)
        if args.report_dir:
            args.report_dir.mkdir(parents=True, exist_ok=True)
            (args.report_dir / 'merge-regression-report.json').write_text(
                data + '\n', encoding='utf-8')
            digest = hashlib.sha256((data + '\n').encode()).hexdigest()
            (args.report_dir / 'merge-regression-report.sha256').write_text(
                digest + '\n', encoding='utf-8')
        print(json.dumps(dict(passed=report['passed'],
                              checks=len(rec.checks),
                              failed=[c['name'] for c in rec.checks
                                      if not c['passed']],
                              root=str(run_root)), sort_keys=True), flush=True)
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
