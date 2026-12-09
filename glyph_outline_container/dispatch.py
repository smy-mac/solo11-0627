"""Offline distribution of a verified GOC1 pack into independent subpacks.

A delivery splits a stable source pack into one or two self-contained GOC1 v1
files.  Every requested glyph ID is assigned to exactly one subpack; all other
records in a subpack are transitive dependencies still required by assigned
compound glyphs and keep their original definitions.  Assigned compound glyphs
may instead be shipped as an equivalent simple outline of the same ID.

Both entry points validate and measure everything before any output is
published, so a failure or an interruption before publication leaves the
previously published batch untouched.  Re-running the same inputs and caps
produces the same assignment and the same subpack bytes, independent of the
read chunk size.
"""
import hashlib
import io
import json
import os
import stat
import time
from pathlib import Path

from .cli import publication, verify_output
from .codec import Budget, CodecError, Limits, RAW, components, compress, expand, raw_body
from .stream import Decoder, Encoder, glyph, write_all

MAX_CAP = 16 << 20
DISPATCH_FORMAT = 'GOC1-dispatch-v1'


def _check_params(ids, max_packs, transfer_cap, decode_cap):
    if (not isinstance(ids, (tuple, list)) or not 1 <= len(ids) <= 8
            or any(type(i) is not int or not 0 <= i <= 0xffffffff for i in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError('ids')
    if max_packs not in (1, 2):
        raise ValueError('max_packs')
    for name, value in (('transfer_cap', transfer_cap), ('decode_cap', decode_cap)):
        if type(value) is not int or not 0 < value <= MAX_CAP:
            raise ValueError(name)


def _read_regular(path, role, limits):
    """Read a stable regular file, applying the same checks as the CLI."""
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise CodecError('source_type', role)
            if info.st_size > limits.input_bytes:
                raise CodecError('limit_input', role, limits.input_bytes)
            with os.fdopen(fd, 'rb', buffering=0) as stream:
                chunks = []
                while True:
                    part = stream.read(limits.chunk)
                    if part is None:
                        raise CodecError('read_progress', role)
                    if not part:
                        break
                    chunks.append(part)
                return b''.join(chunks), info
        except CodecError:
            raise
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise CodecError('io', role) from exc


def _relabel(exc, role):
    raise CodecError(exc.category, role, exc.offset) from exc


def run_decoder(data, role, limits):
    """Full GOC1 validation; return the complete GOR1 stream and records."""
    output = io.BytesIO()
    records = {}

    def receive(glyph_id, kind, body):
        records[glyph_id] = (kind, bytes(body))

    session = Decoder(output.write, receive, limits=limits)
    try:
        for start in range(0, len(data), limits.chunk):
            session.feed(data[start:start + limits.chunk])
        info = session.finish()
    except CodecError as exc:
        _relabel(exc, role)
    finally:
        session.close()
    return output.getvalue(), records, info


def run_encoder(gor, limits):
    output = io.BytesIO()
    session = Encoder(output.write, limits=limits)
    try:
        for start in range(0, len(gor), limits.chunk):
            session.feed(gor[start:start + limits.chunk])
        info = session.finish()
    finally:
        session.close()
    return output.getvalue(), info


def _payload(kind, body, limits):
    if kind == 1:
        return body
    return bytes(compress(body, 0, Budget(limits, 'source')))


def _flatten(glyph_id, records, limits):
    """Equivalent simple body for a compound glyph, using the production expander."""
    budget = Budget(limits, 'source')

    def load(key):
        kind, body = records[key]
        return kind, body, 0

    ends, points = expand(glyph_id, load, budget, records)
    return raw_body(ends, points)


def _closure(glyph_id, records, limits):
    """Ordered transitive dependency IDs of an original compound record."""
    budget = Budget(limits, 'source')
    seen, order = set(), []

    def walk(key):
        kind, body = records[key]
        if kind != 1:
            return
        for _, edge in components(body, 0, budget, charge=False):
            ref = edge[0]
            if ref not in seen:
                seen.add(ref)
                order.append(ref)
                walk(ref)

    walk(glyph_id)
    return order


def _sizes(plan, payload_cache, limits):
    """Modeled GOR1 and GOC1 byte counts, enforcing v1 structural limits."""
    gor_bytes = 8
    goc_bytes = 10 + 80 + 16 * len(plan)
    for glyph_id, (kind, body) in plan.items():
        payload = payload_cache[(kind, body)]
        if len(payload) > limits.payload:
            return None
        gor_bytes += 5 + len(body)
        goc_bytes += 13 + len(payload)
    if gor_bytes > limits.input_bytes or goc_bytes > limits.input_bytes:
        return None
    return goc_bytes, gor_bytes


def _search(requested, records, max_packs, transfer_cap, decode_cap, limits,
            choices, closures, payload_cache):
    """Exhaustive, order-fixed enumeration of the allowed delivery space."""
    count = len(requested)
    spans = tuple(range(len(options)) for options in choices)

    def representations():
        # Nested product of per-glyph representation choices, fixed order.
        picked = [0] * count

        def generate(position):
            if position == count:
                yield tuple(picked)
                return
            for option in spans[position]:
                picked[position] = option
                yield from generate(position + 1)

        yield from generate(0)

    for packs_count in range(1, max_packs + 1):
        for assignment in _assignments(packs_count, count):
            for representation in representations():
                plans = [dict() for _ in range(packs_count)]
                feasible = True
                for position, glyph_id in enumerate(requested):
                    pack_index = assignment[position]
                    kind, body = choices[position][representation[position]]
                    plan = plans[pack_index]
                    if glyph_id in plan and plan[glyph_id] != (kind, body):
                        feasible = False
                        break
                    plan[glyph_id] = (kind, body)
                    if representation[position] == 0 and kind == 1:
                        for dep in closures[position]:
                            dep_record = records[dep]
                            if dep in plan and plan[dep] != dep_record:
                                feasible = False
                                break
                            plan[dep] = dep_record
                        if not feasible:
                            break
                if not feasible:
                    continue
                measured = [_sizes(plan, payload_cache, limits) for plan in plans]
                if any(size is None for size in measured):
                    continue
                if all(goc <= transfer_cap and gor <= decode_cap
                       for goc, gor in measured):
                    return packs_count, assignment, representation, plans
    return None


def _assignments(packs_count, count):
    """Canonical onto assignments: every pack index is used, lexicographic order."""
    values = range(packs_count)
    picked = [0] * count

    def generate(position):
        if position == count:
            if set(picked) == set(values):
                yield tuple(picked)
            return
        for value in values:
            picked[position] = value
            yield from generate(position + 1)

    yield from generate(0)


def _assemble_gor(plan):
    data = [RAW.pack(b'GOR1', len(plan))]
    for glyph_id in sorted(plan):
        kind, body = plan[glyph_id]
        data.append(glyph_id.to_bytes(4, 'little') + bytes([kind]) + body)
    return b''.join(data)


def _publish(path, data, source_info, deadline, limits):
    with publication(path, source_info, deadline, None) as dest:
        write_all(dest.write, data, Budget(limits, 'output', deadline))
        verify_output(dest, dict(output_bytes=len(data),
                                 output_sha256=hashlib.sha256(data).hexdigest()),
                      limits, deadline)


def distribute(source, out_dir, ids, max_packs, transfer_cap, decode_cap, *,
               limits=None, barrier=None):
    """Split ``source`` GOC1 into capacity-bounded subpacks published in ``out_dir``."""
    limits = Limits() if limits is None else limits
    _check_params(ids, max_packs, transfer_cap, decode_cap)
    requested = tuple(ids)
    deadline = time.monotonic() + limits.seconds
    out_dir = Path(out_dir)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        if not stat.S_ISDIR(os.stat(out_dir).st_mode):
            raise CodecError('target_type', 'output')
    except CodecError:
        raise
    except FileExistsError as exc:
        raise CodecError('target_type', 'output') from exc
    except OSError as exc:
        raise CodecError('io', 'output') from exc
    data, source_info = _read_regular(source, 'source', limits)
    _, records, _ = run_decoder(data, 'source', limits)
    if any(glyph_id not in records for glyph_id in requested):
        raise CodecError('glyph_missing', 'source')

    payload_cache = {}
    choices = []
    closures = []
    for position, glyph_id in enumerate(requested):
        kind, body = records[glyph_id]
        options = [records[glyph_id]]
        if kind == 1:
            try:
                flat_body = _flatten(glyph_id, records, limits)
                if len(flat_body) <= limits.input_bytes:
                    options.append((0, flat_body))
            except CodecError:
                pass  # Expansion cannot fit v1 limits: original form is the only option.
        choices.append(options)
        closures.append(_closure(glyph_id, records, limits) if kind == 1 else [])

    def cached_payload(kind, body):
        key = (kind, body)
        if key not in payload_cache:
            payload_cache[key] = _payload(kind, body, limits)
        return payload_cache[key]

    # Prime original records (known-valid source data) and representations that
    # survive the v1 per-glyph limits; an unrepresentable flatten option is
    # simply dropped here, matching the option filtering above.
    for record in records.values():
        cached_payload(*record)
    viable_choices = []
    for options in choices:
        viable = []
        for option in options:
            try:
                cached_payload(*option)
                viable.append(option)
            except CodecError:
                if option == options[0]:
                    raise
        viable_choices.append(viable)
    choices = viable_choices

    solution = _search(requested, records, max_packs, transfer_cap, decode_cap,
                       limits, choices, closures, payload_cache)
    if solution is None:
        raise CodecError('capacity', 'source')
    packs_count, assignment, representation, plans = solution

    delivered = []
    subpack_files = []
    for pack_index in range(packs_count):
        plan = plans[pack_index]
        gor = _assemble_gor(plan)
        goc, _ = run_encoder(gor, limits)
        restored, sub_records, _ = run_decoder(goc, 'subpack', limits)
        if restored != gor:
            raise CodecError('readback', 'subpack')
        if len(goc) > transfer_cap or len(restored) > decode_cap:
            raise CodecError('capacity', 'subpack')
        assigned = [requested[pos] for pos in range(len(requested))
                    if assignment[pos] == pack_index]
        for glyph_id in assigned:
            expected, _ = glyph(io.BytesIO(data), glyph_id, limits=limits,
                                deadline=deadline)
            actual, _ = glyph(io.BytesIO(goc), glyph_id, limits=limits,
                              deadline=deadline)
            if actual != expected:
                raise CodecError('readback', 'subpack')
        delivered.append(dict(assigned=assigned, plan=plan, goc=goc, gor=restored,
                              records=sub_records))
        subpack_files.append(Path(out_dir) / f'subpack-{pack_index}.goc')

    # Everything is built, fully verified and within both caps: publish now.
    if barrier is not None:
        barrier(deadline)
    manifest = dict(format=DISPATCH_FORMAT,
                    source_sha256=hashlib.sha256(data).hexdigest(),
                    transfer_cap=transfer_cap, decode_cap=decode_cap,
                    packs=[])
    for pack_index, item in enumerate(delivered):
        path = subpack_files[pack_index]
        _publish(path, item['goc'], source_info, deadline, limits)
        manifest['packs'].append(dict(
            index=pack_index, file=path.name, ids=item['assigned'],
            transfer_bytes=len(item['goc']), decode_bytes=len(item['gor']),
            sha256=hashlib.sha256(item['goc']).hexdigest()))
    manifest['assignments'] = {str(glyph_id): assignment[pos]
                               for pos, glyph_id in enumerate(requested)}
    text = json.dumps(manifest, sort_keys=True).encode('utf-8') + b'\n'
    _publish(Path(out_dir) / 'dispatch.json', text, source_info, deadline, limits)
    return manifest


def receive(pack, output, ids, transfer_cap, decode_cap, *, limits=None,
            barrier=None):
    """Validate one subpack and publish its GOR1 definition stream atomically."""
    limits = Limits() if limits is None else limits
    _check_params(ids, max_packs=1, transfer_cap=transfer_cap, decode_cap=decode_cap)
    requested = tuple(ids)
    deadline = time.monotonic() + limits.seconds
    data, pack_info = _read_regular(pack, 'subpack', limits)
    # Full-pack validation first: a bad footer must fail before any publication
    # even when the wanted records were already seen in the stream.
    gor, records, info = run_decoder(data, 'subpack', limits)
    if len(data) > transfer_cap:
        raise CodecError('capacity', 'subpack')
    if len(gor) > decode_cap:
        raise CodecError('capacity', 'subpack')
    missing = [glyph_id for glyph_id in requested if glyph_id not in records]
    if missing:
        raise CodecError('glyph_missing', 'subpack')
    if barrier is not None:
        barrier(deadline)
    _publish(output, gor, pack_info, deadline, limits)
    return dict(scope='full', count=info['count'], transfer_bytes=len(data),
                decode_bytes=len(gor), ids=list(requested),
                output_sha256=hashlib.sha256(gor).hexdigest())
