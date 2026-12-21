import bisect
import hashlib
import json
import math
import os
import threading
import urllib.request
from pathlib import Path

from .acoustic import DeviceModel, LOUDNESS_LIMIT_DB, MOTORS, NOTES, Reference, hz
from .combination import describe as describe_combinations
from .loudness import LoudnessReference
from prototype.waveform import HIGH_LAST, HIGH_MIN_STEPS, HIGH_STEPS, note_waveform


DATA_DIR = Path(os.environ.get('SNAPPHONIC_DATA_DIR',
    str(Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'snapphonic' / 'projects')))
PROFILE_DIR = DATA_DIR.parent / 'calibration'


SERIAL_CACHE = {'value': None}


def device_serial():
    # The serial number of a U1 never changes while this service runs. Reading it once keeps
    # /api/v1/calibration fast, so Studio does not mistake a slow Moonraker answer for a missing tuning.
    if SERIAL_CACHE['value']:
        return SERIAL_CACHE['value']
    with urllib.request.urlopen('http://127.0.0.1:7125/machine/system_info', timeout=4) as response:
        serial = json.load(response)['result']['system_info']['product_info']['serial_number']
    if isinstance(serial, str) and serial:
        SERIAL_CACHE['value'] = serial
    return serial


PROFILE_FILE = 'profile.json'
PROFILE_SCHEMA = 4
# Map-max profiles: MAX of every editor note measured the way the motor map plays it (see profile_builder).
MAP_SCHEMA = 5
MAP_METHOD = 'map-max'
MODEL_LOCK = threading.Lock()
MODEL_CACHE = {'key': None, 'model': None}


def _profile_bytes(directory):
    manifest = directory / 'PROFILE_SHA256SUMS'
    file = directory / PROFILE_FILE
    if manifest.is_symlink() or not manifest.is_file() or file.is_symlink() or not file.is_file():
        raise ValueError('This printer requires individual Snapphonic calibration')
    checksums = {}
    for line in manifest.read_text(encoding='ascii').splitlines():
        digest, filename = line.split(maxsplit=1)
        if filename != PROFILE_FILE or filename in checksums or len(digest) != 64:
            raise ValueError('Invalid individual calibration manifest')
        checksums[filename] = digest
    if set(checksums) != {PROFILE_FILE}:
        raise ValueError('Incomplete individual calibration manifest')
    raw = file.read_bytes()
    if hashlib.sha256(raw).hexdigest() != checksums[PROFILE_FILE]:
        raise ValueError('Individual calibration checksum mismatch')
    return raw


def motor_baseline(reference, serial, xy_cap):
    history = PROFILE_DIR.parent / 'calibration-history'
    for directory in (PROFILE_DIR, *sorted(history.glob('*'), reverse=True)):
        if directory.is_symlink():
            continue
        try:
            profile = json.loads(_profile_bytes(directory))
        except (OSError, ValueError):
            continue
        if (isinstance(profile, dict) and profile.get('schema_version') == PROFILE_SCHEMA and profile.get('printer_serial') == serial
                and profile.get('reference', {}).get('sha256') == reference.digest
                and profile.get('xy_cap') == xy_cap and profile.get('motors')):
            return profile
    return {'motors': reference.nominal_motors(xy_cap), 'xy_cap': xy_cap}


def profiles(serial=None):
    identity = serial or device_serial()
    raw = _profile_bytes(PROFILE_DIR)
    reference = Reference.load()
    loudness = LoudnessReference.load()
    key = (hashlib.sha256(raw).hexdigest(), reference.digest, loudness.digest, identity)
    with MODEL_LOCK:
        if MODEL_CACHE['key'] == key:
            return MODEL_CACHE['model']
        own = json.loads(raw.decode('utf-8'))
        schema = own.get('schema_version')
        if schema not in (PROFILE_SCHEMA, MAP_SCHEMA) or schema == MAP_SCHEMA and own.get('method') != MAP_METHOD:
            raise ValueError('Calibration must be repeated with the current tuning method')
        if (not isinstance(identity, str) or not identity
                or own.get('printer_serial') != identity or not own.get('run_id')):
            raise ValueError('Calibration profile does not belong to this printer')
        if own.get('reference') != {'id': reference.identity, 'version': reference.version, 'sha256': reference.digest}:
            raise ValueError('Calibration must be repeated for the current built-in acoustic reference')
        if schema == MAP_SCHEMA:
            xy_cap = own.get('xy_cap')
            notes = own.get('notes')
            if (type(xy_cap) not in (int, float) or not 1500 <= xy_cap <= 18500 or not isinstance(notes, dict)
                    or set(notes) != {str(note) for note in range(28, 85)}
                    or any(not isinstance(record, dict) or record.get('status') not in ('ok', 'check')
                           for record in notes.values())):
                raise ValueError('Invalid map-max calibration profile')
            # The motor map plays every note; the engine keeps the reference shape for its own routing.
            model = DeviceModel(reference, motor_baseline(reference, identity, xy_cap), loudness)
            model.map_max = own
        else:
            model = DeviceModel(reference, own, loudness)
            model.map_max = None
        model.equalize()
        if model.map_max:
            for note, option in model.equalization['notes'].items():
                record = notes[str(note)]
                if (record.get('source') != 'equal' or record['status'] != 'ok'
                        or record['motor'] != option['motor'] or record.get('drive') != option['level']):
                    continue
                motor, level = option['motor'], option['level']
                prediction = model.predict(motor, note, level)
                curve = reference.curve(motor, note)
                expected = curve.at_vibration(model._x(motor, note, level)) * 10 ** (prediction['gain'] / 20)
                rms = record['max']['rms']
                if type(rms) in (float, int) and math.isfinite(rms) and rms > expected:
                    target = option['weighted'] - 20 * math.log10(rms / expected)
                    level = min(level, model.level_for(motor, note, target))
                    option.update(model.predict(motor, note, level), level=level)
        if not model.equalization['notes']:
            raise ValueError('Calibration does not contain a playable note')
        MODEL_CACHE.update(key=key, model=model)
        return model


def _map_status(model, serial):
    from .manual_map import digest, user_settings
    own = model.map_max
    curve, check = [], []
    for note in range(28, 85):
        record = own['notes'][str(note)]
        rms = record.get('max', {}).get('rms')
        if type(rms) in (int, float) and math.isfinite(rms) and rms >= 0:
            curve.append({'note': note, 'mix': record['motor'], 'max': rms})
        if record['status'] != 'ok':
            check.append({'note': note, 'reason': record.get('reason')})
    summary = own.get('summary', {})
    return {'ready': True, 'method': MAP_METHOD, 'schema': MAP_SCHEMA, 'printer_serial': serial,
            'notes': summary.get('ok', 0), 'planned': summary.get('planned', 0), 'user_notes': summary.get('user_notes', 0),
            'check': check, 'curve': curve, 'target': model.equalization['target'], 'limited': 0,
            'map_changed': digest(user_settings()) != own.get('map_sha256'),
            'loudness_reference': model.loudness.identity()}


def profile_status():
    serial = None
    try:
        serial = device_serial()
        model = profiles(serial)
        if model.map_max is not None:
            return _map_status(model, serial)
        curve = []
        for note in NOTES:
            row = {'note': note}
            for motor in MOTORS:
                record = model.profile['motors'].get(motor, {}).get('notes', {}).get(str(note))
                if record and record['status'] == 'ok':
                    row[motor] = record['max']['rms']
                    row[motor + 'min'] = record['min']['rms']
            if len(row) > 1:
                curve.append(row)
        notes = model.equalization['notes']
        return {'ready': True, 'notes': len(notes), 'curve': curve, 'printer_serial': serial,
                'target': model.equalization['target'], 'schema': PROFILE_SCHEMA,
                'loudness_reference': model.loudness.identity(),
                'limited': sum(1 for item in notes.values() if item['limited'])}
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return {'ready': False, 'notes': 0, 'curve': [], 'printer_serial': serial}


def acoustic_status(serial=None):
    reference = Reference.load()
    result = {'reference': {'id': reference.identity, 'version': reference.version,
                            'sha256': reference.digest},
              'loudness_reference': LoudnessReference.load().identity(), 'ready': False, 'device': None}
    try:
        model = profiles(serial or device_serial())
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        result['reason'] = str(error)[:160]
        return result
    result.update(ready=True, device=model.describe())
    if model.map_max is not None:
        # The device rows are the reference shape, not measurements of this U1: the map plays every note.
        result.update(method=MAP_METHOD, nominal='schema_version' not in model.profile)
    result['combinations'] = describe_combinations(model)
    return result


def _volume_shift(volume):
    return 20 * math.log10(volume / 100)


def _choose(model, note, mode):
    return (model.equalization['notes'].get(note) if mode == 'equal' else model.best_strong(note))


def _point(note, option):
    return {'note': note, 'hz': hz(note), 'motor': option['motor'], 'level': option['level'], 'zlevel': 0., 'phase': 1,
            'weighted': option['weighted'], 'f0': option['f0'], 'class': option['class'],
            'status': option['status'], 'limited': option['limited'], 'flags': option['flags'], 'verified': True}


HIGH_MOTORS = ('A', 'B')
# LIS2DW on the U1 at the same microstep swing (7.12.2026): motor A shook the toolhead 3-15 dB harder
# than B from 370 to 659 Hz; from 784 Hz up both motors stayed within 4 dB of each other.
HIGH_B_COST = 7
HIGH_EVEN_FROM = 78


def _high_point(note, motor='A', ratio=1., limited=None):
    """Notes above the factory map: fixed microstep swing, loudness estimated, never calibrated."""
    full = HIGH_STEPS[note]
    steps = max(1 if note > 84 else HIGH_MIN_STEPS, min(full, round(full * ratio)))
    if ratio < 1 and steps > full * ratio * 10 ** (LOUDNESS_LIMIT_DB / 20):
        limited = 'loud'
    return {'note': note, 'hz': hz(note), 'motor': motor, 'level': round(steps / full, 4), 'zlevel': 0., 'phase': 1,
            'register': 'high', 'steps': steps, 'weighted': None, 'f0': None, 'class': 'unknown',
            'status': 'estimated', 'limited': limited, 'flags': ['high_register'], 'verified': False}


def _bounds(note):
    bends = note.get('bend') or ((0, 0), (1, 0))
    width = note.get('vibratoCents', 0) / 100
    return (note['pitch'] + min(point[1] for point in bends) - width,
            note['pitch'] + max(point[1] for point in bends) + width)


def _fits(note, shift):
    """Factory notes keep their whole bend inside the factory map, high notes stay below the top note."""
    low, high = _bounds(note)
    top = 69 + 12 * math.log2(350 / 440) if note['pitch'] + shift <= NOTES[-1] else HIGH_LAST
    return low + shift >= NOTES[0] and high + shift <= top


def route(melody, transpose='auto', mode='equal', volume=None, details=False):
    if mode not in ('equal', 'strong'):
        raise ValueError('Unknown motor selection mode')
    volume = melody.get('volume', 100) if volume is None else volume
    if type(volume) is not int or not 0 <= volume <= 100:
        raise ValueError('Volume must be an integer from 0 to 100')
    if volume == 0:
        raise ValueError('Volume is muted - there is no motor routing')
    model = profiles()
    pitches = {n['pitch'] for n in melody['notes']}
    cache = {}

    def base(note):
        if note not in cache:
            if note > NOTES[-1]:
                cache[note] = _high_point(note) if note <= HIGH_LAST else None
            else:
                option = _choose(model, note, mode)
                cache[note] = None if option is None else _point(note, option)
        return cache[note]

    def apply_volume(shift):
        if not all(_fits(note, shift) for note in melody['notes']):
            return None
        routing = {pitch: base(pitch + shift) for pitch in pitches}
        if not all(routing.values()):
            return None
        if volume == 100:
            return (shift, routing, routing) if details else (shift, routing)
        scale = _volume_shift(volume)
        quieter = {}
        for pitch, point in routing.items():
            ratio = model.loudness.ratio(point['note'], volume) if mode == 'equal' else volume / 100
            if point.get('register') == 'high':
                quieter[pitch] = _high_point(point['note'], point['motor'], ratio)
                continue
            target = point['weighted'] + (20 * math.log10(ratio) if mode == 'equal' else scale)
            level = min(point['level'], model.level_for(point['motor'], point['note'], target))
            prediction = model.predict(point['motor'], point['note'], level)
            quieter[pitch] = {**point, 'level': level, 'weighted': prediction['weighted'], 'f0': prediction['f0'],
                              'class': prediction['class'],
                              'limited': 'loud' if prediction['weighted'] - target > 3 else point['limited']}
        return (shift, quieter, routing) if details else (shift, quieter)

    if transpose != 'auto':
        result = apply_volume(int(transpose))
        if result is None:
            raise ValueError('Selected transpose has uncalibrated notes')
        return result

    best = None
    bounds = [(note['pitch'] + min(point[1] for point in (note.get('bend') or ((0, 0), (1, 0)))) - note.get('vibratoCents', 0) / 100,
               note['pitch'] + max(point[1] for point in (note.get('bend') or ((0, 0), (1, 0)))) + note.get('vibratoCents', 0) / 100)
              for note in melody['notes']]
    for shift in range(math.ceil(NOTES[0] - min(low for low, _ in bounds)),
                       math.floor(NOTES[-1] - max(high for _, high in bounds)) + 1):
        options = [base(pitch + shift) for pitch in pitches]
        if not all(options):
            continue
        mean_note = sum(pitches) / len(pitches) + shift
        if mode == 'equal':
            values = [_choose(model, note + shift, mode)['score'] for note in pitches]
            cost = sum(values) / len(values) + .5 * max(values)
        else:
            values = [option['weighted'] for option in options]
            cost = -sum(values) / len(values) + .5 * (max(values) - min(values))
        cost += .15 * max(53 - mean_note, 0) + .15 * max(mean_note - 60, 0) + .002 * abs(shift)
        if best is None or cost < best[0]:
            best = cost, shift
    if best is not None and max(pitches) <= NOTES[-1]:
        return apply_volume(best[1])
    # Written above the factory map, or too wide for it: keep the written pitch when the high register
    # can play it, otherwise the nearest octave, otherwise the nearest shift (downwards on a tie).
    low = min(low for low, _ in bounds)
    for shift in sorted(range(math.ceil(NOTES[0] - low), HIGH_LAST - min(pitches) + 1),
                        key=lambda value: (value % 12 != 0, abs(value), value > 0)):
        result = apply_volume(shift)
        if result is not None:
            return result
    if best is None:
        raise ValueError('No complete calibrated register for this melody')
    return apply_volume(best[1])


def validate(melody):
    if melody.get('format') != 'snapphonic-song' or not 1 <= len(melody.get('notes', [])) <= 1024:
        raise ValueError('Unsupported or empty melody')
    volume = melody.get('volume', 100)
    if type(volume) is not int or not 0 <= volume <= 100:
        raise ValueError('Song volume must be an integer from 0 to 100')
    points = melody.get('tempoMap') or [{'beat': 0, 'bpm': melody.get('bpm', 120)}]
    if not 1 <= len(points) <= 2000:
        raise ValueError('Invalid tempo map')
    if any(not isinstance(p.get('beat'), (int, float)) or not math.isfinite(p['beat'])
           or p['beat'] < 0 or p['beat'] > 1024 for p in points):
        raise ValueError('Invalid tempo position')
    times = [item['beat'] for item in points]
    if times[0] != 0 or any(b <= a for a, b in zip(times, times[1:])):
        raise ValueError('Tempo map must start at zero and be increasing')
    if any(not math.isfinite(item['bpm']) or not 1 <= item['bpm'] <= 1000 for item in points):
        raise ValueError('Invalid tempo')
    notes = sorted(melody['notes'], key=lambda n: n['startBeat'])
    until = 0.
    for note in notes:
        begin, length = note['startBeat'], note['durationBeats']
        if (not isinstance(note['pitch'], int) or not 0 <= note['pitch'] <= 127
                or not math.isfinite(begin) or not math.isfinite(length)
                or begin < 0 or length <= 0 or begin + length > 1024 or begin < until - 1e-7):
            raise ValueError('Invalid or overlapping notes')
        bends = note.get('bend') or ((0, 0), (1, 0))
        vibrato = note.get('vibratoCents', 0)
        vibrato_hz = note.get('vibratoHz', 5)
        if (not isinstance(bends, (list, tuple)) or not 2 <= len(bends) <= 32
                or any(not isinstance(point, (list, tuple)) or len(point) != 2 or
                       not all(isinstance(value, (int, float)) and math.isfinite(value) for value in point)
                       for point in bends)
                or bends[0][0] != 0 or bends[-1][0] != 1
                or any(not 0 <= t <= 1 or abs(y) > 2 for t, y in bends)
                or any(b[0] <= a[0] for a, b in zip(bends, bends[1:]))
                or not isinstance(vibrato, (int, float)) or not math.isfinite(vibrato)
                or not 0 <= vibrato <= 50
                or not isinstance(vibrato_hz, (int, float)) or not math.isfinite(vibrato_hz)
                or not 3 <= vibrato_hz <= 8):
            raise ValueError('Invalid pitch modulation parameters')
        velocity = note.get('velocity', 1)
        if type(velocity) not in (int, float) or not math.isfinite(velocity) or not .1 <= velocity <= 1:
            raise ValueError('Invalid note velocity')
        until = begin + length
    return notes, points


def plan(melody, transpose='auto', mode='equal'):
    notes, tempo = validate(melody)
    volume = melody.get('volume', 100)
    if volume:
        shift, routing, maximum_routes = route(melody, transpose, mode, volume, details=True)
    else:
        shift, routing, maximum_routes = 0, {}, {}
    selected_points = None
    if volume and mode == 'strong' and len(notes) > 1:
        model = profiles()
        choices = {}
        paths = []
        for index, note in enumerate(notes):
            pitch = note['pitch'] + shift
            high = pitch > NOTES[-1]
            options = {}
            for motor in (HIGH_MOTORS if high else MOTORS):
                key = pitch, motor
                if key not in choices:
                    if high:
                        choices[key] = {**routing[note['pitch']], 'motor': motor}
                    elif not model.playable(motor, pitch):
                        choices[key] = None
                    else:
                        entry = model.entries[motor, pitch]
                        level = entry['max_level']
                        maximum = model.predict(motor, pitch, level)
                        target = maximum['weighted'] + 20 * math.log10(volume / 100)
                        level = model.level_for(motor, pitch, target)
                        prediction = model.predict(motor, pitch, level)
                        choices[key] = _point(pitch, {'motor': motor, 'level': level,
                                                      'weighted': prediction['weighted'], 'f0': prediction['f0'],
                                                      'class': prediction['class'], 'status': entry['status'],
                                                      'limited': None, 'flags': sorted(entry['flags'])})
                point = choices[key]
                if point is None:
                    continue
                if high:
                    cost = HIGH_B_COST if motor == 'B' and pitch < HIGH_EVEN_FROM else 0
                else:
                    loss = max(0, routing[note['pitch']]['weighted'] - point['weighted'])
                    quality = {'clear': 0, 'virtual': 2, 'ambiguous': 6, 'unknown': 4}[point['class']]
                    cost = loss + quality
                if index:
                    previous = paths[-1]
                    result = min(((value[0] + (0 if name == motor else 6), name)
                                  for name, value in previous.items()), key=lambda item: item[0])
                    cost += result[0]
                    origin = result[1]
                else:
                    origin = None
                options[motor] = cost, origin, point
            if not options:
                raise ValueError('No calibrated motor for melody note')
            paths.append(options)
        motor = min(paths[-1], key=lambda name: paths[-1][name][0])
        selected_points = [None] * len(notes)
        for index in range(len(notes) - 1, -1, -1):
            _, previous, selected_points[index] = paths[index][motor]
            motor = previous
        levels = sorted(point['weighted'] for point in selected_points if point['weighted'] is not None)
        target = levels[(len(levels) - 1) // 4] if levels else None
        balanced = {}
        for index, point in enumerate(selected_points):
            if point['weighted'] is None:
                continue
            key = point['note'], point['motor']
            if key not in balanced:
                level = min(point['level'], model.level_for(point['motor'], point['note'], target))
                if level < point['level']:
                    predicted = model.predict(point['motor'], point['note'], level)
                    balanced[key] = {**point, 'level': level, 'weighted': predicted['weighted'],
                                     'f0': predicted['f0'], 'class': predicted['class']}
                else:
                    balanced[key] = point
            selected_points[index] = balanced[key]
    beats = [p['beat'] for p in tempo]
    secs = [0.]
    for i in range(1, len(tempo)):
        secs.append(secs[-1] + (beats[i] - beats[i-1]) * 60 / tempo[i-1]['bpm'])

    def clock(beat):
        i = bisect.bisect_right(beats, beat) - 1
        return secs[i] + (beat - beats[i]) * 60 / tempo[i]['bpm']

    result = []
    until = 0.
    dynamics = {}
    model = None
    for index, note in enumerate(notes):
        start = clock(note['startBeat'])
        if start > until + .005:
            result.append({'rest': start - until})
        if volume == 0:
            until = clock(note['startBeat'] + note['durationBeats'])
            continue
        point = selected_points[index] if selected_points else routing[note['pitch']]
        velocity = note.get('velocity', 1)
        if velocity < 1:
            key = note['pitch'], velocity, point['motor']
            if key not in dynamics and point.get('register') == 'high':
                dynamics[key] = _high_point(point['note'], point['motor'],
                                            point['steps'] / HIGH_STEPS[point['note']] * velocity, point['limited'])
            if key not in dynamics:
                if model is None:
                    model = profiles()
                target = point['weighted'] + 20 * math.log10(velocity)
                level = min(point['level'], model.level_for(point['motor'], point['note'], target))
                prediction = model.predict(point['motor'], point['note'], level)
                dynamics[key] = {**point, 'level': level, 'weighted': prediction['weighted'],
                                 'f0': prediction['f0'], 'class': prediction['class'],
                                 'limited': 'loud' if prediction['weighted'] - target > 3 else point['limited']}
            point = dynamics[key]
        duration = clock(note['startBeat'] + note['durationBeats']) - start
        before = notes[index-1] if index else None
        after = notes[index+1] if index+1 < len(notes) else None
        articulation = note.get('articulation')
        connected_before = (before is not None and before.get('articulation') != 'staccato'
                            and articulation != 'staccato'
                            and abs(clock(before['startBeat'] + before['durationBeats']) - start) <= .005
                            and (selected_points[index-1] if selected_points else routing[before['pitch']])['motor'] == point['motor'])
        connected_after = (after is not None and after.get('articulation') != 'staccato'
                           and articulation != 'staccato'
                           and abs(clock(after['startBeat']) - (start + duration)) <= .005
                           and (selected_points[index+1] if selected_points else routing[after['pitch']])['motor'] == point['motor'])
        gap = 0.
        if duration < .015 or duration > 5.:
            raise ValueError('Note duration outside the currently validated 0.015–5 s range')
        sounding = max(.015, duration * (.54 if articulation == 'staccato' else 1.))
        if point.get('register') == 'high':
            achieved, predicted = round(100 * point['steps'] / HIGH_STEPS[point['note']], 1), None
        else:
            achieved = round(100 * 10 ** ((point['weighted'] - maximum_routes[note['pitch']]['weighted']) / 20), 1)
            predicted = round(point['weighted'], 2)
        result.append({'note': note['pitch'] + shift, 'profile': point, 'seconds': sounding, 'gap': gap,
                       'velocity': velocity,
                       'attack': not connected_before, 'release': not connected_after,
                       'bend': note.get('bend') or [[0, 0], [1, 0]],
                       'vibratoCents': note.get('vibratoCents', 0),
                       'vibratoHz': note.get('vibratoHz', 5),
                       'achieved_volume': achieved,
                       'predicted_level_db': predicted})
        if sounding < duration:
            result.append({'rest': duration - sounding})
        until = start + duration
    from .manual_map import apply as apply_manual_map
    if volume:
        apply_manual_map(result, profiles(), volume, loud=melody.get('soundMode') == 'loud')
    ending = melody.get('endBeat', 0)
    if not isinstance(ending, (int, float)) or not math.isfinite(ending) or not 0 <= ending <= 1024:
        raise ValueError('Invalid end of song')
    end = clock(max(ending, max(n['startBeat'] + n['durationBeats'] for n in notes)))
    if end > until:
        result.append({'rest': end - until})
    if len(result) > 2048 or end > 45.:
        raise ValueError('Playback exceeds current prototype limits (45 s, 2048 events)')
    target = profiles().equalization['target'] if volume and mode == 'equal' else None
    notes_used = [event for event in result if 'note' in event]
    return {'transpose': shift, 'mode': mode, 'volume': volume, 'target': target,
            'events': result, 'seconds': end,
            'limited': sum(1 for event in notes_used if event['profile']['limited']),
            'approximate': sum(1 for event in notes_used if event['profile']['status'] == 'approximate'),
            'high_register': sum(1 for event in notes_used if event['profile'].get('register') == 'high')}


def commands(result, bed_clear=False):
    if result['volume'] == 0:
        return
    if not bed_clear:
        raise ValueError('Physical confirmation of a clear bed is required')
    yield 'SNAPPHONIC_BEGIN BED_CLEAR=1'
    yield 'SAVE_GCODE_STATE NAME=snapphonic_session'
    yield 'G90'
    for item in result['events']:
        yield 'SNAPPHONIC_HEARTBEAT'
        if 'rest' in item:
            remaining = round(item['rest'] * 1000)
            while remaining > 0:
                part = min(500, remaining)
                yield 'G4 P%d' % part
                yield 'SNAPPHONIC_HEARTBEAT'
                remaining -= part
            continue
        parts, _, gap = note_waveform(item['profile'], item['seconds'], item['gap'],
                                      bend=item.get('bend'), vibrato_cents=item.get('vibratoCents', 0),
                                      vibrato_hz=item.get('vibratoHz', 5), attack=item.get('attack', True),
                                      release=item.get('release', True))
        moves = 0
        for line in parts:
            yield line
            if line.startswith('G1 '):
                moves += 1
                if moves % 160 == 0:
                    yield 'SNAPPHONIC_HEARTBEAT'
        if gap:
            yield 'G4 P%d' % round(gap * 1000)
    yield 'M400'
    yield 'RESTORE_GCODE_STATE NAME=snapphonic_session MOVE=0'
    yield 'SNAPPHONIC_END'


def batches(result, bed_clear=False, max_lines=180):
    if max_lines < 160:
        raise ValueError('Batch size must hold one heartbeat interval')
    pending = []
    for line in commands(result, bed_clear):
        pending.append(line)
        if len(pending) >= max_lines and line == 'SNAPPHONIC_HEARTBEAT':
            yield '\n'.join(pending)
            pending.clear()
    if pending:
        yield '\n'.join(pending)
