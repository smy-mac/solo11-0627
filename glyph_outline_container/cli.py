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
from .update import apply_update_files, make_update_files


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


class Publication:
    """Cooperative lock plus staged atomic replace for one output path.

    Enter as a context manager, write to ``stream`` (an unbuffered regular
    ``.part`` file), then call :meth:`commit` (fsync, optional test barrier,
    re-check, atomic replace, directory fsync).  Exiting without a successful
    commit removes the staging file and leaves the target's original bytes
    untouched.  The same lock naming is shared by every writer of the target
    (encode/decode/glyph/apply-update), so concurrent cooperating processes
    serialize on ``flock`` and losers receive ``busy output``.
    """

    def __init__(self, path, source_info, deadline):
        target = Path(path)
        self.target = target
        self.name = target.name
        lock_key = unicodedata.normalize('NFD', self.name).casefold() if sys.platform == 'darwin' else self.name
        if re.fullmatch(r'\.goc-[0-9a-f]{64}\.(lock|part)', lock_key):
            raise CodecError('target_reserved', 'output')
        key = hashlib.sha256(os.fsencode(lock_key)).hexdigest()
        self.lock_name = f'.goc-{key}.lock'
        self.part_name = f'.goc-{key}.part'
        self.source_info = source_info
        self.deadline = deadline
        self.directory = None
        self.lock = None
        self.stream = None
        self.committed = False

    def __enter__(self):
        part_fd = None
        try:
            self.directory = os.open(self.target.parent, os.O_RDONLY | os.O_DIRECTORY)
            self.lock = os.open(self.lock_name, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                0o600, dir_fd=self.directory)
            if not safe_artifact(os.fstat(self.lock)):
                raise CodecError('lock_type', 'output')
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise CodecError('busy', 'output') from exc
                raise
            check_target(self.directory, self.name, self.source_info)
            try:
                stale = os.stat(self.part_name, dir_fd=self.directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if not safe_artifact(stale):
                    raise CodecError('scratch_type', 'output')
                os.unlink(self.part_name, dir_fd=self.directory)
            part_fd = os.open(self.part_name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                              0o600, dir_fd=self.directory)
            self.stream = os.fdopen(part_fd, 'w+b', buffering=0)
            part_fd = None
        except BaseException:
            if part_fd is not None:
                os.close(part_fd)
            self._close_handles()
            raise
        return self

    def commit(self, barrier=None):
        output = self.stream
        remaining(self.deadline, 'output')
        os.fsync(output.fileno())
        if barrier is not None:
            barrier(self.deadline)
        remaining(self.deadline, 'output')
        check_target(self.directory, self.name, self.source_info)
        os.replace(self.part_name, self.name, src_dir_fd=self.directory,
                   dst_dir_fd=self.directory)
        self.committed = True
        try:
            os.fsync(self.directory)
        except OSError as exc:
            # Replacement already happened; durability of the directory entry
            # is unconfirmed.  Callers re-open the target and verify/hash it.
            raise CodecError('commit_uncertain', 'output') from exc

    def _close_handles(self):
        stream, self.stream = self.stream, None
        lock, self.lock = self.lock, None
        directory, self.directory = self.directory, None
        if stream is not None:
            stream.close()
        if lock is not None:
            os.close(lock)
        if directory is not None:
            os.close(directory)

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.stream is not None:
                self.stream.close()
                self.stream = None
            if not self.committed and self.directory is not None:
                try:
                    os.unlink(self.part_name, dir_fd=self.directory)
                except FileNotFoundError:
                    pass
        finally:
            if self.lock is not None:
                os.close(self.lock)
                self.lock = None
            if self.directory is not None:
                os.close(self.directory)
                self.directory = None
        return False


@contextmanager
def publication(path, source_info, deadline, barrier):
    publisher = Publication(path, source_info, deadline)
    with publisher:
        yield publisher.stream
        publisher.commit(barrier)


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


def add_limit_arguments(command):
    for name, field in Limits.__dataclass_fields__.items():
        command.add_argument('--' + name.replace('_', '-'), dest=name, default=field.default,
                            type=float if name == 'seconds' else int)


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
        add_limit_arguments(command)
    make_update = sub.add_parser(
        'make-update', aliases=['publish-update'],
        help='build a GOCU update from two verified old/new GOC1 files')
    make_update.add_argument('old', help='stable old GOC1 regular file')
    make_update.add_argument('new', help='publisher new GOC1 regular file')
    make_update.add_argument('--output', required=True, help='GOCU update file to publish')
    add_limit_arguments(make_update)
    apply_update_cmd = sub.add_parser(
        'apply-update', aliases=['apply'],
        help='apply a GOCU update to the installed GOC1 (upgrade or rollback)')
    apply_update_cmd.add_argument('update', help='GOCU update file, or - for stdin')
    apply_update_cmd.add_argument('install', help='installed GOC1 path (replaced atomically)')
    direction = apply_update_cmd.add_mutually_exclusive_group()
    direction.add_argument('--upgrade', action='store_true',
                           help='move the installed old version to the publisher new version')
    direction.add_argument('--rollback', action='store_true',
                          help='move the installed new version back to the old version')
    apply_update_cmd.add_argument('--direction', choices=('upgrade', 'rollback'), default=None,
                                  help='explicit direction (alternative to --upgrade/--rollback)')
    add_limit_arguments(apply_update_cmd)
    args = parser.parse_args(argv)
    try:
        limits = Limits(**{name: getattr(args, name) for name in Limits.__dataclass_fields__})
        glyph_id = getattr(args, 'id', None)
        if glyph_id is not None and not 0 <= glyph_id <= 0xffffffff:
            raise ValueError('id')
        if args.action == 'apply-update':
            flags = sum((bool(getattr(args, 'upgrade', False)),
                         bool(getattr(args, 'rollback', False)),
                         args.direction is not None))
            if flags != 1:
                parser.error('apply-update requires exactly one of --upgrade, --rollback or --direction')
            if args.direction is not None:
                direction_name = args.direction
            elif args.upgrade:
                direction_name = 'upgrade'
            else:
                direction_name = 'rollback'
    except ValueError as exc:
        parser.error(f'limit_or_id argument {exc}')
    try:
        barrier = test_barrier if os.environ.get('GOC_TEST_BARRIER') == '1' else None
        if args.action == 'make-update':
            result = make_update_files(args.old, args.new, args.output,
                                       limits=limits, barrier=barrier)
        elif args.action == 'apply-update':
            result = apply_update_files(args.update, args.install, direction_name,
                                        limits=limits, barrier=barrier)
        else:
            result = operate(args.action, args.input, getattr(args, 'output', None),
                             glyph_id, limits=limits, barrier=barrier)
        print(json.dumps(result, sort_keys=True))
    except CodecError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0
