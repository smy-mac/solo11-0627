"""Two-source GOC1 merge with definition selection under shared limits.

The merge contract:

* both inputs are stable, ordinary GOC1 files and each passes the existing
  whole-package verification under the caller's ``Limits`` (including every
  definition that the merge will not adopt);
* the published package contains every ID seen in either source, exactly once,
  in ascending ID order, as a standard GOC1 v1 file;
* an ID present in both sources must expand to byte-identical
  ``(contour boundaries, point order, coordinates, flags)`` inside each source
  or the merge is rejected with the conflicting ID;
* overlapping IDs whose *original* definitions (type or recovered raw body)
  differ consume one of at most eight selection slots; definitions that are
  byte-identical do not;
* every legal choice of definitions is tried (at most ``2**D`` combos); a
  combo is accepted only when a complete candidate package passes the same
  whole-package verification.  The first feasible combo in a fixed order is
  published, which makes the result deterministic for identical ordered
  inputs and limits, independent of the read chunk size;
* publication reuses the CLI's cooperative lock, ``.part`` staging, readback
  verification and atomic replace semantics.
"""
import hashlib
import io
import os
import stat
import time

from .codec import (ENTRY, FOOT, HEADER, CodecError, Limits, raw_body)
from .stream import Decoder, read_exact

MAX_DIFFERING_OVERLAPS = 8
MERGE_STAGING_BYTES = 32 << 20


def _deadline(limits, deadline):
    return time.monotonic() + limits.seconds if deadline is None else deadline


def verify_source(path, label, limits, deadline):
    """Run the existing full-pack verification, retaining raw definitions.

    Returns ``(records, table, info)`` where ``records[id] = (kind, body)`` is
    the recovered original GOR1 body and ``table[id]`` is the Session directory
    tuple with the absolute record span inside the source file.  Any
    ``CodecError`` is re-labelled with the input label/path while preserving
    the verifier category and zero-based offset that standalone ``verify``
    would report.
    """
    records = {}

    def receiver(glyph_id, kind, body):
        records[glyph_id] = (kind, body)

    session = Decoder(receiver=receiver, limits=limits, deadline=deadline)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            source = os.fdopen(fd, 'rb', buffering=0)
        except BaseException:
            os.close(fd)
            raise
        with source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise CodecError('source_type', label)
            if info.st_size > limits.input_bytes:
                raise CodecError('limit_input', label, limits.input_bytes)
            from .cli import chunks
            for block in chunks(source, limits, deadline, 'pack'):
                session.feed(block)
            session.finish()
        return records, dict(session.table), info
    except CodecError as exc:
        raise CodecError(exc.category, f'{label} {path}', exc.offset) from exc
    except OSError as exc:
        raise CodecError('io', f'{label} {path}') from exc
    finally:
        session.close()


def expansion_body(glyph_id, records, limits, deadline):
    """Expand one ID from retained raw definitions; return canonical GOR body."""
    from .codec import Budget, expand
    budget = Budget(limits, 'merge', deadline)

    def load(key):
        kind, body = records[key]
        return kind, body, 0

    ends, points = expand(glyph_id, load, budget, records)
    return raw_body(ends, points)


def assemble_pack(order, picks, readers, budget):
    """Copy verified record spans verbatim and build directory plus tail.

    ``order`` is the ascending list of output IDs; ``picks[id]`` is
    ``(label, table_entry)`` and ``readers[label]`` is a seekable binary file
    for that source.  Record bytes are copied through the bounded
    ``read_exact`` path so every read request respects ``limits.chunk``.
    """
    header = HEADER.pack(b'GOC1', 1, 0, len(order))
    out = bytearray(header)
    directory = bytearray()
    for glyph_id in order:
        label, entry = picks[glyph_id]
        _kind, _stored, _length, _source, start, span = entry
        reader = readers[label]
        reader.seek(start, os.SEEK_SET)
        record = read_exact(reader, span, start, budget)
        record_start = len(out)
        if len(record) != span or record[:4] != glyph_id.to_bytes(4, 'little'):
            raise CodecError('directory', 'merge', start)
        out.extend(record)
        directory.extend(ENTRY.pack(glyph_id, record_start, span))
    directory_start = len(out)
    out.extend(directory)
    footer_prefix = FOOT.pack(b'GOCE', directory_start, len(directory))
    directory_digest = hashlib.sha256(header + bytes(directory) + footer_prefix).digest()
    pack_digest = hashlib.sha256(bytes(out) + footer_prefix + directory_digest).digest()
    out.extend(footer_prefix)
    out.extend(directory_digest)
    out.extend(pack_digest)
    return bytes(out)


def candidate_verifies(candidate, limits, deadline):
    """Run the unchanged whole-package Decoder over a candidate package."""
    from .cli import run_session
    return run_session(Decoder, io.BytesIO(candidate), limits, deadline)


def merge_files(left, right, output, *, limits=None, deadline=None, barrier=None):
    """Merge two GOC1 files and atomically publish one standard GOC1 v1 file."""
    from .cli import publication, run_session, verify_output
    limits = limits if limits is not None else Limits()
    deadline = _deadline(limits, deadline)
    left = os.path.abspath(os.fspath(left))
    right = os.path.abspath(os.fspath(right))
    output = os.fspath(output)

    left_records, left_table, left_info = verify_source(left, 'left', limits, deadline)
    right_records, right_table, right_info = verify_source(right, 'right', limits, deadline)

    left_ids = set(left_records)
    right_ids = set(right_records)
    overlaps = sorted(left_ids & right_ids)
    union_ids = sorted(left_ids | right_ids)

    # Semantic equality: expanded outline (boundaries/order/coords/flags).
    for glyph_id in overlaps:
        sig_left = expansion_body(glyph_id, left_records, limits, deadline)
        sig_right = expansion_body(glyph_id, right_records, limits, deadline)
        if sig_left != sig_right:
            raise CodecError('merge_conflict', f'merge id={glyph_id}')

    # Selection variables are exactly the overlaps whose original definition
    # (type or recovered raw body) differs; identical defs are fixed.
    variable_ids = [gid for gid in overlaps
                    if left_records[gid] != right_records[gid]]
    differing = len(variable_ids)
    if differing > MAX_DIFFERING_OVERLAPS:
        raise CodecError('merge_quota',
                         f'merge differing_overlaps={differing} '
                         f'max={MAX_DIFFERING_OVERLAPS}')
    if len(union_ids) > limits.glyphs:
        raise CodecError('merge_unsat',
                         f'merge ids={len(union_ids)} limit_glyphs={limits.glyphs}')

    readers = {}
    try:
        try:
            readers['left'] = open(left, 'rb', buffering=0)
            readers['right'] = open(right, 'rb', buffering=0)
        except OSError as exc:
            raise CodecError('io', 'merge') from exc
        assembly_budget = None
        chosen = None
        last_error = None
        combos = 1 << differing
        for mask in range(combos):
            choice = {gid: (mask >> index) & 1
                      for index, gid in enumerate(variable_ids)}  # 0=left, 1=right
            picks = {}
            for glyph_id in union_ids:
                in_left = glyph_id in left_records
                in_right = glyph_id in right_records
                if in_left and in_right and glyph_id in choice:
                    if choice[glyph_id] == 1:
                        picks[glyph_id] = ('right', right_table[glyph_id])
                    else:
                        picks[glyph_id] = ('left', left_table[glyph_id])
                elif in_left:
                    picks[glyph_id] = ('left', left_table[glyph_id])
                else:
                    picks[glyph_id] = ('right', right_table[glyph_id])
            if assembly_budget is None:
                from .codec import Budget
                assembly_budget = Budget(limits, 'merge', deadline)
            try:
                candidate = assemble_pack(union_ids, picks, readers, assembly_budget)
                checked = candidate_verifies(candidate, limits, deadline)
            except CodecError as exc:
                # A shared deadline means the whole handoff is out of time;
                # do not misreport it as "no compliant combination".
                if exc.category == 'deadline':
                    raise
                last_error = exc
                continue
            chosen = dict(mask=mask, choice=choice, candidate=candidate,
                          checked=checked)
            break
        if chosen is None:
            if last_error is None:
                reason = 'unknown'
            elif last_error.offset is None:
                reason = last_error.category
            else:
                reason = f'{last_error.category} {last_error.offset}'
            raise CodecError('merge_unsat',
                             f'merge combos={combos} last={reason}')

        candidate = chosen['candidate']
        pack_sha = hashlib.sha256(candidate).hexdigest()
        selection = {str(gid): ('right' if chosen['choice'].get(gid, 0) else 'left')
                     for gid in variable_ids}

        with publication(output, left_info, deadline, barrier,
                         extra_source_infos=[right_info]) as dest:
            from .codec import Budget
            write_budget = Budget(limits, 'output', deadline)
            from .stream import write_all
            write_all(dest.write, candidate, write_budget, 'output')
            dest.seek(0, os.SEEK_SET)
            readback = run_session(Decoder, dest, limits, deadline,
                                   scratch_reserve=len(candidate))
            verify_output(dest, {'output_bytes': len(candidate),
                                 'output_sha256': pack_sha}, limits, deadline)
            if (readback['count'] != len(union_ids)
                    or readback['input_sha256'] != pack_sha
                    or readback['raw_sha256'] != chosen['checked']['raw_sha256']):
                raise CodecError('readback', 'output')

        return dict(scope='full', action='merge', count=len(union_ids),
                    left_count=len(left_records), right_count=len(right_records),
                    overlap_count=len(overlaps), differing_overlaps=differing,
                    overlap_quota=MAX_DIFFERING_OVERLAPS,
                    combinations=combos, chosen_mask=chosen['mask'],
                    selection=selection, output_bytes=len(candidate),
                    output_sha256=pack_sha,
                    raw_sha256=chosen['checked']['raw_sha256'])
    except OSError as exc:
        raise CodecError('io', 'output') from exc
    finally:
        for reader in readers.values():
            reader.close()
