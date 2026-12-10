#!/usr/bin/env python3
"""Seed-86271 GOCU capacity + handoff regression controller.

The workbench reserved 3072 bytes for the transfer update.  This runner reproduces
the mandated workload exactly:

* from the repository seed 86271 baseline load, each of two independent worker
  processes takes its own first 'random' coordinate sample
  (``verify_baseline.shape_fixture(worker, case=1)``) as the OLD pack;
* the NEW pack changes ID 3's first contour first point x by +1 and adds the
  empty simple glyph ID 4; everything else is unchanged;
* both versions are produced with the existing ``encode`` CLI and both pass
  existing ``verify``;
* the publisher entry ``make-update`` builds one GOCU per pair; its complete
  logical byte count (format overhead included) must be <= 3072;
* the same update file drives a real upgrade and rollback through the
  ``apply-update`` CLI at the same install location; byte equality with the
  publisher packs, full ``decode`` output and the independent ID-200 contour
  expectation are checked after each install;
* additionally the update is applied from unseekable stdin with one-byte reads.

One warmup round is followed by three measured rounds; each round runs two
independent worker processes with separate work directories.  The verdict is
the maximum logical update byte count over every measured update.  Runs in the
offline 2 CPU / 2048 MiB cgroup environment (recorded in the report).

Usage:
    python3 -B tools/verify_update.py [--report-dir DIR] [--work-dir DIR]
                                      [--max-bytes 3072] [--rounds 3] [--warmup 1]
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import resource
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable or os.readlink('/proc/self/exe')
SEED = 86271
FIRST_RANDOM_CASE = 1  # CASES = ('smooth','random','shared') * 2 -> first random is index 1
CAPACITY_LIMIT = 3072


def cgroup_value(name):
    try:
        return Path('/sys/fs/cgroup', name).read_text().strip()
    except OSError:
        return 'unknown'


def environment():
    return dict(machine=platform.node(), architecture=platform.machine(),
                platform=platform.platform(), python=platform.python_version(),
                cpu_count=os.cpu_count(), cgroup_cpu_max=cgroup_value('cpu.max'),
                cgroup_memory_max=cgroup_value('memory.max'),
                network_disabled=os.environ.get('CODEX_SANDBOX_NETWORK_DISABLED', 'unknown'))


def load_fixture_module():
    sys.path.insert(0, str(ROOT / 'tests'))
    sys.path.insert(0, str(ROOT))
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'goc_verify_baseline', ROOT / 'tools' / 'verify_baseline.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    import oracle  # noqa: F401  (kept on path for worker-side checks)
    return module, oracle


def worker_main(workdir: Path, worker: int):
    """Independent per-sample worker: build pair, publish, upgrade, rollback."""
    started = time.monotonic()
    vb, oracle = load_fixture_module()
    import copy

    env = dict(os.environ, PYTHONPATH=str(ROOT))
    cli = [PYTHON, '-B', '-m', 'glyph_outline_container']
    checks = []

    def check(name, condition, detail=''):
        checks.append(dict(name=name, passed=bool(condition), detail=str(detail)))
        if not condition:
            raise RuntimeError(f'check failed: {name} {detail}')

    def run(args, *, input_bytes=None, timeout=180):
        proc = subprocess.run(cli + [str(a) if isinstance(a, Path) else a for a in args],
                              input=input_bytes, capture_output=True, timeout=timeout,
                              cwd=str(ROOT), env=env)
        if proc.returncode != 0:
            raise RuntimeError(f'command failed ({proc.returncode}): {cli + args}\n'
                               f'stdout={proc.stdout.decode(errors="replace")}\n'
                               f'stderr={proc.stderr.decode(errors="replace")}')
        return proc

    workdir.mkdir(parents=True, exist_ok=True)
    old_shapes, _key = vb.shape_fixture(worker, FIRST_RANDOM_CASE)
    new_shapes = copy.deepcopy(old_shapes)
    x, y, flag = new_shapes[3][1][0][0]
    new_shapes[3][1][0][0] = (x + 1, y, flag)
    new_shapes[4] = (0, [])

    old_gor = workdir / 'old.gor'
    new_gor = workdir / 'new.gor'
    old_gor.write_bytes(oracle.raw(old_shapes))
    new_gor.write_bytes(oracle.raw(new_shapes))
    old_goc = workdir / 'old.goc'
    new_goc = workdir / 'new.goc'
    update = workdir / 'update.gocu'
    install = workdir / 'install.goc'

    run(['encode', old_gor, '--output', old_goc])
    run(['encode', new_gor, '--output', new_goc])
    run(['verify', old_goc])
    run(['verify', new_goc])

    published = run(['make-update', old_goc, new_goc, '--output', update])
    meta = json.loads(published.stdout)
    update_bytes = update.stat().st_size
    check('update_within_3072', update_bytes <= CAPACITY_LIMIT,
          f'{update_bytes} <= {CAPACITY_LIMIT}')
    check('make_update_reported_size', meta['update_bytes'] == update_bytes)

    # --- Upgrade with the delivered workstation entry (one-byte chunk reads).
    shutil.copyfile(old_goc, install)
    up = run(['apply-update', update, install, '--upgrade', '--chunk', '1'])
    up_meta = json.loads(up.stdout)
    check('upgrade_status', up_meta['status'] == 'applied', up_meta)
    check('upgrade_byte_identical', install.read_bytes() == new_goc.read_bytes())
    run(['verify', install])
    decoded_new = workdir / 'installed-new.gor'
    run(['decode', install, '--output', decoded_new])
    check('upgrade_decode_matches_new_gor', decoded_new.read_bytes() == new_gor.read_bytes())
    glyph_new = workdir / 'g200-new.gor'
    run(['glyph', install, '--id', '200', '--output', glyph_new])
    expect_new = oracle.raw({200: (0, oracle.expanded(new_shapes, 200))})
    check('upgrade_id200_oracle', glyph_new.read_bytes() == expect_new,
          hashlib.sha256(glyph_new.read_bytes()).hexdigest())

    # Duplicate upgrade is idempotent and must not become a rollback.
    again = run(['apply-update', update, install, '--upgrade'])
    again_meta = json.loads(again.stdout)
    check('duplicate_upgrade_already', again_meta['status'] == 'already', again_meta)
    check('duplicate_upgrade_keeps_new', install.read_bytes() == new_goc.read_bytes())

    # --- Rollback with the SAME update file at the SAME location.
    rb = run(['apply-update', update, install, '--rollback'])
    rb_meta = json.loads(rb.stdout)
    check('rollback_status', rb_meta['status'] == 'applied', rb_meta)
    check('rollback_byte_identical', install.read_bytes() == old_goc.read_bytes())
    decoded_old = workdir / 'restored-old.gor'
    run(['decode', install, '--output', decoded_old])
    check('rollback_decode_matches_old_gor', decoded_old.read_bytes() == old_gor.read_bytes())
    glyph_old = workdir / 'g200-old.gor'
    run(['glyph', install, '--id', '200', '--output', glyph_old])
    expect_old = oracle.raw({200: (0, oracle.expanded(old_shapes, 200))})
    check('rollback_id200_oracle', glyph_old.read_bytes() == expect_old,
          hashlib.sha256(glyph_old.read_bytes()).hexdigest())
    rb_again = run(['apply-update', update, install, '--rollback'])
    check('duplicate_rollback_already',
          json.loads(rb_again.stdout)['status'] == 'already')
    check('duplicate_rollback_keeps_old', install.read_bytes() == old_goc.read_bytes())

    # --- Same update over unseekable stdin with one-byte read requests.
    stdin_install = workdir / 'install-stdin.goc'
    shutil.copyfile(old_goc, stdin_install)
    si = run(['apply-update', '-', stdin_install, '--direction', 'upgrade',
              '--chunk', '1'], input_bytes=update.read_bytes())
    check('stdin_upgrade_status', json.loads(si.stdout)['status'] == 'applied')
    check('stdin_upgrade_byte_identical',
          stdin_install.read_bytes() == new_goc.read_bytes())

    record = dict(worker=worker, pid=os.getpid(), update_bytes=update_bytes,
                  update_sha256=hashlib.sha256(update.read_bytes()).hexdigest(),
                  make_update=meta, rss_kib=resource.getrusage(
                      resource.RUSAGE_SELF).ru_maxrss,
                  elapsed_seconds=round(time.monotonic() - started, 3),
                  checks=checks, checks_passed=all(c['passed'] for c in checks))
    print(json.dumps(record, sort_keys=True), flush=True)
    return 0 if record['checks_passed'] else 1


def run_round(controller_work: Path, round_index: int):
    round_dir = controller_work / f'round-{round_index}'
    round_dir.mkdir(parents=True, exist_ok=True)
    processes = []
    for worker in range(2):
        worker_dir = round_dir / f'worker-{worker}'
        worker_dir.mkdir(exist_ok=True)
        log = open(round_dir / f'worker-{worker}.stderr.log', 'wb')
        proc = subprocess.Popen(
            [PYTHON, '-B', str(ROOT / 'tools' / 'verify_update.py'),
             '--worker', str(worker_dir), str(worker)],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=log, text=True)
        processes.append((worker, proc, log))
    records = []
    try:
        for worker, proc, log in processes:
            stdout, _ = proc.communicate(timeout=600)
            log.close()
            if proc.returncode != 0:
                err = (round_dir / f'worker-{worker}.stderr.log').read_text(errors='replace')
                raise RuntimeError(f'worker {worker} exited {proc.returncode}\n{err}')
            lines = [line for line in stdout.strip().splitlines() if line.strip()]
            record = json.loads(lines[-1])
            if record['worker'] != worker:
                raise RuntimeError(f'worker record mismatch: {record["worker"]} != {worker}')
            records.append(record)
    finally:
        for _worker, proc, log in processes:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            log.close()
    return round_dir, records


def main(argv=None):
    parser = argparse.ArgumentParser(prog='verify_update')
    parser.add_argument('--report-dir', type=Path)
    parser.add_argument('--work-dir', type=Path)
    parser.add_argument('--max-bytes', type=int, default=CAPACITY_LIMIT)
    parser.add_argument('--warmup', type=int, default=1)
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--worker', nargs=2, metavar=('WORKDIR', 'WORKER'),
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.worker:
        workdir = Path(args.worker[0])
        worker = int(args.worker[1])
        try:
            return worker_main(workdir, worker)
        except Exception:
            traceback.print_exc()
            return 1

    work_dir = args.work_dir or Path(tempfile.mkdtemp(prefix='goc-update-cap-'))
    work_dir.mkdir(parents=True, exist_ok=True)
    report = dict(
        kind='goc-update-capacity-v1', seed=SEED,
        workload='two workers x first random case (shape_fixture(worker, case=1)); '
                 'ID3 first point x+1; add empty simple ID4; both via encode',
        command='python3 -B tools/verify_update.py',
        capacity_limit_bytes=args.max_bytes, warmup_rounds=args.warmup,
        measured_rounds=args.rounds, concurrency=2, environment=environment(),
        rounds=[], measured_update_bytes=[], handoff_pass=True)
    exit_code = 0
    try:
        for index in range(args.warmup + args.rounds):
            round_dir, records = run_round(work_dir, index)
            sizes = [r['update_bytes'] for r in records]
            warmup = index < args.warmup
            item = dict(index=index, warmup=warmup, round_dir=str(round_dir),
                        max_update_bytes=max(sizes),
                        workers=[{k: r[k] for k in ('worker', 'pid', 'update_bytes',
                                                      'update_sha256', 'rss_kib',
                                                      'elapsed_seconds', 'checks_passed')}
                                 for r in records],
                        checks=[c for r in records for c in r['checks']])
            report['rounds'].append(item)
            print(f'round {index}{" (warmup)" if warmup else " (measured)"}: '
                  f'update bytes per worker={sizes} max={max(sizes)}', flush=True)
            if not warmup:
                report['measured_update_bytes'].extend(sizes)
                if not all(r['checks_passed'] for r in records):
                    report['handoff_pass'] = False
                    exit_code = 1
        measured_max = max(report['measured_update_bytes'], default=0)
        report['measured_max_update_bytes'] = measured_max
        report['capacity_pass'] = measured_max <= args.max_bytes
        report['exit'] = exit_code
        if not report['capacity_pass']:
            exit_code = 1
    except Exception as exc:
        report['error'] = traceback.format_exc()
        print(str(exc), file=sys.stderr)
        exit_code = 1
    report['exit'] = exit_code
    data = json.dumps(report, ensure_ascii=False, allow_nan=False, sort_keys=True)
    if args.report_dir:
        args.report_dir.mkdir(parents=True, exist_ok=True)
        (args.report_dir / 'report.json').write_text(data + '\n', encoding='utf-8')
        (args.report_dir / 'report.sha256').write_text(
            hashlib.sha256((data + '\n').encode()).hexdigest() + '\n', encoding='utf-8')
    print(data, flush=True)
    print(f'VERDICT max_measured_update_bytes={report.get("measured_max_update_bytes")} '
          f'limit={args.max_bytes} capacity_pass={report.get("capacity_pass")} '
          f'handoff_pass={report["handoff_pass"]}', flush=True)
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
