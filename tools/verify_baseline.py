#!/usr/bin/env python3
"""Offline systems-baseline-v1 controller and directly reaped workers."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import random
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
SEED = 86271
CASES = ('smooth', 'random', 'shared') * 2
CHUNKS = (4093, 8191, 1021)
TEST_COMMAND = [PYTHON, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-v']
COMMAND = ['python3', '-B', 'tools/verify_baseline.py']


def imports(root):
    sys.path.insert(0, str(root / 'tests'))
    sys.path.insert(0, str(root))
    import glyph_outline_container as goc
    from glyph_outline_container import cli, codec, stream
    modules = [goc, cli, codec, stream]
    if not all(Path(module.__file__).resolve().is_relative_to(root) for module in modules):
        raise RuntimeError('production module resolved outside source tree')
    return {module.__name__: module.__file__ for module in modules}


def shape_fixture(worker, case):
    rng = random.Random(SEED + 1009 * worker + 97 * case)
    style = CASES[case]
    shapes = {}
    for index in range(48):
        contours = []
        for contour in range(4):
            x, y = rng.randint(-500, 500), rng.randint(-500, 500)
            line = []
            for point in range(32):
                if style == 'random':
                    x, y = rng.randrange(-2**28, 2**28), rng.randrange(-2**28, 2**28)
                    flag = rng.randrange(2)
                else:
                    x, y = x + 1, y + (point % 3 - 1)
                    flag = (index // 4) % 2
                line.append((x, y, flag))
            contours.append(line)
        shapes[index * 2 + 3] = (0, contours)
    for index in range(16):
        key = 200 + index * 3
        if style == 'shared' and index >= 4:
            children = [200 + (index - 4) * 3, 200 + (index - 3) * 3]
        else:
            children = [3 + 2 * ((index * 3 + j) % 48) for j in range(2)]
        shapes[key] = (1, [(child, (0, 1, -1, 0), index, j - 7)
                           for j, child in enumerate(children)])
    return shapes, key


def fixtures(directory):
    from oracle import raw
    cases = []
    for worker in range(2):
        for case, style in enumerate(CASES):
            shapes, _ = shape_fixture(worker, case)
            payload = raw(shapes)
            (directory / f'{worker}-{case}.raw').write_bytes(payload)
            cases.append(dict(worker=worker, case=case, style=style, bytes=len(payload),
                              chunk=CHUNKS[case % 3], sha256=hashlib.sha256(payload).hexdigest()))
    return cases


def worker_main(directory, worker, gate, ready):
    imports(ROOT)
    from glyph_outline_container import Limits
    from glyph_outline_container.cli import operate
    os.write(ready, b'R')
    os.close(ready)
    if not select.select([gate], [], [], 120)[0]:
        raise TimeoutError('start barrier')
    if os.read(gate, 1) != b'':
        raise RuntimeError('invalid barrier release')
    os.close(gate)
    results = []
    for index in range(len(CASES)):
        stem = directory / f'{worker}-{index}'
        limits = Limits(chunk=CHUNKS[index % 3])
        packed = operate('encode', stem.with_suffix('.raw'), stem.with_suffix('.goc'), limits=limits)
        decoded = operate('decode', stem.with_suffix('.goc'), stem.with_suffix('.decoded'), limits=limits)
        local = operate('glyph', stem.with_suffix('.goc'), stem.with_suffix('.glyph'), 245, limits=limits)
        completed = time.monotonic_ns()
        results.append(dict(encode=packed, decode=decoded, glyph=local))
    print(json.dumps(dict(pid=os.getpid(), completed_ns=completed, operations=results)), flush=True)


def check_outputs(directory, cases):
    from oracle import raw, open_pack, expanded
    for item in cases:
        worker, case, style = item['worker'], item['case'], item['style']
        stem = directory / f'{worker}-{case}'
        shapes, key = shape_fixture(worker, case)
        packed = stem.with_suffix('.goc').read_bytes()
        expected = raw(shapes)
        if (open_pack(packed) != shapes or stem.with_suffix('.decoded').read_bytes() != expected
                or stem.with_suffix('.glyph').read_bytes() != raw({key: (0, expanded(shapes, key))})):
            raise RuntimeError(f'oracle mismatch for {stem.name}')
        if style in ('smooth', 'shared') and len(packed) >= len(expected):
            raise RuntimeError(f'expected net compression for {stem.name}')


def kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def round_run(source, directory, hard_deadline, evidence):
    deadline = min(time.monotonic() + 120, hard_deadline)
    gate_read, gate_write = os.pipe()
    ready_read, ready_write = os.pipe()
    pending = set()
    statuses = {}
    processes = []
    report = dict(workers=processes)
    evidence.append(report)
    start = None
    try:
        for worker in range(2):
            command = [PYTHON, '-B', str(source / 'tools/verify_baseline.py'), '--worker',
                       str(directory), str(worker), str(gate_read), str(ready_write)]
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
                    os.chdir(source)
                    os.execv(PYTHON, command)
                except BaseException as exc:
                    os.write(2, f'{exc!r}\n'.encode())
                    os._exit(127)
            info['pid'] = pid
            pending.add(pid)
        os.close(ready_write)
        ready_write = None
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
            kill(pid)
        for pid in pending:
            _, status, usage = os.wait4(pid, 0)
            statuses[pid] = status, usage
        for fd in (gate_read, gate_write, ready_read, ready_write):
            if fd is not None:
                os.close(fd)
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
        if (result['pid'] != info['pid'] or len(result['operations']) != len(CASES)
                or info['ru_maxrss'] <= 0):
            raise RuntimeError('incomplete worker evidence')
        info.update(rss_kib=info['ru_maxrss'] / unit, completed_ns=result['completed_ns'])
    seconds = (max(w['completed_ns'] for w in processes) - start) / 1e9
    report.update(seconds=seconds, throughput=12 / seconds,
                  peak_rss=max(w['rss_kib'] for w in processes))
    return report


def observed(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return 'unknown'


def environment():
    return dict(machine=platform.node(), architecture=platform.machine(),
                execution_platform=platform.platform(), host_platform='unknown',
                python=platform.python_version(), image=os.environ.get('BASELINE_IMAGE', 'unknown'),
                image_id=os.environ.get('BASELINE_IMAGE_ID', 'unknown'),
                limits={k: observed('/sys/fs/cgroup/' + k)
                        for k in ('cpu.max', 'memory.max', 'pids.max')},
                network_disabled=os.environ.get('CODEX_SANDBOX_NETWORK_DISABLED', 'unknown'))


def run_tests(source, deadline, report):
    result = dict(command=TEST_COMMAND)
    report['tests'] = result
    with subprocess.Popen(TEST_COMMAND, cwd=source, start_new_session=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=max(0, deadline - time.monotonic()))
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = process.communicate()
            raise
        finally:
            result.update(stdout=stdout, stderr=stderr, exit=process.returncode)
    if process.returncode != 0:
        raise RuntimeError('unit tests failed')


def baseline(report, deadline):
    report['entry_imports'] = imports(ROOT)
    with tempfile.TemporaryDirectory(prefix='goc-baseline-') as name:
        workspace = Path(name)
        source = workspace / 'source'
        for part in ('glyph_outline_container', 'tools', 'tests'):
            shutil.copytree(ROOT / part, source / part,
                            ignore=shutil.ignore_patterns('__pycache__'))
        for filename in ('README.md', 'FORMAT.md'):
            shutil.copyfile(ROOT / filename, source / filename)
        digest = hashlib.sha256()
        for file in sorted(path for path in source.rglob('*') if path.is_file()):
            digest.update(str(file.relative_to(source)).encode() + b'\0')
            digest.update(hashlib.sha256(file.read_bytes()).digest())
            if file.suffix == '.py':
                compile(file.read_bytes(), str(file), 'exec')
        report['source_sha256'] = digest.hexdigest()
        run_tests(source, deadline, report)
        for index in range(4):
            directory = workspace / f'round-{index}'
            directory.mkdir()
            cases = fixtures(directory)
            if index == 0:
                report['workload']['inputs'] = cases
            elif cases != report['workload']['inputs']:
                raise RuntimeError('fixture repeat mismatch')
            item = round_run(source, directory, deadline, report['rounds'])
            check_outputs(directory, cases)
            item.update(index=index, warmup=index == 0, oracle_passed=True)
            print(f'round {index}: {item["throughput"]:.3f} packs/s, '
                  f'peak {item["peak_rss"]:.0f} KiB', flush=True)
    if time.monotonic() >= deadline:
        raise TimeoutError('baseline deadline')
    timed = report['rounds'][1:]
    report['measurements'] = [
        dict(name='throughput', value=statistics.median(r['throughput'] for r in timed), unit='packs/s'),
        dict(name='peak_rss', value=max(r['peak_rss'] for r in timed), unit='KiB'),
    ]
    if not all(math.isfinite(m['value']) and m['value'] > 0 for m in report['measurements']):
        raise RuntimeError('invalid measurements')
    report['checks'] = [dict(name=name, passed=True) for name in (
        'independent byte fixtures and outline oracle', 'two concurrent workers per round',
        'malformed streams, graph bounds, contention and session reset',
        'SIGKILL before publication, preserved output and successful restart for three writers')]


def expire_baseline(signum, frame):
    raise TimeoutError('baseline hard deadline')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--report-dir', type=Path)
    args = parser.parse_args()
    report = dict(kind='systems-baseline-v1', command=COMMAND + sys.argv[1:],
                  environment=environment(), rounds=[], checks=[], measurements=[],
                  rss_scope='max of six measured worker PID lifetime wait4 peaks, in KiB',
                  workload=dict(records=12, concurrency=2, warmup=1, repetitions=3, seed=SEED,
                                simple_glyphs=48, compound_glyphs=16, points_per_simple=128,
                                packs_per_worker=6))
    exit_code = 0
    old_handler = signal.signal(signal.SIGALRM, expire_baseline)
    signal.setitimer(signal.ITIMER_REAL, 600)
    try:
        baseline(report, time.monotonic() + 600)
    except Exception as exc:
        import traceback
        report['error'] = traceback.format_exc()
        print(str(exc), file=sys.stderr)
        exit_code = 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
    report['exit'] = exit_code
    data = json.dumps(report, ensure_ascii=False, allow_nan=False, sort_keys=True)
    if args.report_dir:
        args.report_dir.mkdir(parents=True, exist_ok=True)
        (args.report_dir / 'report.json').write_text(data + '\n', encoding='utf-8')
        (args.report_dir / 'report.sha256').write_text(hashlib.sha256((data + '\n').encode()).hexdigest() + '\n')
    print(data, flush=True)
    return exit_code


if __name__ == '__main__':
    if sys.argv[1:2] == ['--worker']:
        worker_main(Path(sys.argv[2]), *map(int, sys.argv[3:]))
    else:
        raise SystemExit(main())
