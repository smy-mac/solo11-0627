"""GOCR1 repair sidecars for byte-exact GOC1 recovery.

A repair file is a small, self-describing redundancy layer built only after the
existing full-package verification accepts a GOC1 pack.  The pack is split into
fixed 4096-byte coding blocks; every original block gets a SHA-256 locating
hash and two GF(256) parity blocks.  A contiguous damage run of at most 4096
bytes touches at most two adjacent blocks (a tail truncation of at most 4096
bytes affects only the last one or two blocks), so the two parity blocks
reconstruct the exact original bytes.  The independently saved whole-pack
SHA-256 is the root of trust and is checked again on the recovered stream,
which is then run through the unchanged full Decoder verification.

The format is documented in FORMAT.md.  All data requests are bounded by
``Limits.chunk`` (<= 64 KiB); private staging stays inside the shared
``Limits.scratch`` budget and the atomic publisher.
"""
import hashlib
import os
import re
import stat
import struct
import time

from .codec import Budget, CodecError, Limits
from .stream import Decoder, write_all

REPAIR_MAGIC = b'GOCR'
REPAIR_VERSION = 1
REPAIR_BLOCK = 4096          # equals the guaranteed contiguous damage quantum
REPAIR_PARITY = 2           # parity blocks; enough for two adjacent bad blocks
REPAIR_HEADER = struct.Struct('<4sBBHIQI32s8s')
HEADER_SIZE = REPAIR_HEADER.size
# Field offsets inside REPAIR_HEADER (little-endian, no padding).
HDR_VERSION = 4
HDR_PARITY_COUNT = 5
HDR_BLOCK_SIZE = 6
HDR_FLAGS = 8
HDR_PACK_LENGTH = 12
HDR_BLOCK_COUNT = 20
HDR_PACK_SHA = 24
HDR_RESERVED = 56
DIGEST_SIZE = 32
MIN_PACK_BYTES = 10 + 80    # GOC1 fixed header plus GOCE footer for an empty pack
DIGEST_RE = re.compile(r'^[0-9a-fA-F]{64}$')

# Resource contract from the task statement.
REPAIR_SIZE_NUM = 28
REPAIR_SIZE_EXTRA = 12 * 1024
STAGING_LIMIT = 48 * 1024 * 1024
IO_LIMIT = 64 * 1024

_GF_TABLES = {}


def gf_mul(a, b):
    """Multiply two GF(2^8) values with the AES reducing polynomial 0x11B."""
    result = 0
    for _ in range(8):
        if b & 1:
            result ^= a
        high = a & 0x80
        a = (a << 1) & 0xFF
        if high:
            a ^= 0x1B
        b >>= 1
    return result


def gf_inv(a):
    """Multiplicative inverse of nonzero ``a`` in GF(2^8)."""
    result, base, exponent = 1, a, 254
    while exponent:
        if exponent & 1:
            result = gf_mul(result, base)
        base = gf_mul(base, base)
        exponent >>= 1
    return result


def gf_translation(coefficient):
    table = _GF_TABLES.get(coefficient)
    if table is None:
        table = bytes(gf_mul(coefficient, value) for value in range(256))
        _GF_TABLES[coefficient] = table
    return table


def block_coefficients(count):
    """Distinct-in-practice Vandermonde coefficients c_k.

    Consecutive coefficients always differ: c_{k+1} = 2*c_k and c_k is never
    zero, so the 2x2 system for an adjacent damaged pair is invertible.
    """
    coefficients = []
    value = 1
    for _ in range(count):
        coefficients.append(value)
        value = gf_mul(value, 2)
    return coefficients


class IoMeter:
    """High-water mark of requested byte counts for read/write syscalls."""

    def __init__(self, limits):
        self.limits = limits
        self.max_request = 0

    def note(self, size):
        if type(size) is not int or size <= 0:
            raise CodecError('io_progress', 'repair')
        if size > self.limits.chunk or size > IO_LIMIT:
            raise CodecError('limit_io', 'repair', size)
        if size > self.max_request:
            self.max_request = size


def open_regular(path, role):
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        raise CodecError('io', role) from exc
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise CodecError('source_type', role)
    return fd, info


def pread_all(fd, offset, length, meter, role):
    """Read exactly ``length`` bytes at ``offset`` in bounded requests."""
    result = bytearray()
    done = 0
    while done < length:
        want = min(length - done, meter.limits.chunk)
        meter.note(want)
        try:
            part = os.pread(fd, want, offset + done)
        except OSError as exc:
            raise CodecError('io', role) from exc
        if not part:
            raise CodecError('truncated', role, offset + done)
        result.extend(part)
        done += len(part)
    return bytes(result)


class CountingWriter:
    """Writer adapter for ``write_all``: meters requests and hashes bytes."""

    def __init__(self, raw, meter, hash_body=False):
        self.raw = raw
        self.meter = meter
        self.bytes_written = 0
        self.full_digest = hashlib.sha256()
        self.body_digest = hashlib.sha256() if hash_body else None

    def write(self, view):
        self.meter.note(len(view))
        try:
            count = self.raw.write(view)
        except OSError as exc:
            raise CodecError('io', 'output') from exc
        if type(count) is not int or not 0 < count <= len(view):
            raise CodecError('write_progress', 'output')
        written = view[:count]
        self.full_digest.update(written)
        if self.body_digest is not None:
            self.body_digest.update(written)
        self.bytes_written += count
        return count


def full_verify(path, limits, deadline):
    """Run the unchanged full GOC1 verification; return (result, scratch bytes)."""
    from .cli import chunks  # lazy: cli imports this module only at dispatch

    with open(os.fspath(path), 'rb', buffering=0) as source:
        session = Decoder(None, limits=limits, deadline=deadline)
        try:
            for block in chunks(source, limits, deadline, 'pack'):
                session.feed(block)
            result = session.finish()
            scratch_bytes = session.stored
        finally:
            session.close()
    return result, scratch_bytes


def repair_limit_bytes(pack_bytes):
    """Rational comparison helper: repair length <= 28% * N + 12 KiB."""
    return (28 * pack_bytes + REPAIR_SIZE_EXTRA * 100) // 100


def check_repair_size(repair_bytes, pack_bytes):
    if repair_bytes * 100 > 28 * pack_bytes + REPAIR_SIZE_EXTRA * 100:
        raise CodecError('limit_repair', 'repair', repair_bytes)


def create_repair(pack_path, repair_path, *, limits=None, deadline=None, barrier=None):
    """Archive a verified GOC1 pack into a GOCR1 repair file.

    The pack is fully verified first (cycles and transform range included).
    The repair artifact is published through the same atomic, locked publisher
    used by the other CLI actions, so an interrupted run leaves the previous
    repair target untouched.
    """
    from .cli import publication

    limits = limits if limits is not None else Limits()
    if deadline is None:
        deadline = time.monotonic() + limits.seconds
    meter = IoMeter(limits)
    pack_fd, pack_info = open_regular(pack_path, 'pack')
    try:
        pack_bytes = pack_info.st_size
        if pack_bytes > limits.input_bytes:
            raise CodecError('limit_input', 'pack', limits.input_bytes)
        if pack_bytes < MIN_PACK_BYTES:
            # A real GOC1 cannot be that small; the full verify would reject it
            # anyway, but fail fast with the source role clear.
            raise CodecError('truncated', 'pack', pack_bytes)

        verified, verify_scratch = full_verify(pack_path, limits, deadline)
        pack_sha_hex = verified['input_sha256']
        pack_sha = bytes.fromhex(pack_sha_hex)

        block_count = (pack_bytes + REPAIR_BLOCK - 1) // REPAIR_BLOCK
        logical_length = (HEADER_SIZE + DIGEST_SIZE * block_count
                          + REPAIR_PARITY * REPAIR_BLOCK + DIGEST_SIZE)
        check_repair_size(logical_length, pack_bytes)
        if verify_scratch > limits.scratch or logical_length > STAGING_LIMIT:
            raise CodecError('limit_scratch', 'repair')

        header = REPAIR_HEADER.pack(
            REPAIR_MAGIC, REPAIR_VERSION, REPAIR_PARITY, REPAIR_BLOCK,
            0, pack_bytes, block_count, pack_sha, b'\x00' * 8)
        coefficients = block_coefficients(block_count)

        with publication(repair_path, pack_info, deadline, barrier) as dest:
            writer = CountingWriter(dest, meter, hash_body=True)
            budget = Budget(limits, 'output', deadline)
            write_all(writer.write, header, budget)

            parity0 = 0
            parity1 = 0
            for index in range(block_count):
                offset = index * REPAIR_BLOCK
                length = min(REPAIR_BLOCK, pack_bytes - offset)
                block = pread_all(pack_fd, offset, length, meter, 'pack')
                write_all(writer.write, hashlib.sha256(block).digest(), budget)
                vector = block + b'\x00' * (REPAIR_BLOCK - length)
                parity0 ^= int.from_bytes(vector, 'little')
                scaled = vector.translate(gf_translation(coefficients[index]))
                parity1 ^= int.from_bytes(scaled, 'little')

            parity = (parity0.to_bytes(REPAIR_BLOCK, 'little')
                      + parity1.to_bytes(REPAIR_BLOCK, 'little'))
            write_all(writer.write, parity, budget)
            body_digest = writer.body_digest.digest()
            write_all(writer.write, body_digest, budget)

            if writer.bytes_written != logical_length:
                raise CodecError('write_progress', 'output')
            check_repair_size(writer.bytes_written, pack_bytes)

        staging_peak = max(verify_scratch, writer.bytes_written)
        return {
            'action': 'archive',
            'scope': 'full',
            'format': 'GOCR1',
            'pack_sha256': pack_sha_hex,
            'pack_bytes': pack_bytes,
            'repair_bytes': writer.bytes_written,
            'repair_sha256': writer.full_digest.hexdigest(),
            'block_bytes': REPAIR_BLOCK,
            'block_count': block_count,
            'parity_blocks': REPAIR_PARITY,
            'verify_count': verified['count'],
            'raw_sha256': verified['raw_sha256'],
            'staging_peak_bytes': staging_peak,
            'max_io_request': max(meter.max_request, limits.chunk),
        }
    finally:
        os.close(pack_fd)


def _parse_repair_header(rfd, rsize, meter, limits):
    if rsize < HEADER_SIZE:
        raise CodecError('repair_truncated', 'repair', rsize)
    header = pread_all(rfd, 0, HEADER_SIZE, meter, 'repair')
    try:
        fields = REPAIR_HEADER.unpack(header)
    except struct.error as exc:
        raise CodecError('repair_declaration', 'repair', 0) from exc
    (magic, version, parity_count, block_size, flags, pack_bytes,
     block_count, pack_sha, reserved) = fields
    if magic != REPAIR_MAGIC:
        raise CodecError('repair_magic', 'repair', 0)
    if version != REPAIR_VERSION:
        raise CodecError('repair_version', 'repair', HDR_VERSION)
    if parity_count != REPAIR_PARITY:
        raise CodecError('repair_declaration', 'repair', HDR_PARITY_COUNT)
    if block_size != REPAIR_BLOCK:
        raise CodecError('repair_declaration', 'repair', HDR_BLOCK_SIZE)
    if flags != 0 or reserved != b'\x00' * 8:
        raise CodecError('repair_declaration', 'repair', HDR_FLAGS)
    if pack_bytes < MIN_PACK_BYTES:
        raise CodecError('repair_declaration', 'repair', HDR_PACK_LENGTH)
    if pack_bytes > limits.input_bytes:
        raise CodecError('repair_declaration', 'repair', HDR_PACK_LENGTH)
    expected_count = (pack_bytes + REPAIR_BLOCK - 1) // REPAIR_BLOCK
    if block_count != expected_count or block_count == 0:
        raise CodecError('repair_declaration', 'repair', HDR_BLOCK_COUNT)
    logical_length = (HEADER_SIZE + DIGEST_SIZE * block_count
                      + parity_count * block_size + DIGEST_SIZE)
    if rsize < logical_length:
        raise CodecError('repair_truncated', 'repair', rsize)
    if rsize > logical_length:
        raise CodecError('repair_trailing', 'repair', logical_length)
    return header, dict(pack_bytes=pack_bytes, block_count=block_count,
                        logical_length=logical_length, pack_sha=pack_sha)


def _localize_and_syndromes(dfd, damaged_size, info, hashes, parity, coefficients,
                            meter):
    """Hash-locate bad blocks and accumulate parity syndromes of good blocks."""
    block_count = info['block_count']
    pack_bytes = info['pack_bytes']
    lengths = [min(REPAIR_BLOCK, pack_bytes - index * REPAIR_BLOCK)
               for index in range(block_count)]
    parity0_int = int.from_bytes(parity[0:REPAIR_BLOCK], 'little')
    parity1_int = int.from_bytes(parity[REPAIR_BLOCK:2 * REPAIR_BLOCK], 'little')
    bad = []
    known0 = 0
    known1 = 0
    for index in range(block_count):
        offset = index * REPAIR_BLOCK
        length = lengths[index]
        if offset + length <= damaged_size:
            block = pread_all(dfd, offset, length, meter, 'pack')
            if hashlib.sha256(block).digest() != hashes[index]:
                bad.append(index)
                continue
            vector = block + b'\x00' * (REPAIR_BLOCK - length)
            known0 ^= int.from_bytes(vector, 'little')
            scaled = vector.translate(gf_translation(coefficients[index]))
            known1 ^= int.from_bytes(scaled, 'little')
        else:
            # Tail truncation removes (part of) this block and everything after.
            bad.append(index)

    recovered = {}
    if not bad:
        return recovered, bad
    if len(bad) == 1:
        index = bad[0]
        vector = (known0 ^ parity0_int).to_bytes(REPAIR_BLOCK, 'little')
        candidate = vector[:lengths[index]]
        if hashlib.sha256(candidate).digest() != hashes[index]:
            raise CodecError('damage_unrecoverable', 'pack')
        recovered[index] = candidate
        return recovered, bad

    if len(bad) == 2:
        left, right = bad
        equation_a = (known0 ^ parity0_int).to_bytes(REPAIR_BLOCK, 'little')
        equation_b = (known1 ^ parity1_int).to_bytes(REPAIR_BLOCK, 'little')
        coefficient_l = coefficients[left]
        coefficient_r = coefficients[right]
        determinant = coefficient_l ^ coefficient_r  # GF addition is XOR
        if determinant == 0:
            raise CodecError('damage_unrecoverable', 'pack')
        inverse = gf_inv(determinant)
        vector_l = bytearray(REPAIR_BLOCK)
        vector_r = bytearray(REPAIR_BLOCK)
        for position in range(REPAIR_BLOCK):
            aa = equation_a[position]
            bb = equation_b[position]
            value_r = gf_mul(bb ^ gf_mul(coefficient_l, aa), inverse)
            vector_r[position] = value_r
            vector_l[position] = aa ^ value_r
        candidate_l = bytes(vector_l)[:lengths[left]]
        candidate_r = bytes(vector_r)[:lengths[right]]
        if (hashlib.sha256(candidate_l).digest() != hashes[left]
                or hashlib.sha256(candidate_r).digest() != hashes[right]):
            raise CodecError('damage_unrecoverable', 'pack')
        recovered[left] = candidate_l
        recovered[right] = candidate_r
        return recovered, bad

    raise CodecError('damage_unrecoverable', 'pack', len(bad))


def restore_pack(damaged_path, repair_path, expected_sha, output_path, *,
                  limits=None, deadline=None, barrier=None):
    """Recover the original GOC1 bytes from a damaged pack plus its GOCR1 file.

    ``expected_sha`` is the independently archived whole-pack SHA-256.  The
    recovered stream is written to the atomic output ``.part``, verified with
    the unchanged full Decoder (including graph preflight), and only then
    atomically renamed into place.
    """
    from .cli import chunks, publication

    limits = limits if limits is not None else Limits()
    if deadline is None:
        deadline = time.monotonic() + limits.seconds
    if not isinstance(expected_sha, str) or not DIGEST_RE.fullmatch(expected_sha):
        raise CodecError('digest_format', 'digest')
    expected_hex = expected_sha.lower()
    expected_digest = bytes.fromhex(expected_hex)
    meter = IoMeter(limits)

    repair_fd, repair_info = open_regular(repair_path, 'repair')
    damaged_fd, damaged_info = open_regular(damaged_path, 'pack')
    try:
        header, info = _parse_repair_header(repair_fd, repair_info.st_size,
                                             meter, limits)
        pack_bytes = info['pack_bytes']
        block_count = info['block_count']
        logical_length = info['logical_length']

        # The independently saved summary must match the binding embedded in the
        # repair file; this rejects a repair file belonging to another pack.
        if info['pack_sha'] != expected_digest:
            raise CodecError('repair_binding', 'digest')

        hashes = [pread_all(repair_fd, HEADER_SIZE + DIGEST_SIZE * index,
                            DIGEST_SIZE, meter, 'repair')
                  for index in range(block_count)]
        parity_offset = HEADER_SIZE + DIGEST_SIZE * block_count
        parity = pread_all(repair_fd, parity_offset, REPAIR_PARITY * REPAIR_BLOCK,
                           meter, 'repair')
        stored_digest = pread_all(repair_fd, logical_length - DIGEST_SIZE,
                                  DIGEST_SIZE, meter, 'repair')
        repair_digest = hashlib.sha256(header)
        for block_hash in hashes:
            repair_digest.update(block_hash)
        repair_digest.update(parity)
        if repair_digest.digest() != stored_digest:
            raise CodecError('repair_checksum', 'repair', logical_length - DIGEST_SIZE)

        damaged_size = damaged_info.st_size
        if damaged_size > pack_bytes:
            raise CodecError('pack_length', 'pack', damaged_size)

        coefficients = block_coefficients(block_count)
        recovered, bad_blocks = _localize_and_syndromes(
            damaged_fd, damaged_size, info, hashes, parity, coefficients, meter)

        with publication(output_path, damaged_info, deadline, barrier,
                         extra_source_infos=(repair_info,)) as dest:
            writer = CountingWriter(dest, meter)
            budget = Budget(limits, 'output', deadline)
            for index in range(block_count):
                length = min(REPAIR_BLOCK, pack_bytes - index * REPAIR_BLOCK)
                block = recovered.get(index)
                if block is None:
                    block = pread_all(damaged_fd, index * REPAIR_BLOCK, length,
                                      meter, 'pack')
                write_all(writer.write, block, budget)
            if writer.bytes_written != pack_bytes:
                raise CodecError('write_progress', 'output')

            dest.seek(0)
            # Reserve the unpublished output artifact against the shared 48 MiB
            # scratch budget so verification staging plus the .part cannot
            # exceed it together (same convention as encode readback).
            verifier = Decoder(None, limits=limits, deadline=deadline,
                               scratch_reserve=pack_bytes)
            verify_scratch = 0
            try:
                for block in chunks(dest, limits, deadline, 'pack'):
                    verifier.feed(block)
                checked = verifier.finish()
                verify_scratch = verifier.stored
            finally:
                verifier.close()
            if checked['input_sha256'] != expected_hex:
                raise CodecError('pack_sha', 'pack')

        staging_peak = pack_bytes + verify_scratch
        if staging_peak > STAGING_LIMIT:
            raise CodecError('limit_scratch', 'output', staging_peak)
        return {
            'action': 'restore',
            'scope': 'full',
            'format': 'GOCR1',
            'pack_sha256': expected_hex,
            'output_sha256': checked['input_sha256'],
            'pack_bytes': pack_bytes,
            'damaged_bytes': damaged_size,
            'repair_bytes': repair_info.st_size,
            'repair_logical_bytes': logical_length,
            'block_bytes': REPAIR_BLOCK,
            'block_count': block_count,
            'recovered_blocks': bad_blocks,
            'recovery': 'intact' if not bad_blocks else 'parity',
            'verify_count': checked['count'],
            'raw_sha256': checked['raw_sha256'],
            'staging_peak_bytes': staging_peak,
            'max_io_request': max(meter.max_request, limits.chunk),
        }
    finally:
        os.close(repair_fd)
        os.close(damaged_fd)


def run_action(action, input_path, output_path, *, repair=None, sha256=None,
               limits=None, deadline=None, barrier=None):
    """CLI/programmatic dispatch shared by ``python -m ... archive|restore``."""
    try:
        if action == 'archive':
            return create_repair(input_path, output_path, limits=limits,
                                 deadline=deadline, barrier=barrier)
        if action == 'restore':
            if not repair:
                raise CodecError('missing_repair', 'restore')
            if sha256 is None:
                raise CodecError('missing_digest', 'digest')
            return restore_pack(input_path, repair, sha256, output_path,
                                limits=limits, deadline=deadline, barrier=barrier)
        raise CodecError('action', 'cli')
    except CodecError:
        raise
    except OSError as exc:
        # Publication directory/lock/part failures and any unclassified I/O
        # error surface with the same compact diagnostic convention as operate.
        raise CodecError('io', 'output') from exc
