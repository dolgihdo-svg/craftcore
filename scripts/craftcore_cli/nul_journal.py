"""Bounded, hash-linked NUL lifecycle evidence. Readers never repair or lock."""
from __future__ import annotations
import os
import re
import uuid
from .common import Refusal, digest, encoded, parse_json, read_file, secure
from .install import directory, new_file

FORMAT = 'craftcore-nul-journal-v2'
TERMINAL = {'removed_preserved', 'adopted', 'purged'}
EVENTS = {'authorized', 'preflight_verified', 'shutdown_intent', 'applications_stopped',
          'runtime_removal', 'deregistration', 'application_removal', 'verification',
          'intent', 'command', 'result', 'blocked', 'partial', 'unknown_outcome', 'data_removal', *TERMINAL}
COMPONENTS = {'plan.json', 'baseline.json', 'preservation.json', 'descriptor.json', 'adoption.json'}
LIMIT = 64 * 1024 * 1024
MAX_EVENTS = 500000


def operation_id(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{32}', value):
        raise Refusal('Invalid lifecycle operation ID.')
    return value


def root(layout):
    return layout.state / 'lifecycle'


def read_component(path):
    return parse_json(read_file(path, LIMIT, protected=True, mode=0o600))


def read(layout, ident):
    ident = operation_id(ident)
    base = root(layout) / ident
    secure(root(layout), directory=True, mode=0o700)
    secure(base, directory=True, mode=0o700)
    names = sorted(p.name for p in base.iterdir())
    events = [n for n in names if re.fullmatch('[0-9]{8}.json', n)]
    if not events or len(events) > MAX_EVENTS or set(names) - set(events) - COMPONENTS:
        raise Refusal('Incomplete or unknown lifecycle journal; preserve evidence.')
    plan_raw = read_file(base / 'plan.json', LIMIT, protected=True, mode=0o600)
    baseline_raw = read_file(base / 'baseline.json', LIMIT, protected=True, mode=0o600)
    plan = parse_json(plan_raw)
    from .nul_inventory import fingerprint
    if not isinstance(plan, dict) or not isinstance(parse_json(baseline_raw), dict):
        raise Refusal('Unsupported lifecycle plan/baseline envelope.')
    is_purge = plan.get('operation') == 'purge'
    if plan.get('format') == 'craftcore-uninstall-plan-v1' and not is_purge:
        raise Refusal('R1 v1 scope requires its original verified executor; selective-v2 never migrates approved evidence.')
    baseline = parse_json(baseline_raw)
    if is_purge:
        if plan.get('policy') == 'ownership-purge-v1':
            raise Refusal('Strict Purge v1 requires its original verified executor; selective Purge never migrates approved scope.')
        from .purge import envelopes
        valid = envelopes(plan, baseline)
    else:
        valid = (plan.get('format') == 'craftcore-uninstall-plan-v2' and plan.get('policy') == 'selective-preserve-v2'
                 and baseline.get('format') == 'craftcore-nul-baseline-v2' and baseline.get('policy') == plan['policy']
                 and plan.get('operation') in {'uninstall', 'adopt'})
    if (not valid
            or any(not isinstance(plan.get(k), list) for k in ('residuals', 'containing_directories', 'preexisting_absent'))
            or plan.get('plan_id') != fingerprint(plan, baseline.get('plan_proofs', {}))):
        raise Refusal('Lifecycle plan identity is damaged or unsupported.')
    previous, records, pending, done = None, [], None, set()
    for i, name in enumerate(events):
        if name != f'{i:08d}.json':
            raise Refusal('Missing lifecycle journal component.')
        raw = read_file(base / name, 65536, protected=True, mode=0o600)
        rec = parse_json(raw)
        if (set(rec) != {'format', 'operation_id', 'sequence', 'previous', 'plan_sha256', 'baseline_sha256', 'event', 'payload'}
                or rec['format'] != FORMAT or rec['operation_id'] != ident or type(rec['sequence']) is not int
                or rec['sequence'] != i or rec['previous'] != previous
                or rec['plan_sha256'] != digest(plan_raw) or rec['baseline_sha256'] != digest(baseline_raw)
                or rec['event'] not in EVENTS or not isinstance(rec['payload'], dict)
                or not is_purge and rec['event'] in {'data_removal', 'purged'}):
            raise Refusal('Damaged or unsupported lifecycle journal.')
        payload, event = rec['payload'], rec['event']
        if event == 'intent':
            if pending is not None or type(payload.get('step')) is not int or payload['step'] in done:
                raise Refusal('Invalid lifecycle intent ordering.')
            pending = payload['step']
        if event == 'command' and pending is None:
            raise Refusal('Unbound lifecycle command guard.')
        if event == 'result':
            if payload.get('step') != pending or pending is None:
                raise Refusal('Unbound lifecycle result.')
            done.add(pending)
            pending = None
        if event in TERMINAL and pending is not None:
            raise Refusal('Unsettled lifecycle effect cannot be terminal.')
        previous = digest(raw)
        records.append(rec)
    approval = records[0]
    if (approval['event'] != 'authorized' or approval['payload'].get('plan_id') != plan['plan_id']
            or approval['payload'].get('scope_id') != plan['scope_id']):
        raise Refusal('Lifecycle approval binding missing.')
    for name in ('preservation.json', 'descriptor.json', 'adoption.json'):
        refs = [e['payload'][name] for e in records if name in e['payload']]
        if refs and (not (base / name).exists() or digest(read_file(base / name, LIMIT, protected=True, mode=0o600)) != refs[-1]):
            raise Refusal('Lifecycle evidence component missing or changed.')
    if records[-1]['event'] == 'removed_preserved' and not (base / 'descriptor.json').exists():
        raise Refusal('Preserved-state descriptor missing.')
    if records[-1]['event'] == 'adopted' and not (base / 'adoption.json').exists():
        raise Refusal('Adoption record missing.')
    if is_purge:
        from .purge import validate_records
        validate_records(plan, baseline, records)
        if records[-1]['event'] == 'purged' and ('descriptor.json' not in records[-1]['payload'] or not (base/'descriptor.json').exists()):
            raise Refusal('Purge terminal descriptor missing.')
    return plan, records


def journals(layout):
    base = root(layout)
    if not base.exists() and not base.is_symlink():
        return []
    secure(base, directory=True, mode=0o700)
    result = []
    for path in sorted(base.iterdir()):
        if path.name in ('tools', 'admission'):
            secure(path, directory=True, mode=0o700)
            continue
        if path.name == 'startup-intent.json':
            secure(path, mode=0o600)
            continue
        plan, records = read(layout, path.name)
        result.append((path.name, plan, records))
    return result


def interlock(layout, *, active=None, allow_preserved=False):
    for ident, plan, events in journals(layout):
        if ident == active:
            continue
        stage = events[-1]['event']
        if stage not in TERMINAL:
            raise Refusal('Incomplete NUL operation ' + ident + '; use the official CLI uninstall --verify ' + ident +
                          ' / --resume with its original plan. No automatic repair.')
        if stage in {'removed_preserved', 'purged'} and not allow_preserved:
            raise Refusal('Preserved state from NUL operation ' + ident +
                          '; ordinary Install/Backup/Upgrade/Rollback refused. Controlled reuse/fresh requires U2.')
    startup = root(layout)/'startup-intent.json'
    if startup.exists() or startup.is_symlink():
        intent = parse_json(read_file(startup,65536,protected=True,mode=0o600))
        if intent.get('status') != 'completed' and intent.get('operation_id') != active:
            raise Refusal('Unsettled APP startup intent; preserve original lifecycle evidence.')


class Journal:
    def __init__(self, layout, ident, *, opening=True):
        self.layout, self.ident = layout, operation_id(ident)
        self.path = root(layout) / self.ident
        if opening:
            self.plan, self.events = read(layout, ident)
        else:
            self.plan, self.events = None, []
        self.plan_hash = digest(read_file(self.path / 'plan.json', LIMIT, protected=True, mode=0o600)) if opening else None
        self.baseline_hash = digest(read_file(self.path / 'baseline.json', LIMIT, protected=True, mode=0o600)) if opening else None
        self.sequence = len(self.events)
        self.previous = digest(read_file(self.path / f'{self.sequence-1:08d}.json', 65536, protected=True, mode=0o600)) if self.sequence else None

    @classmethod
    def create(cls, layout, plan, approval, baseline):
        if plan.get('operation') == 'purge':
            from .purge import envelopes, validate_records
            valid = envelopes(plan, baseline)
            validate_records(plan, baseline, [dict(event='authorized', payload=approval)])
        else:
            valid = (plan.get('format') == 'craftcore-uninstall-plan-v2' and plan.get('policy') == 'selective-preserve-v2'
                     and baseline.get('format') == 'craftcore-nul-baseline-v2' and baseline.get('policy') == plan['policy']
                     and plan.get('operation') in {'uninstall', 'adopt'})
        if not valid:
            raise Refusal('Unsupported plan/baseline policy; no journal created.')
        if len(encoded(plan)) > LIMIT or len(encoded(baseline)) > LIMIT:
            raise Refusal('Exact lifecycle evidence exceeds bounds; no journal created.')
        directory(root(layout), 0o700)
        ident = uuid.uuid4().hex
        directory(root(layout) / ident, 0o700)
        obj = cls(layout, ident, opening=False)
        obj.plan = plan
        new_file(obj.path / 'plan.json', encoded(plan), 0o600)
        new_file(obj.path / 'baseline.json', encoded(baseline), 0o600)
        obj.plan_hash = digest(encoded(plan))
        obj.baseline_hash = digest(encoded(baseline))
        obj.append('authorized', dict(approval, plan_id=plan['plan_id'], scope_id=plan['scope_id']))
        return obj

    def append(self, event, payload=None):
        if event not in EVENTS or self.sequence >= MAX_EVENTS:
            raise Refusal('Unsupported lifecycle event or event limit.')
        rec = dict(format=FORMAT, operation_id=self.ident, sequence=self.sequence, previous=self.previous,
                   plan_sha256=self.plan_hash, baseline_sha256=self.baseline_hash,
                   event=event, payload=payload or {})
        if self.plan['operation'] == 'purge':
            from .purge import validate_records
            validate_records(self.plan, self.baseline(), [*self.events, rec])
        elif event in {'data_removal', 'purged'}:
            raise Refusal('Purge event cannot mutate an ordinary Uninstall journal.')
        raw = encoded(rec)
        if len(raw) > 65536:
            raise Refusal('Lifecycle event exceeds limit.')
        new_file(self.path / f'{self.sequence:08d}.json', raw, 0o600)
        self.sequence += 1
        self.previous = digest(raw)
        self.events.append(rec)
        return rec

    def component(self, name, value):
        if name not in COMPONENTS - {'plan.json', 'baseline.json'}:
            raise Refusal('Unknown lifecycle component.')
        raw = encoded(value)
        if len(raw) > LIMIT:
            raise Refusal('Lifecycle component exceeds limit.')
        path = self.path / name
        if path.exists() or path.is_symlink():
            if read_file(path, LIMIT, protected=True, mode=0o600) != raw:
                raise Refusal('Interrupted lifecycle component differs; preserve evidence.')
        else:
            new_file(path, raw, 0o600)
        return digest(raw)

    def baseline(self):
        return read_component(self.path / 'baseline.json')
