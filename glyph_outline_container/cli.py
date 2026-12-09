"""CLI and durable publication shared by the benchmark worker."""
import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import select
import stat
import sys
import time
import unicodedata
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .codec import Budget, CodecError, Limits
from .stream import Decoder, Encoder, glyph, write_all


def remaining(deadline, role):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise CodecError('deadline', role)
    return seconds


def chunks(stream, limits, deadline, role, stdin=False):
    while True:
        remaining(deadline, role)
        if stdin:
            fd = stream.fileno()
            if not select.select([fd], [], [], remaining(deadline, role))[0]:
                raise CodecError('deadline', role)
            data = os.read(fd, limits.chunk)
        else:
            data = stream.read(limits.chunk)
        if data is None:
            raise CodecError('read_progress', role)
        if not data:
            break
        yield data


def run_session(cls, source, limits, deadline, *, writer=None, stdin=False,
                scratch_reserve=0):
    role = 'pack' if cls is Decoder else 'raw'
    with ExitStack() as cleanup:
        session = cls(writer, limits=limits, deadline=deadline,
                      scratch_reserve=scratch_reserve, private_output=writer is not None)
        cleanup.callback(session.close)
        try:
            for block in chunks(source, limits, deadline, role, stdin):
                session.feed(block)
        except OSError as exc:
            raise CodecError('io', role) from exc
        return session.finish()


def identity(info):
    return info.st_dev, info.st_ino


def safe_artifact(info):
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and info.st_nlink == 1 and info.st_mode & 0o777 == 0o600)


def check_target(directory, name, source_info):
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise CodecError('target_type', 'output')
    if identity(info) == identity(source_info):
        raise CodecError('same_file', 'output')


@contextmanager
def publication(path, source_info, deadline, barrier):
    target = Path(path)
    name = target.name
    lock_key = unicodedata.normalize('NFD', name).casefold() if sys.platform == 'darwin' else name
    if re.fullmatch(r'\.goc-[0-9a-f]{64}\.(lock|part)', lock_key):
        raise CodecError('target_reserved', 'output')
    key = hashlib.sha256(os.fsencode(lock_key)).hexdigest()
    lock_name, part = f'.goc-{key}.lock', f'.goc-{key}.part'
    with ExitStack() as cleanup:
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        cleanup.callback(os.close, directory)
        lock = os.open(lock_name, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                       0o600, dir_fd=directory)
        cleanup.callback(os.close, lock)
        if not safe_artifact(os.fstat(lock)):
            raise CodecError('lock_type', 'output')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise CodecError('busy', 'output') from exc
            raise
        check_target(directory, name, source_info)
        try:
            stale = os.stat(part, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not safe_artifact(stale):
                raise CodecError('scratch_type', 'output')
            os.unlink(part, dir_fd=directory)
        fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        committed = False
        try:
            with os.fdopen(fd, 'w+b', buffering=0) as output:
                yield output
                remaining(deadline, 'output')
                os.fsync(output.fileno())
                if barrier is not None:
                    barrier(deadline)
                remaining(deadline, 'output')
                check_target(directory, name, source_info)
                os.replace(part, name, src_dir_fd=directory, dst_dir_fd=directory)
                committed = True
                try:
                    os.fsync(directory)
                except OSError as exc:
                    raise CodecError('commit_uncertain', 'output') from exc
        finally:
            if not committed:
                os.unlink(part, dir_fd=directory)


def verify_output(output, result, limits, deadline):
    output.seek(0)
    digest, size = hashlib.sha256(), 0
    for block in chunks(output, limits, deadline, 'output'):
        size += len(block)
        if size > result['output_bytes']:
            raise CodecError('readback', 'output')
        digest.update(block)
    if size != result['output_bytes'] or digest.hexdigest() != result['output_sha256']:
        raise CodecError('readback', 'output')


def operate(action, path, output=None, glyph_id=None, *, limits=None, barrier=None):
    limits = Limits() if limits is None else limits
    deadline = time.monotonic() + limits.seconds
    role = 'raw' if action == 'encode' else 'pack'
    with ExitStack() as cleanup:
        is_stdin = action != 'glyph' and os.fspath(path) == '-'
        try:
            if is_stdin:
                source = sys.stdin.buffer
            else:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                source = cleanup.enter_context(os.fdopen(fd, 'rb', buffering=0))
            source_info = os.fstat(source.fileno())
            if not is_stdin and not stat.S_ISREG(source_info.st_mode):
                raise CodecError('source_type', role)
            if stat.S_ISREG(source_info.st_mode) and source_info.st_size > limits.input_bytes:
                raise CodecError('limit_input', role, limits.input_bytes)
        except OSError as exc:
            raise CodecError('io', role) from exc
        if action == 'verify':
            result = run_session(Decoder, source, limits, deadline, stdin=is_stdin)
            return dict(result, scope='full', output_sha256=result['raw_sha256'])
        try:
            with publication(output, source_info, deadline, barrier) as dest:
                if action == 'glyph':
                    data, result = glyph(source, glyph_id, limits=limits, deadline=deadline)
                    if len(data) > limits.scratch:
                        raise CodecError('limit_scratch', 'output')
                    write_all(dest.write, data, Budget(limits, 'output', deadline))
                    verify_output(dest, result, limits, deadline)
                elif action == 'decode':
                    result = run_session(Decoder, source, limits, deadline,
                                         writer=dest.write, stdin=is_stdin)
                    verify_output(dest, result, limits, deadline)
                else:
                    result = run_session(Encoder, source, limits, deadline,
                                         writer=dest.write, stdin=is_stdin)
                    dest.seek(0)
                    checked = run_session(Decoder, dest, limits, deadline,
                                          scratch_reserve=result['output_bytes'])
                    if (checked['count'] != result['count'] or
                            checked['raw_sha256'] != result['input_sha256'] or
                            checked['input_sha256'] != result['output_sha256']):
                        raise CodecError('readback', 'output')
        except OSError as exc:
            raise CodecError('io', 'output') from exc
        return dict(scope='full', **result) if action != 'glyph' else result


def test_barrier(deadline):
    ready = int(os.environ['GOC_TEST_READY_FD'])
    release = int(os.environ['GOC_TEST_RELEASE_FD'])
    deadline = min(deadline, time.monotonic() + 10)
    if not select.select([], [ready], [], remaining(deadline, 'output'))[1]:
        raise CodecError('deadline', 'output')
    os.write(ready, b'R')
    if not select.select([release], [], [], remaining(deadline, 'output'))[0]:
        raise CodecError('deadline', 'output')
    if os.read(release, 1) != b'G':
        raise CodecError('barrier', 'output')


def main(argv=None):
    parser = argparse.ArgumentParser(prog='glyph_outline_container')
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('encode', 'decode', 'verify', 'glyph'):
        command = sub.add_parser(action)
        command.add_argument('input')
        if action != 'verify':
            command.add_argument('--output', required=True)
        if action == 'glyph':
            command.add_argument('--id', required=True, type=int)
        for name, field in Limits.__dataclass_fields__.items():
            command.add_argument('--' + name.replace('_', '-'), dest=name, default=field.default,
                                 type=float if name == 'seconds' else int)
    distribute_cmd = sub.add_parser('distribute')
    distribute_cmd.add_argument('input')
    distribute_cmd.add_argument('--out-dir', required=True)
    distribute_cmd.add_argument('--id', dest='ids', required=True, type=int, action='append')
    distribute_cmd.add_argument('--max-packs', required=True, type=int, choices=(1, 2))
    distribute_cmd.add_argument('--transfer-cap', required=True, type=int)
    distribute_cmd.add_argument('--decode-cap', required=True, type=int)
    for name, field in Limits.__dataclass_fields__.items():
        distribute_cmd.add_argument('--' + name.replace('_', '-'), dest=name, default=field.default,
                                    type=float if name == 'seconds' else int)
    receive_cmd = sub.add_parser('receive')
    receive_cmd.add_argument('input')
    receive_cmd.add_argument('--output', required=True)
    receive_cmd.add_argument('--id', dest='ids', required=True, type=int, action='append')
    receive_cmd.add_argument('--transfer-cap', required=True, type=int)
    receive_cmd.add_argument('--decode-cap', required=True, type=int)
    for name, field in Limits.__dataclass_fields__.items():
        receive_cmd.add_argument('--' + name.replace('_', '-'), dest=name, default=field.default,
                                 type=float if name == 'seconds' else int)
    args = parser.parse_args(argv)
    try:
        limits = Limits(**{name: getattr(args, name) for name in Limits.__dataclass_fields__})
        glyph_id = getattr(args, 'id', None)
        if glyph_id is not None and not isinstance(glyph_id, list) and not 0 <= glyph_id <= 0xffffffff:
            raise ValueError('id')
    except ValueError as exc:
        parser.error(f'limit_or_id argument {exc}')
    try:
        barrier = test_barrier if os.environ.get('GOC_TEST_BARRIER') == '1' else None
        if args.action == 'distribute':
            from .dispatch import distribute
            result = distribute(args.input, args.out_dir, args.ids, args.max_packs,
                                args.transfer_cap, args.decode_cap, limits=limits,
                                barrier=barrier)
        elif args.action == 'receive':
            from .dispatch import receive
            result = receive(args.input, args.output, args.ids,
                             args.transfer_cap, args.decode_cap,
                             limits=limits, barrier=barrier)
        else:
            result = operate(args.action, args.input, getattr(args, 'output', None),
                             glyph_id, limits=limits, barrier=barrier)
        print(json.dumps(result, sort_keys=True))
    except CodecError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0
