"""GOCU bidirectional update packages for the offline GOC1 workbench.

A GOCU update is a single integrity-protected file that lets a workstation move
an installed GOC1 pack in either direction between the publisher's two verified
versions:

* ``make-update OLD.goc NEW.goc --output UPDATE.gocu`` (publisher) builds one
  update containing two directional byte-edit scripts (old->new and new->old)
  plus the SHA-256 identities and logical sizes of both complete packs.
* ``apply-update UPDATE.gocu INSTALLED.goc --upgrade|--rollback`` (workstation)
  reads the update from a regular file or an unseekable stdin stream, checks
  its own integrity, identifies the installed pack against the direction's
  source identity, applies the matching script, runs the *existing* whole-package
  verifier (structure, CRCs, directory/digests, graph and per-edge expansion) on
  the rebuilt bytes, compares them with the announced target identity and only
  then atomically replaces the install target.

Diagnostic roles separate the three failure classes the workbench must tell
apart: ``update`` (the update artifact itself is damaged or its patch is
malformed), ``install`` (the installed version is not the required source,
including the idempotent already-at-target state handling in the CLI layer) and
``pack`` (the rebuilt GOC1 is illegal; offsets are zero-based inside the
rebuilt pack, exactly like ``verify``).

All reads are driven through bounded chunks (at most ``Limits.chunk``, itself
capped at 64 KiB); every declared length is checked against the 16 MiB package
ceiling before any buffer grows, and no output buffer is preallocated from a
declared size.
"""
from __future__ import annotations

import hashlib
import os
import stat
import struct
import sys
import time
from dataclasses import dataclass

from .codec import Budget, CodecError, Limits, varint as encode_varint
from .stream import Decoder, write_all

# Anchor block size for the linear edit matcher.  Eight-byte anchors fit inside
# the short equal runs between scattered field edits (e.g. shifted directory
# position bytes 16 bytes apart) while keeping the index small.
ANCHOR_BLOCK = 8
# Above this source size the anchor index is sampled on a stride so publisher
# memory stays bounded; the mandated seed packs (~65 KiB) use stride one.
ANCHOR_INDEX_BUDGET = 256 * 1024

GOCU_MAGIC = b'GOCU'
GOCU_VERSION = 1
SHA_SIZE = 32
# <4s magic, B version, B flags, 32s old sha, 32s new sha, Q old size,
# Q new size, I upgrade-script length, I rollback-script length>
HEADER = struct.Struct('<4sBB32s32sQQII')
HEADER_SIZE = HEADER.size
# Fixed field offsets inside the header (zero-based in the update file).
OFF_VERSION = 4
OFF_FLAGS = 5
OFF_OLD_SHA = 6
OFF_NEW_SHA = 38
OFF_OLD_SIZE = 70
OFF_NEW_SIZE = 78
OFF_UP_LEN = 86
OFF_DOWN_LEN = 90

# Edit-script operation tags.  Operands use minimal unsigned LEB128; every
# length is a byte count bounded by the source/target/update ceilings.
OP_KEEP = 1      # n: copy n bytes from the source cursor
OP_INSERT = 2    # n + n literal bytes: append literals, source cursor unchanged
OP_DELETE = 3    # n: advance the source cursor by n without output
OP_REPLACE = 4   # src_n, dst_n + dst_n literals: consume src_n source bytes,
                 # append dst_n literal bytes

DIRECTION_UPGRADE = 'upgrade'   # installed == old -> rebuilt == new
DIRECTION_ROLLBACK = 'rollback'  # installed == new -> rebuilt == old
DIRECTIONS = (DIRECTION_UPGRADE, DIRECTION_ROLLBACK)


@dataclass(frozen=True)
class UpdateSpec:
    """Parsed GOCU header with absolute offsets of both script blobs."""
    old_sha: bytes
    new_sha: bytes
    old_size: int
    new_size: int
    up_base: int
    up_len: int
    down_base: int
    down_len: int
    sha_offset: int
    update_sha: bytes

    def script_for(self, direction):
        if direction == DIRECTION_UPGRADE:
            return self.old_sha, self.new_sha, self.old_size, self.new_size, \
                self.up_base, self.up_len
        if direction == DIRECTION_ROLLBACK:
            return self.new_sha, self.old_sha, self.new_size, self.old_size, \
                self.down_base, self.down_len
        raise CodecError('direction', 'update')


def _edit_intervals(source: bytes, target: bytes):
    """Greedy monotonic matching intervals ``(src_off, dst_off, length)``.

    A content-addressed index of fixed-size source anchors drives an O(n+m)
    greedy scan over target.  Each accepted anchor is extended byte-by-byte in
    both directions; intervals stay strictly monotonic and non-overlapping in
    both sequences, so the script built from them is an exact edit description.
    The index stores the first occurrence of each anchor and is stride-sampled
    for very large sources to bound publisher memory.
    """
    n, m = len(source), len(target)
    block = ANCHOR_BLOCK
    stride = 1 if n <= ANCHOR_INDEX_BUDGET else max(1, n // ANCHOR_INDEX_BUDGET)
    index = {}
    for start in range(0, n - block + 1, stride):
        key = source[start:start + block]
        if key not in index:
            index[key] = start
    intervals = []
    src_cursor = dst_cursor = 0
    dst_pos = 0
    while dst_pos <= m - block:
        anchor_src = index.get(target[dst_pos:dst_pos + block])
        if anchor_src is None or anchor_src < src_cursor:
            dst_pos += 1
            continue
        src_anchor = anchor_src
        length = block
        while (src_anchor + length < n and dst_pos + length < m
               and source[src_anchor + length] == target[dst_pos + length]):
            length += 1
        back = 0
        while (src_anchor - back - 1 >= src_cursor
               and dst_pos - back - 1 >= dst_cursor
               and source[src_anchor - back - 1] == target[dst_pos - back - 1]):
            back += 1
        src_start = src_anchor - back
        dst_start = dst_pos - back
        length += back
        intervals.append((src_start, dst_start, length))
        src_cursor = src_start + length
        dst_cursor = dst_start + length
        dst_pos = dst_cursor
    return intervals


def _script_from_intervals(source: bytes, target: bytes, intervals) -> bytes:
    script = bytearray()
    src_pos = dst_pos = 0

    def gap(src_end, dst_end):
        nonlocal src_pos, dst_pos
        src_len = src_end - src_pos
        dst_len = dst_end - dst_pos
        if src_len == 0 and dst_len == 0:
            return
        if src_len == 0:
            script.append(OP_INSERT)
            script.extend(encode_varint(dst_len))
            script.extend(target[dst_pos:dst_end])
        elif dst_len == 0:
            script.append(OP_DELETE)
            script.extend(encode_varint(src_len))
        else:
            script.append(OP_REPLACE)
            script.extend(encode_varint(src_len))
            script.extend(encode_varint(dst_len))
            script.extend(target[dst_pos:dst_end])
        src_pos = src_end
        dst_pos = dst_end

    for src_start, dst_start, length in intervals:
        gap(src_start, dst_start)
        script.append(OP_KEEP)
        script += encode_varint(length)
        src_pos = src_start + length
        dst_pos = dst_start + length
    gap(len(source), len(target))
    return bytes(script)


def encode_script(source: bytes, target: bytes) -> bytes:
    """Encode a sequential edit script transforming ``source`` into ``target``.

    The script is an exact edit description; the applier reconstructs ``target``
    byte-for-byte.  The greedy anchor matcher is linear-time and deterministic
    and stays compact for packages that differ in a few records while directory
    offsets and tail digests shift.
    """
    return _script_from_intervals(source, target, _edit_intervals(source, target))


def build_update_parts(old_bytes: bytes, new_bytes: bytes):
    """Build the GOCU container and report its directional script lengths."""
    upgrade = encode_script(old_bytes, new_bytes)
    rollback = encode_script(new_bytes, old_bytes)
    old_sha = hashlib.sha256(old_bytes).digest()
    new_sha = hashlib.sha256(new_bytes).digest()
    header = HEADER.pack(GOCU_MAGIC, GOCU_VERSION, 0, old_sha, new_sha,
                         len(old_bytes), len(new_bytes), len(upgrade),
                         len(rollback))
    prefix = header + upgrade + rollback
    update = prefix + hashlib.sha256(prefix).digest()
    return update, len(upgrade), len(rollback), old_sha, new_sha


def build_update(old_bytes: bytes, new_bytes: bytes) -> bytes:
    """Build a complete GOCU update from two verified GOC1 byte strings."""
    return build_update_parts(old_bytes, new_bytes)[0]


def read_bounded(stream, limits: Limits, deadline: float, role: str,
                 stdin: bool) -> bytes:
    """Read a whole input through at-most-``limits.chunk`` byte requests.

    Accumulation stops with ``limit_input`` once the logical byte count would
    pass ``limits.input_bytes`` (the default is the 16 MiB GOC1 ceiling).
    """
    # Imported lazily: cli re-exports the deadline-aware chunk reader and the
    # two modules must not form an import cycle at package load.
    from .cli import chunks

    parts = []
    total = 0
    try:
        for block in chunks(stream, limits, deadline, role, stdin=stdin):
            if total + len(block) > limits.input_bytes:
                raise CodecError('limit_input', role, limits.input_bytes)
            parts.append(block)
            total += len(block)
    except CodecError:
        raise
    except OSError as exc:
        raise CodecError('io', role) from exc
    return b''.join(parts)


def open_input(path, limits: Limits, deadline: float, role: str):
    """Open a regular file path or ``-`` (stdin); return (stream, info, closer)."""
    if os.fspath(path) == '-':
        stream = sys.stdin.buffer
        try:
            info = os.fstat(stream.fileno())
        except OSError as exc:
            raise CodecError('io', role) from exc
        return stream, info, None, True
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | os.O_NONBLOCK)
        stream = os.fdopen(fd, 'rb', buffering=0)
        info = os.fstat(stream.fileno())
    except OSError as exc:
        raise CodecError('io', role) from exc
    if not stat.S_ISREG(info.st_mode):
        stream.close()
        raise CodecError('source_type', role)
    return stream, info, stream.close, False


def parse_update(blob: bytes, limits: Limits, deadline=None) -> UpdateSpec:
    """Validate the GOCU container and its outer SHA-256; return header spec.

    Every failure uses role ``update`` and a zero-based offset in the update
    bytes.  Parsing is over the fully accumulated blob, so the result is
    independent of the caller's read chunk size.
    """
    budget = Budget(limits, 'update', deadline)
    if len(blob) < HEADER_SIZE:
        budget.fail('truncated', len(blob))
    magic, version, flags, old_sha, new_sha, old_size, new_size, up_len, \
        down_len = HEADER.unpack_from(blob, 0)
    if magic != GOCU_MAGIC:
        budget.fail('magic', 0)
    if version != GOCU_VERSION:
        budget.fail('version', OFF_VERSION)
    if flags != 0:
        budget.fail('reserved', OFF_FLAGS)
    if old_size > limits.input_bytes:
        budget.fail('length', OFF_OLD_SIZE)
    if new_size > limits.input_bytes:
        budget.fail('length', OFF_NEW_SIZE)
    if up_len > limits.input_bytes:
        budget.fail('length', OFF_UP_LEN)
    if down_len > limits.input_bytes:
        budget.fail('length', OFF_DOWN_LEN)
    declared_end = HEADER_SIZE + up_len + down_len + SHA_SIZE
    if declared_end > len(blob):
        # A well-formed declaration whose bytes are missing is truncation; a
        # declared length running past the available update is reported at the
        # EOF offset, matching the existing field-group convention.
        budget.fail('truncated', len(blob))
    up_base = HEADER_SIZE
    down_base = up_base + up_len
    sha_offset = down_base + down_len
    digest = blob[sha_offset:sha_offset + SHA_SIZE]
    if hashlib.sha256(blob[:sha_offset]).digest() != digest:
        budget.fail('update_sha', sha_offset)
    if sha_offset + SHA_SIZE != len(blob):
        budget.fail('trailing', sha_offset + SHA_SIZE)
    budget.tick()
    return UpdateSpec(old_sha, new_sha, old_size, new_size, up_base, up_len,
                      down_base, down_len, sha_offset, digest)


def _read_varint(script, pos, length, start_abs, base, limits, budget):
    value = 0
    for index in range(5):
        if pos >= length:
            budget.fail('truncated', base + length)
        byte = script[pos]
        pos += 1
        value |= (byte & 0x7F) << (7 * index)
        if byte < 0x80:
            if index > 0 and byte == 0:
                budget.fail('varint', start_abs)  # non-minimal LEB128
            if value > limits.input_bytes:
                budget.fail('length', start_abs)
            return value, pos
    budget.fail('varint', start_abs)


def apply_script(source: bytes, blob: bytes, base: int, length: int,
                 expected_size: int, limits: Limits, deadline) -> bytes:
    """Apply one directional edit script to ``source``, returning target bytes.

    All bounds are enforced while walking operations; a malformed patch raises
    ``CodecError`` with role ``update`` and an update-absolute offset.  The
    output never grows beyond the header-declared (and ceiling-checked) target
    size and is assembled in a plain bytearray (no declared-size allocation).
    """
    budget = Budget(limits, 'update', deadline)
    script = memoryview(blob)[base:base + length]
    pos = 0
    source_pos = 0
    output = bytearray()

    while pos < length:
        op_offset = base + pos
        budget.tick(op_offset)
        tag = script[pos]
        pos += 1
        if tag == OP_KEEP:
            count, pos = _read_varint(script, pos, length, op_offset, base,
                                      limits, budget)
            if source_pos + count > len(source) or \
                    len(output) + count > expected_size:
                budget.fail('delta', op_offset)
            output.extend(source[source_pos:source_pos + count])
            source_pos += count
        elif tag == OP_INSERT:
            count, pos = _read_varint(script, pos, length, op_offset, base,
                                      limits, budget)
            if pos + count > length or len(output) + count > expected_size:
                budget.fail('delta', op_offset)
            output.extend(script[pos:pos + count])
            pos += count
        elif tag == OP_DELETE:
            count, pos = _read_varint(script, pos, length, op_offset, base,
                                      limits, budget)
            if source_pos + count > len(source):
                budget.fail('delta', op_offset)
            source_pos += count
        elif tag == OP_REPLACE:
            source_count, pos = _read_varint(script, pos, length, op_offset,
                                             base, limits, budget)
            literal_count, pos = _read_varint(script, pos, length, base + pos,
                                               base, limits, budget)
            if source_pos + source_count > len(source) or \
                    pos + literal_count > length or \
                    len(output) + literal_count > expected_size:
                budget.fail('delta', op_offset)
            source_pos += source_count
            output.extend(script[pos:pos + literal_count])
            pos += literal_count
        else:
            budget.fail('delta', op_offset)

    if source_pos != len(source):
        budget.fail('delta', base + length)
    if len(output) != expected_size:
        budget.fail('delta_length', base + length)
    budget.tick()
    return bytes(output)


def verify_rebuilt(pack: bytes, limits: Limits, deadline) -> dict:
    """Run the existing full GOC1 verification on reconstructed bytes."""
    session = Decoder(None, limits=limits, deadline=deadline)
    try:
        for start in range(0, len(pack), limits.chunk):
            session.feed(pack[start:start + limits.chunk])
        return session.finish()
    finally:
        session.close()


def make_update_files(old_path, new_path, output_path, *, limits=None,
                       barrier=None) -> dict:
    """Publisher entry: verify both packs, build and atomically publish GOCU."""
    from .cli import Publication, operate

    limits = Limits() if limits is None else limits
    deadline = time.monotonic() + limits.seconds

    # Both stable versions must pass the existing whole-package verification
    # (same code path as `goc verify`), including every root expansion.
    old_verify = operate('verify', old_path, limits=limits)
    new_verify = operate('verify', new_path, limits=limits)

    old_stream, old_info, old_close, _ = open_input(
        old_path, limits, deadline, 'pack')
    new_stream, new_info, new_close, _ = open_input(
        new_path, limits, deadline, 'pack')
    try:
        old_bytes = read_bounded(old_stream, limits, deadline, 'pack', False)
        new_bytes = read_bounded(new_stream, limits, deadline, 'pack', False)
    finally:
        if old_close is not None:
            old_close()
        if new_close is not None:
            new_close()

    # Refuse to publish the update onto either source inode.
    try:
        output_info = os.stat(output_path)
    except FileNotFoundError:
        output_info = None
    except OSError as exc:
        raise CodecError('io', 'output') from exc
    if output_info is not None and (
            (output_info.st_dev, output_info.st_ino) == (old_info.st_dev, old_info.st_ino)
            or (output_info.st_dev, output_info.st_ino) == (new_info.st_dev, new_info.st_ino)):
        raise CodecError('same_file', 'output')

    update, up_len, down_len, old_sha, new_sha = build_update_parts(
        old_bytes, new_bytes)
    if len(update) > limits.input_bytes:
        raise CodecError('limit_input', 'update', limits.input_bytes)

    try:
        with Publication(output_path, old_info, deadline) as publication:
            write_all(publication.stream.write, update,
                      Budget(limits, 'output', deadline))
            publication.commit(barrier)
    except CodecError:
        raise
    except OSError as exc:
        raise CodecError('io', 'output') from exc

    return dict(action='make-update', status='published',
                update_bytes=len(update),
                update_sha256=hashlib.sha256(update).hexdigest(),
                old_sha256=old_sha.hex(), new_sha256=new_sha.hex(),
                old_bytes=len(old_bytes), new_bytes=len(new_bytes),
                old_glyphs=old_verify['count'], new_glyphs=new_verify['count'],
                upgrade_patch_bytes=up_len, rollback_patch_bytes=down_len)


def apply_update_files(update_path, install_path, direction, *, limits=None,
                       barrier=None) -> dict:
    """Workstation entry: apply one direction of a GOCU to the install pack."""
    from .cli import Publication

    if direction not in DIRECTIONS:
        raise CodecError('direction', 'update')
    limits = Limits() if limits is None else limits
    deadline = time.monotonic() + limits.seconds

    update_stream, update_info, update_close, is_stdin = open_input(
        update_path, limits, deadline, 'update')
    try:
        blob = read_bounded(update_stream, limits, deadline, 'update', is_stdin)
    finally:
        if update_close is not None:
            update_close()

    # The update artifact itself is fully validated before the install is
    # touched, so an unfinished/garbled handoff never changes the install.
    spec = parse_update(blob, limits, deadline)
    src_sha, dst_sha, src_size, dst_size, script_base, script_len = \
        spec.script_for(direction)
    requested = 'new' if direction == DIRECTION_UPGRADE else 'old'

    # The cooperative lock makes the version judgment authoritative for this
    # application: under it no other cooperating writer can replace the target.
    try:
        with Publication(install_path, update_info, deadline) as publication:
            install_stream, _, install_close, _ = open_input(
                install_path, limits, deadline, 'install')
            try:
                install_bytes = read_bounded(install_stream, limits, deadline,
                                             'install', False)
            finally:
                if install_close is not None:
                    install_close()

            actual_sha = hashlib.sha256(install_bytes).digest()
            if actual_sha == dst_sha and len(install_bytes) == dst_size:
                # Idempotent re-request: the install is already the requested
                # version.  Do not write or replace anything; the empty staging
                # part is discarded by Publication exit.
                return dict(action='apply-update', direction=direction,
                            status='already', requested=requested,
                            install_bytes=len(install_bytes),
                            install_sha256=dst_sha.hex())
            if actual_sha != src_sha or len(install_bytes) != src_size:
                # A third verifyable pack, a corrupt install, or the opposite
                # direction's version all land here.
                raise CodecError('version_mismatch', 'install')

            rebuilt = apply_script(install_bytes, blob, script_base, script_len,
                                   dst_size, limits, deadline)
            # Existing whole-package verification: directory/CRC/digests plus the
            # full graph preflight and per-edge coordinate expansion.
            verify_rebuilt(rebuilt, limits, deadline)
            if hashlib.sha256(rebuilt).digest() != dst_sha:
                raise CodecError('rebuild_sha', 'pack')

            write_all(publication.stream.write, rebuilt,
                      Budget(limits, 'output', deadline))
            publication.commit(barrier)
    except CodecError:
        raise
    except OSError as exc:
        raise CodecError('io', 'output') from exc

    return dict(action='apply-update', direction=direction, status='applied',
                requested=requested, install_bytes=len(rebuilt),
                install_sha256=dst_sha.hex(),
                update_sha256=hashlib.sha256(blob).hexdigest(),
                update_integrity_sha256=spec.update_sha.hex())
