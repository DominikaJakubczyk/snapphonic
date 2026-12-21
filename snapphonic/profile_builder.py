import hashlib
import json
import math
import os
import shutil
import statistics
import time
import uuid
from collections import defaultdict
from pathlib import Path

from . import manual_map
from .acoustic import DeviceModel, MOTORS, NOTES, Reference, hz
from .engine import MAP_METHOD, MAP_SCHEMA, PROFILE_DIR
from .loudness import LoudnessReference
from .spectrum import measure, measure_tone

REPEATS = 2
SCHEMA_VERSION = 4
MIN_PLAYABLE_NOTES = 8
STAGES = ('solo_z', 'solo_a', 'solo_b')
QUALITY = {'min_repeats': REPEATS, 'max_tone_spread': .12, 'max_rms_spread': .35,
           'min_tone_snr_db': 10., 'max_pitch_cents': 12., 'min_level_ratio': 1.05, 'min_rms_ratio': .9}


def scan_header(reference, xy_cap):
    return {'reference': {'id': reference.identity, 'version': reference.version, 'sha256': reference.digest},
            'loudness_reference': LoudnessReference.load().identity(),
            'xy_cap': xy_cap, 'plan': reference.plan(xy_cap)}


def _spread(values):
    median = statistics.median(values)
    return (max(values) - min(values)) / max(median, 1e-9)


def _pitch_limit(note):
    return max(QUALITY['max_pitch_cents'], 1200 * math.log2((hz(note) + .2) / hz(note)))


def _cents(note, frequency):
    return abs(1200 * math.log2(frequency / hz(note))) if frequency > 0 else math.inf


def _point(note, level, group):
    tones = [item['tone_rms'] for item in group]
    levels = [item['rms'] for item in group]
    pitch = max(_cents(note, item['tone_hz']) for item in group)
    return {'level': level, 'accel': None, 'rms': round(statistics.median(levels), 2),
            'tone_rms': round(statistics.median(tones), 2),
            'tone_snr_db': round(min(item['tone_snr_db'] for item in group), 2),
            'spread': round(_spread(levels), 4), 'tone_spread': round(_spread(tones), 4),
            'pitch_cents': round(pitch, 3) if math.isfinite(pitch) else None, 'thd': round(statistics.median(item['thd'] for item in group), 4),
            'repeats': len(group), 'sources': [item['name'] for item in group]}


def _note_record(note, low, high):
    reasons = []
    for point in (low, high):
        if point['repeats'] < QUALITY['min_repeats']:
            reasons.append('repeats')
        elif point['tone_rms'] <= 0:
            reasons.append('no_tone')
        elif point['tone_spread'] > QUALITY['max_tone_spread']:
            reasons.append('spread')
        elif point['spread'] > QUALITY['max_rms_spread']:
            reasons.append('spread')
        elif point['tone_snr_db'] < QUALITY['min_tone_snr_db']:
            reasons.append('signal_too_weak')
        elif point['pitch_cents'] is None or point['pitch_cents'] > _pitch_limit(note):
            reasons.append('pitch')
    if not reasons and (high['tone_rms'] <= low['tone_rms'] * QUALITY['min_level_ratio']
                        or high['rms'] < low['rms'] * QUALITY['min_rms_ratio']):
        reasons.append('nonmonotonic')
    return {'status': 'rejected' if reasons else 'ok', 'reason': reasons[0] if reasons else None,
            'min': low, 'max': high}


def _load(scan_dir, printer_serial, run_id):
    groups = defaultdict(list)
    for path in sorted(Path(scan_dir).glob('gc_*.json')):
        measurement = json.loads(path.read_text(encoding='utf-8'))
        csv_path = path.with_suffix('.csv')
        if (measurement.get('printer_serial') != printer_serial or measurement.get('run_id') != run_id
                or not csv_path.is_file() or csv_path.is_symlink()
                or csv_path.stat().st_size > 2_000_000
                or hashlib.sha256(csv_path.read_bytes()).hexdigest() != measurement.get('csv_sha256')):
            raise ValueError('Unverified raw LIS2DW capture: ' + path.name)
        note, motor, level = measurement['note'], measurement['motor'], measurement['level']
        if (type(note) is not int or not 28 <= note <= 65 or motor not in MOTORS
                or not all(type(value) in (float, int) and math.isfinite(value)
                           for value in (level, measurement['rms'], measurement['hz'], measurement['thd'],
                                         measurement['tone_rms'], measurement['tone_snr_db'],
                                         measurement['tone_hz']))
                or not 0 < level <= 1 or measurement.get('zlevel') != 0 or measurement.get('phase') != 1
                or measurement['rms'] < 0 or measurement['hz'] <= 0 or measurement['thd'] < 0
                or type(measurement.get('repeat')) is not int or not 0 <= measurement['repeat'] < REPEATS
                or type(measurement.get('samples')) is not int or measurement['samples'] < 150):
            raise ValueError('Invalid LIS2DW measurement: ' + path.name)
        key = (motor, note, level)
        if any(item['repeat'] == measurement['repeat'] for item in groups[key]):
            raise ValueError('Duplicate calibration repeat: ' + path.name)
        if measurement['tone_rms'] > 0:
            tone = measure_tone(csv_path, hz(note))
            if (abs(tone['tone_rms'] - measurement['tone_rms']) > max(1, measurement['tone_rms'] * .02)
                    or tone['tone_bursts'] != measurement['tone_bursts']):
                raise ValueError('LIS2DW tone analysis does not match the recorded CSV: ' + path.name)
        if measurement['repeat'] == 0:
            computed = measure(csv_path, hz(note))
            if (computed['samples'] != measurement['samples']
                    or abs(computed['rms'] - measurement['rms']) > max(1, measurement['rms'] * .01)
                    or abs(computed['hz'] - measurement['hz']) > .5
                    or abs(computed['thd'] - measurement['thd']) > .02):
                raise ValueError('LIS2DW analysis does not match the recorded CSV: ' + path.name)
        groups[key].append({**measurement, 'name': path.name})
    return groups


def build(scan_dir, printer_serial, output_dir=PROFILE_DIR):
    scan_dir, output_dir = Path(scan_dir), Path(output_dir)
    report = json.loads((scan_dir / 'scan.json').read_text(encoding='utf-8'))
    if (not printer_serial or report.get('printer_serial') != printer_serial
            or report.get('state') != 'measurements_completed'
            or any(report.get('stages', {}).get(stage) != 'completed' for stage in STAGES)):
        raise ValueError('Individual calibration measurements are incomplete or belong to another U1')
    run_id = report.get('run_id')
    if not isinstance(run_id, str) or len(run_id) != 32 or any(ch not in '0123456789abcdef' for ch in run_id):
        raise ValueError('Invalid individual calibration run identifier')
    reference = Reference.load()
    xy_cap = report.get('xy_cap')
    if type(xy_cap) not in (int, float) or not 1500 <= xy_cap <= 18500:
        raise ValueError('Invalid motion limit in the calibration report')
    if report.get('reference') != {'id': reference.identity, 'version': reference.version, 'sha256': reference.digest}:
        raise ValueError('Calibration was made with another acoustic reference')
    plan = reference.plan(xy_cap)
    if report.get('plan') != plan:
        raise ValueError('Calibration plan differs from the built-in acoustic reference')
    groups = _load(scan_dir, printer_serial, run_id)
    motors = {motor: {'notes': {}} for motor in MOTORS}
    for item in plan:
        motor, note = item['motor'], item['note']
        points = {}
        for name, level in (('min', item['min']), ('max', item['max'])):
            group = groups.get((motor, note, level), [])
            if len(group) < REPEATS:
                raise ValueError(f'Missing LIS2DW repeats for {motor}{note} at level {level}')
            points[name] = _point(note, level, sorted(group, key=lambda value: value['repeat']))
        points['min']['accel'] = round(_accel(motor, note, item['min']), 1)
        points['max']['accel'] = round(_accel(motor, note, item['max']), 1)
        motors[motor]['notes'][str(note)] = _note_record(note, points['min'], points['max'])
    profile = {
        'schema_version': SCHEMA_VERSION, 'printer_serial': printer_serial, 'run_id': run_id,
        'source': 'Two-level LIS2DW measurements of this U1 scaled to the built-in acoustic reference shape',
        'reference': report['reference'], 'loudness_reference': LoudnessReference.load().identity(),
        'xy_cap': xy_cap, 'repeats': REPEATS, 'quality_rules': QUALITY,
        'motors': motors,
        'summary': {motor: {'ok': sum(1 for record in data['notes'].values() if record['status'] == 'ok'),
                            'rejected': sum(1 for record in data['notes'].values() if record['status'] != 'ok'),
                            'planned': len(data['notes'])} for motor, data in motors.items()},
    }
    model = DeviceModel(reference, profile)
    if sum(1 for note in {item['note'] for item in plan} if any(model.playable(motor, note) for motor in MOTORS)) < MIN_PLAYABLE_NOTES:
        reasons = sorted({record['reason'] for data in motors.values() for record in data['notes'].values() if record['reason']})
        raise ValueError('Too few calibrated notes for an individual U1 profile: ' + ', '.join(reasons or ['unsupported']))
    install(profile, output_dir)
    return {'printer_serial': printer_serial, 'summary': profile['summary']}


def install(profile, output_dir=PROFILE_DIR):
    """Atomically make `profile` the active calibration. The previous one is archived, never deleted."""
    output_dir = Path(output_dir)
    if output_dir.is_symlink() or (output_dir.exists() and not output_dir.is_dir()):
        raise ValueError('Unsafe calibration storage')
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    history = output_dir.parent / 'calibration-history'
    if history.is_symlink() or (history.exists() and not history.is_dir()):
        raise ValueError('Unsafe calibration history storage')
    stage = output_dir.parent / ('.calibration-stage-' + uuid.uuid4().hex)
    stage.mkdir(mode=0o700)
    payloads = {'profile.json': json.dumps(profile, ensure_ascii=False, indent=2).encode()}
    payloads['PROFILE_SHA256SUMS'] = ''.join(hashlib.sha256(payload).hexdigest() + '  ' + name + '\n'
                                             for name, payload in payloads.items()).encode('ascii')
    archived = None
    try:
        for name, payload in payloads.items():
            with (stage / name).open('xb') as file:
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
        if output_dir.exists():
            history.mkdir(mode=0o700, exist_ok=True)
            archived = history / (time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8])
            os.replace(output_dir, archived)
        try:
            os.replace(stage, output_dir)
        except OSError:
            if archived is not None:
                os.replace(archived, output_dir)
            raise
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return archived


def _accel(motor, note, level):
    return (500. if motor == 'Z' else min(75 * hz(note), 18500.)) * level


# Map-max tuning (schema 5): every note of the Studio editor is played once at MAX, exactly the way the motor
# map plays it (the user's own map, the built-in map for notes the user did not set). Only MAX is measured:
# MIN and everything between come from the map, which is never modified.
MAP_NOTES = tuple(range(28, 85))
MAP_STAGE = 'max_scan'
MAP_QUALITY = {'min_repeats': REPEATS, 'min_tone_snr_db': 10., 'max_pitch_cents': 35., 'max_rms_spread': .5,
               'min_ok_notes': MIN_PLAYABLE_NOTES}


def mix_label(motors):
    return ''.join(sorted(motors, key='ABZ'.index))


def map_plan(reference, xy_cap, serial=None):
    from .engine import _high_point, _point, motor_baseline
    baseline = motor_baseline(reference, serial, xy_cap)
    model = DeviceModel(reference, baseline)
    routes = model.equalize()['notes']
    settings = manual_map.user_settings()
    plan = []
    for note in MAP_NOTES:
        mapped = manual_map.entry(settings, note, baseline, reference) if settings else None
        if mapped is not None:
            motors, bounds = mapped
            plan.append({'note': note, 'motor': mix_label(motors),
                         'motors': {motor: list(bounds[motor]) for motor in motors},
                         'source': 'user', 'profile': manual_map.point(note, motors, bounds, 1.)})
            continue
        # The map cannot play this note (an invalid user entry): test what the engine plays instead.
        if note > NOTES[-1]:
            profile = _high_point(note)
        elif note in routes:
            profile = _point(note, routes[note])
        else:
            raise ValueError(f'No valid motor calibration for note {note}')
        plan.append({'note': note, 'motor': profile['motor'], 'motors': None, 'source': 'equal', 'profile': profile})
    return plan


def map_scan_header(reference, xy_cap, plan):
    return {'method': MAP_METHOD, 'map_sha256': manual_map.digest(manual_map.user_settings()),
            'reference': {'id': reference.identity, 'version': reference.version, 'sha256': reference.digest},
            'loudness_reference': LoudnessReference.load().identity(), 'xy_cap': xy_cap,
            'plan': [dict(note=item['note'], motor=item['motor'], motors=item['motors'], source=item['source'],
                          drive=item['profile']['level']) for item in plan]}


def _load_map(scan_dir, printer_serial, run_id, plan):
    expected = {item['note']: item['motor'] for item in plan}
    groups = defaultdict(list)
    for path in sorted(Path(scan_dir).glob('mx_*.json')):
        measurement = json.loads(path.read_text(encoding='utf-8'))
        csv_path = path.with_suffix('.csv')
        if (measurement.get('printer_serial') != printer_serial or measurement.get('run_id') != run_id
                or not csv_path.is_file() or csv_path.is_symlink()
                or csv_path.stat().st_size > 2_000_000
                or hashlib.sha256(csv_path.read_bytes()).hexdigest() != measurement.get('csv_sha256')):
            raise ValueError('Unverified raw LIS2DW capture: ' + path.name)
        note = measurement.get('note')
        if (type(note) is not int or note not in expected or measurement.get('motor') != expected[note]
                or not all(type(measurement.get(field)) in (float, int) and math.isfinite(measurement[field])
                           for field in ('rms', 'hz', 'thd', 'tone_rms', 'tone_snr_db', 'tone_hz'))
                or measurement['rms'] < 0 or measurement['hz'] <= 0 or measurement['thd'] < 0
                or type(measurement.get('repeat')) is not int or not 0 <= measurement['repeat'] < REPEATS
                or type(measurement.get('samples')) is not int or measurement['samples'] < 150):
            raise ValueError('Invalid LIS2DW measurement: ' + path.name)
        if any(item['repeat'] == measurement['repeat'] for item in groups[note]):
            raise ValueError('Duplicate calibration repeat: ' + path.name)
        if measurement['tone_rms'] > 0:
            tone = measure_tone(csv_path, hz(note))
            if (abs(tone['tone_rms'] - measurement['tone_rms']) > max(1, measurement['tone_rms'] * .02)
                    or tone['tone_bursts'] != measurement['tone_bursts']):
                raise ValueError('LIS2DW tone analysis does not match the recorded CSV: ' + path.name)
        if measurement['repeat'] == 0:
            computed = measure(csv_path, hz(note))
            if (computed['samples'] != measurement['samples']
                    or abs(computed['rms'] - measurement['rms']) > max(1, measurement['rms'] * .01)
                    or abs(computed['hz'] - measurement['hz']) > .5):
                raise ValueError('LIS2DW analysis does not match the recorded CSV: ' + path.name)
        groups[note].append({**measurement, 'name': path.name})
    return groups


def _map_status(note, point):
    if point['repeats'] < MAP_QUALITY['min_repeats']:
        return 'repeats'
    if point['tone_rms'] <= 0:
        return 'no_tone'
    if point['tone_snr_db'] < MAP_QUALITY['min_tone_snr_db']:
        return 'signal_too_weak'
    if point['pitch_cents'] is None or point['pitch_cents'] > max(MAP_QUALITY['max_pitch_cents'], _pitch_limit(note)):
        return 'pitch'
    if point['spread'] > MAP_QUALITY['max_rms_spread']:
        return 'spread'
    return None


def map_profile(printer_serial, run_id, report, notes):
    ok = sum(1 for record in notes.values() if record['status'] == 'ok')
    return {
        'schema_version': MAP_SCHEMA, 'method': MAP_METHOD, 'printer_serial': printer_serial, 'run_id': run_id,
        'source': 'MAX-only LIS2DW check of every editor note played with the motor map; MIN follows the map',
        'reference': report['reference'], 'loudness_reference': LoudnessReference.load().identity(),
        'map_sha256': report['map_sha256'], 'xy_cap': report['xy_cap'], 'repeats': REPEATS,
        'quality_rules': MAP_QUALITY, 'notes': notes,
        'summary': {'ok': ok, 'check': len(notes) - ok, 'planned': len(notes),
                    'user_notes': sum(1 for record in notes.values() if record['source'] == 'user')},
    }


def build_map(scan_dir, printer_serial, output_dir=PROFILE_DIR):
    scan_dir = Path(scan_dir)
    report = json.loads((scan_dir / 'scan.json').read_text(encoding='utf-8'))
    if (not printer_serial or report.get('printer_serial') != printer_serial
            or report.get('state') != 'measurements_completed' or report.get('method') != MAP_METHOD
            or report.get('stages', {}).get(MAP_STAGE) != 'completed'):
        raise ValueError('Individual calibration measurements are incomplete or belong to another U1')
    run_id = report.get('run_id')
    if not isinstance(run_id, str) or len(run_id) != 32 or any(ch not in '0123456789abcdef' for ch in run_id):
        raise ValueError('Invalid individual calibration run identifier')
    reference = Reference.load()
    if report.get('reference') != {'id': reference.identity, 'version': reference.version, 'sha256': reference.digest}:
        raise ValueError('Calibration was made with another acoustic reference')
    xy_cap = report.get('xy_cap')
    if type(xy_cap) not in (int, float) or not 1500 <= xy_cap <= 18500:
        raise ValueError('Invalid motion limit in the calibration report')
    plan = report.get('plan')
    if (not isinstance(plan, list) or [item.get('note') for item in plan] != list(MAP_NOTES)
            or not isinstance(report.get('map_sha256'), str)):
        raise ValueError('Calibration plan does not cover the editor notes')
    groups = _load_map(scan_dir, printer_serial, run_id, plan)
    notes = {}
    for item in plan:
        note = item['note']
        group = sorted(groups.get(note, []), key=lambda value: value['repeat'])
        if len(group) < REPEATS:
            raise ValueError(f'Missing LIS2DW repeats for note {note}')
        point = _point(note, 1., group)
        reason = _map_status(note, point)
        notes[str(note)] = {'motor': item['motor'], 'motors': item['motors'], 'source': item['source'], 'drive': item.get('drive'),
                            'max': point, 'status': 'check' if reason else 'ok', 'reason': reason}
    profile = map_profile(printer_serial, run_id, report, notes)
    if profile['summary']['ok'] < MAP_QUALITY['min_ok_notes']:
        reasons = sorted({record['reason'] for record in notes.values() if record['reason']})
        raise ValueError('Too few clear notes for an individual U1 profile: ' + ', '.join(reasons or ['unsupported']))
    install(profile, output_dir)
    return {'printer_serial': printer_serial, 'summary': profile['summary']}


def example_map_max_profile(printer_serial, run_id, xy_cap):
    """A complete map-max profile with ideal measurements (tests and documentation only)."""
    reference = Reference.load()
    notes = {}
    for item in map_plan(reference, xy_cap):
        point = {'level': 1., 'accel': None, 'rms': 100., 'tone_rms': 100., 'tone_snr_db': 40., 'spread': 0.,
                 'tone_spread': 0., 'pitch_cents': 0., 'thd': 0., 'repeats': REPEATS, 'sources': []}
        notes[str(item['note'])] = {'motor': item['motor'], 'motors': item['motors'], 'source': item['source'],
                                    'max': point, 'status': 'ok', 'reason': None}
    report = {**map_scan_header(reference, xy_cap, []), 'xy_cap': xy_cap}
    return map_profile(printer_serial, run_id, report, notes)
