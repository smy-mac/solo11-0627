#!/usr/bin/env python3
"""Offline capacity-regression controller for subpack distribution.

Two independent worker processes per round, each in its own working directory,
run the fixed deterministic sample's distribution and reception.  After one
warm-up round, three measured rounds report the maximum logical length of each
complete GOC1 file (transfer) and its full decoded GOR1 (decode) across the
measured rounds; the fixed caps are judged against those per-pack maxima.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import select
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable or os.readlink('/proc/self/exe')
COMMAND = ['python3', '-B', 'tools/verify_dispatch.py']
# Fixed scenario caps from the delivery specification.
SCENARIOS = [
    dict(name='four-compounds', ids=[20, 21, 30, 31], max_packs=2,
         transfer_cap=13000, decode_cap=28000),
    dict(name='zero-transform', ids=[40], max_packs=1,
         transfer_cap=4500, decode_cap=9500),
    dict(name='zero-transform-tight', ids=[40], max_packs=1,
         transfer_cap=4220, decode_cap=9500, expect_reject=True),
]


def _imports(root):
    sys.path.insert(0, str(root / 'tests'))
    sys.path.insert(0, str(root))
    import glyph_outline_container as goc
    from glyph_outline_container import cli, codec, dispatch, stream
    modules = [goc, cli, codec, dispatch, stream]
    if not all(Path(module.__file__).resolve().is_relative_to(root) for module in modules):
        raise RuntimeError('production module resolved outside source tree')
    return {module.__name__: module.__file__ for module in modules}


def worker_main(workdir, gate, ready):
    _imports(ROOT)
    sys.path.insert(0, str(ROOT / 'tests'))
    from glyph_outline_container import Limits, distribute, receive
    from regression_fixture import build_pack
    os.write(ready, b'R')
    os.close(ready)
    if not select.select([gate], [], [], 120)[0]:
        raise TimeoutError('start barrier')
    if os.read(gate, 1) != b'':
        raise RuntimeError('invalid barrier release')
    os.close(gate)
    workdir = Path(workdir)
    source = workdir / 'sample.goc'
    source.write_bytes(build_pack())
    results = []
    for scenario in SCENARIOS:
        out = workdir / scenario['name']
        out.mkdir()
        started = time.monotonic_ns()
        try:
            manifest = distribute(source, out, scenario['ids'], scenario['max_packs'],
                                  scenario['transfer_cap'], scenario['decode_cap'],
                                  limits=Limits(chunk=1024))
        except Exception as exc:
            if not scenario.get('expect_reject'):
                raise
            result = dict(name=scenario['name'], rejected=type(exc).__name__,
                          category=getattr(exc, 'category', None))
            results.append(result)
            continue
        if scenario.get('expect_reject'):
            raise RuntimeError(f"{scenario['name']} should have been rejected")
        packs = []
        for item in manifest['packs']:
            subpack = out / item['file']
            station = out / f"station-{item['index']}.gor"
            info = receive(subpack, station, item['ids'],
                           scenario['transfer_cap'], scenario['decode_cap'],
                           limits=Limits(chunk=1))
            assert info['transfer_bytes'] == subpack.stat().st_size
            assert info['decode_bytes'] == station.stat().st_size
            packs.append(dict(index=item['index'], ids=item['ids'],
                              transfer_bytes=subpack.stat().st_size,
                              decode_bytes=station.stat().st_size,
                              sha256=hashlib.sha256(subpack.read_bytes()).hexdigest()))
        results.append(dict(name=scenario['name'], rejected=False, packs=packs,
                            elapsed_ns=time.monotonic_ns() - started))
    print(json.dumps(dict(pid=os.getpid(), results=results)), flush=True)


def _kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def round_run(source, directory, hard_deadline, evidence):
    deadline = min(time.monotonic() + 120, hard_deadline)
    gate_read, gate_write = os.pipe()
    ready_read, ready_write = os.pipe()
    pending, statuses, processes = set(), {}, []
    report = dict(workers=processes)
    evidence.append(report)
    try:
        for worker in range(2):
            workdir = directory / f'worker-{worker}'
            workdir.mkdir()
            command = [PYTHON, '-B', str(source / 'tools' / 'verify_dispatch.py'),
                       '--worker', str(workdir), str(gate_read), str(ready_write)]
            info = dict(command=command, workdir=str(workdir))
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
                    os.chdir(source)
                    os.execv(PYTHON, command)
                except BaseException as exc:
                    os.write(2, f'{exc!r}\n'.encode())
                    os._exit(127)
            info['pid'] = pid
            pending.add(pid)
        os.close(ready_write)
        tickets = b''
        while len(tickets) != 2:
            if not select.select([ready_read], [], [], max(0, deadline - time.monotonic()))[0]:
                raise TimeoutError('worker ready deadline')
            part = os.read(ready_read, 2 - len(tickets))
            if not part:
                raise RuntimeError('worker stopped before start')
            tickets += part
        if tickets != b'RR':
            raise RuntimeError('invalid ready signal')
        start = time.monotonic_ns()
        os.close(gate_write)
        gate_write = None
        while pending:
            if time.monotonic() >= deadline:
                raise TimeoutError('round deadline')
            for pid in tuple(pending):
                done, status, usage = os.wait4(pid, os.WNOHANG)
                if done:
                    statuses[pid] = status, usage
                    pending.remove(pid)
                    if status != 0:
                        raise RuntimeError(f'worker {pid} failed')
            if pending:
                time.sleep(0.005)
    finally:
        for pid in pending:
            _kill(pid)
        for pid in pending:
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        for fd, name in ((gate_read, 'gate_read'), (gate_write, 'gate_write'),
                         (ready_read, 'ready_read'), (ready_write, 'ready_write')):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        for worker, info in enumerate(processes):
            if info.get('pid') in statuses:
                status, usage = statuses[info['pid']]
                info.update(exit=os.waitstatus_to_exitcode(status), ru_maxrss=usage.ru_maxrss)
            for suffix in ('stdout', 'stderr'):
                log = directory / f'worker-{worker}.{suffix}'
                info[suffix] = log.read_text(errors='replace') if log.exists() else ''
    unit = {'Linux': 1, 'Darwin': 1024}.get(platform.system())
    if unit is None:
        raise RuntimeError('unknown wait4 RSS unit')
    for info in processes:
        result = json.loads(info['stdout'])
        if result['pid'] != info['pid'] or len(result['results']) != len(SCENARIOS):
            raise RuntimeError('incomplete worker evidence')
        info['results'] = result['results']
        info['rss_kib'] = info['ru_maxrss'] / unit
    end = time.monotonic_ns()
    report.update(seconds=(end - start) / 1e9,
                  peak_rss=max(i['rss_kib'] for i in processes))
    return report


def check_round(source, directory):
    """Independent verification of every artifact produced in one round."""
    sys.path.insert(0, str(source / 'tests'))
    sys.path.insert(0, str(source))
    from oracle import open_pack
    from glyph_outline_container import glyph
    import io
    from regression_fixture import expected_outlines, parse_gor_points
    expected = expected_outlines()
    for worker in range(2):
        workdir = directory / f'worker-{worker}'
        for scenario in SCENARIOS:
            out = workdir / scenario['name']
            if scenario.get('expect_reject'):
                assert not (out / 'dispatch.json').exists(), scenario['name']
                continue
            manifest = json.loads((out / 'dispatch.json').read_text())
            assert len(manifest['packs']) <= scenario['max_packs']
            assigned = sorted(i for item in manifest['packs'] for i in item['ids'])
            assert assigned == sorted(scenario['ids'])
            for item in manifest['packs']:
                data = (out / item['file']).read_bytes()
                shapes = open_pack(data)  # independent full-pack parse
                assert shapes is not None
                gor = (out / f"station-{item['index']}.gor").read_bytes()
                assert item['transfer_bytes'] == len(data)
                assert item['decode_bytes'] == len(gor)
                assert len(data) <= scenario['transfer_cap']
                assert len(gor) <= scenario['decode_cap']
                for glyph_id in item['ids']:
                    sub_gor, _ = glyph(io.BytesIO(data), glyph_id)
                    got_id, points = parse_gor_points(sub_gor)
                    assert got_id == glyph_id and [points] == expected[glyph_id]


def environment():
    return dict(machine=platform.node(), architecture=platform.machine(),
                execution_platform=platform.platform(),
                python=platform.python_version(),
                cgroup={k: _observed('/sys/fs/cgroup/' + k)
                        for k in ('cpu.max', 'memory.max', 'pids.max')},
                cpus=os.cpu_count(),
                network_disabled=os.environ.get('CODEX_SANDBOX_NETWORK_DISABLED', 'unknown'))


def _observed(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return 'unknown'


def run_tests(source, deadline, report):
    result = dict(command=[PYTHON, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-v'])
    report['tests'] = result
    with subprocess.Popen(result['command'], cwd=source, start_new_session=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=max(0, deadline - time.monotonic()))
        except BaseException:
            os.killpg(proc.pid, signal.SIGKILL)
            stdout, stderr = proc.communicate()
            raise
        finally:
            result.update(stdout=stdout, stderr=stderr, exit=proc.returncode)
    if proc.returncode != 0:
        raise RuntimeError('unit tests failed')


def regression(report, deadline):
    report['entry_imports'] = _imports(ROOT)
    with tempfile.TemporaryDirectory(prefix='goc-dispatch-') as name:
        workspace = Path(name)
        source = workspace / 'source'
        for part in ('glyph_outline_container', 'tools', 'tests'):
            shutil.copytree(ROOT / part, source / part,
                            ignore=shutil.ignore_patterns('__pycache__'))
        for filename in ('README.md', 'FORMAT.md'):
            shutil.copyfile(ROOT / filename, source / filename)
        digest = hashlib.sha256()
        for file in sorted(p for p in source.rglob('*') if p.is_file()):
            digest.update(str(file.relative_to(source)).encode() + b'\0')
            digest.update(hashlib.sha256(file.read_bytes()).digest())
            if file.suffix == '.py':
                compile(file.read_bytes(), str(file), 'exec')
        report['source_sha256'] = digest.hexdigest()
        run_tests(source, deadline, report)
        for index in range(4):
            directory = workspace / f'round-{index}'
            directory.mkdir()
            item = round_run(source, directory, deadline, report['rounds'])
            check_round(source, directory)
            item.update(index=index, warmup=index == 0, oracle_passed=True)
            print(f"round {index}: peak {item['peak_rss']:.0f} KiB, "
                  f"{len(item['workers'])} workers", flush=True)
    timed = report['rounds'][1:]
    # Per-pack maxima across the three measured rounds and both workers.
    maxima = {}
    for rnd in timed:
        for worker in rnd['workers']:
            for result in worker['results']:
                if result.get('rejected'):
                    continue
                for pack in result['packs']:
                    key = (result['name'], pack['index'])
                    slot = maxima.setdefault(key, dict(transfer=0, decode=0, ids=pack['ids']))
                    slot['transfer'] = max(slot['transfer'], pack['transfer_bytes'])
                    slot['decode'] = max(slot['decode'], pack['decode_bytes'])
    report['per_pack_maxima'] = {
        f'{name}#{index}': value for (name, index), value in sorted(maxima.items())}
    verdicts = []
    for scenario in SCENARIOS:
        if scenario.get('expect_reject'):
            rejected = all(
                any(r['name'] == scenario['name'] and r.get('rejected')
                    for r in w['results'])
                for rnd in timed for w in rnd['workers'])
            verdicts.append(dict(name=scenario['name'], passed=rejected,
                                 detail='rejected in every measured worker'))
            continue
        ok = True
        detail = []
        for index in range(scenario['max_packs']):
            slot = maxima[(scenario['name'], index)]
            transfer_ok = slot['transfer'] <= scenario['transfer_cap']
            decode_ok = slot['decode'] <= scenario['decode_cap']
            ok &= transfer_ok and decode_ok
            detail.append(dict(pack=index, transfer_max=slot['transfer'],
                               transfer_cap=scenario['transfer_cap'],
                               decode_max=slot['decode'],
                               decode_cap=scenario['decode_cap'],
                               transfer_ok=transfer_ok, decode_ok=decode_ok))
        verdicts.append(dict(name=scenario['name'], passed=ok, packs=detail))
    report['checks'] = verdicts
    report['measurements'] = [
        dict(name='peak_rss_kib',
             value=max(rnd['peak_rss'] for rnd in timed), unit='KiB'),
        dict(name='round_seconds_median',
             value=statistics.median(rnd['seconds'] for rnd in timed), unit='s'),
    ]
    if not all(v['passed'] for v in verdicts):
        raise RuntimeError('capacity verdict failed')
    if not all(math.isfinite(m['value']) and m['value'] > 0 for m in report['measurements']):
        raise RuntimeError('invalid measurements')


def expire(signum, frame):
    raise TimeoutError('hard deadline')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--report-dir', type=Path)
    args = parser.parse_args()
    report = dict(kind='dispatch-capacity-regression-v1',
                  command=COMMAND + sys.argv[1:], environment=environment(),
                  rounds=[], checks=[], measurements=[],
                  workload=dict(scenarios=SCENARIOS, workers_per_round=2,
                                warmup=1, repetitions=3, randomness='none',
                                sample_points_per_simple=1024))
    exit_code = 0
    old = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, 600)
    try:
        regression(report, time.monotonic() + 600)
    except Exception as exc:
        import traceback
        report['error'] = traceback.format_exc()
        print(str(exc), file=sys.stderr)
        exit_code = 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    report['exit'] = exit_code
    data = json.dumps(report, ensure_ascii=False, allow_nan=False, sort_keys=True)
    if args.report_dir:
        args.report_dir.mkdir(parents=True, exist_ok=True)
        (args.report_dir / 'report.json').write_text(data + '\n', encoding='utf-8')
        (args.report_dir / 'report.sha256').write_text(
            hashlib.sha256((data + '\n').encode()).hexdigest() + '\n')
    print(data, flush=True)
    return exit_code


if __name__ == '__main__':
    if sys.argv[1:2] == ['--worker']:
        worker_main(Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]))
    else:
        raise SystemExit(main())
