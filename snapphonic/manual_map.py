import hashlib
import json
import math
import os
from pathlib import Path

from .acoustic import NOTES, MOTORS, hz, level_cap
from prototype.waveform import HIGH_LAST, HIGH_STEPS, manual_step_cap, SD

DATA = Path(os.environ.get('SNAPPHONIC_DATA_DIR',
    str(Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'snapphonic' / 'projects'))).parent / 'keyboard-presets.json'

# The motor map is only ever read here. keyboard-presets.json belongs to the user (tools/manual_keyboard.py):
# Snapphonic never writes, rewrites or "corrects" it, also not after tuning.


def user_settings():
    """The user's own active map, or None when it is missing, inactive or unreadable."""
    if DATA.is_symlink() or not DATA.is_file() or DATA.stat().st_size > 200000:
        return None
    try:
        settings = json.loads(DATA.read_text())
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(settings, dict) or settings.get('__active__') is not True:
        return None
    if not isinstance(settings.get('__mix__'), dict):
        return None
    return settings


def digest(settings):
    if settings is None:
        settings = {}
    relevant = {'__mix__': settings.get('__mix__')}
    for note, motors in (settings.get('__mix__') or {}).items():
        if isinstance(motors, list):
            for motor in motors:
                if isinstance(motor, str) and f'{motor}:{note}' in settings:
                    relevant[f'{motor}:{note}'] = settings[f'{motor}:{note}']
    return hashlib.sha256(json.dumps(relevant, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def entry(settings, pitch, profile, reference):
    """Motors and MIN/MAX of one note in a map, or None when the map does not play it.

    MIN/MAX are microsteps for A/B and acceleration levels for Z. Missing records fall back to the
    measured (or nominal) profile and the built-in acoustic reference, as they always did.
    """
    motors = settings.get('__mix__', {}).get(str(pitch))
    if not isinstance(motors, list) or not motors or len(motors) != len(set(motors)) or len(motors) > 3:
        return None
    if any(motor not in MOTORS or (pitch > NOTES[-1] and motor == 'Z') for motor in motors):
        return None
    if not NOTES[0] <= pitch <= HIGH_LAST:
        return None
    bounds = {}
    for motor in motors:
        if motor == 'Z':
            cap = level_cap('Z', pitch)
            record = profile.get('motors', {}).get('Z', {}).get('notes', {}).get(str(pitch), {})
            if record.get('status') == 'ok':
                default = (record['min']['level'], record['max']['level'])
            else:
                default = reference.device_levels('Z', pitch)
            if default is None:
                # Same fallback as tools/manual_keyboard.py, where the map was tuned by ear: without it a
                # mapped Z note (for example 48-50) silently left the map and played a single engine motor.
                default = (min(cap, max(.005, cap * .25)), min(cap, .65))
        else:
            cap = manual_step_cap(hz(pitch))
            if pitch <= NOTES[-1]:
                record = profile.get('motors', {}).get(motor, {}).get('notes', {}).get(str(pitch), {})
                measured = record.get('status') == 'ok'
                if measured:
                    old = (record['min']['level'], record['max']['level'])
                else:
                    old = reference.device_levels(motor, pitch)
                if old is None:
                    old = (.2, .8)
                factor = min(75 * hz(pitch), 18500) / (32 * hz(pitch) ** 2 * SD)
                default = (max(1, min(cap, round(old[0] * factor))),
                           min(cap, max(8, round(old[1] * factor))))
            else:
                default = (min(cap, 2 if pitch <= 84 else 1),
                           cap if pitch > 84 else min(cap, HIGH_STEPS.get(pitch, 1)))
        record = settings.get(f'{motor}:{pitch}', {})
        low, high = default
        if isinstance(record, dict):
            low, high = record.get('min', low), record.get('max', high)
        if type(low) not in (int, float) or type(high) not in (int, float):
            return None
        if not math.isfinite(low) or not math.isfinite(high):
            return None
        if not (1 <= low <= high <= cap if motor != 'Z' else .001 <= low <= high <= cap):
            return None
        bounds[motor] = (low, high)
    return motors, bounds


def point(pitch, motors, bounds, ratio):
    """Waveform profile of a mapped note at `ratio` between its MIN (0) and MAX (1)."""
    values = {}
    for motor in motors:
        low, high = bounds[motor]
        value = low + (high - low) * ratio
        values[motor] = max(1, round(value)) if motor != 'Z' else round(value, 4)
    profile = {'hz': hz(pitch), 'motor': motors[0] if len(motors) == 1 else ''.join(motors),
               'level': 1., 'zlevel': 0., 'phase': 1, 'status': 'manual', 'limited': None,
               'weighted': None, 'flags': ['manual_map']}
    if len(motors) > 1:
        profile['motors'] = values
        profile['register'] = 'high'
        profile['manual_steps'] = True
    else:
        motor = motors[0]
        profile['level'] = values[motor] if motor == 'Z' else values[motor] / manual_step_cap(hz(pitch))
        if motor != 'Z':
            profile['register'] = 'high'
            profile['manual_steps'] = True
            profile['steps'] = values[motor]
    return profile


STEP_MINIMUMS = {52: 4, 53: 3, 54: 3, 55: 3, 63: 3, 64: 3, 65: 3}
STEP_LIMITS = {47: 9, 48: 9, 49: 8, 50: 8, 51: 6, 52: 6, 53: 6, 54: 6}


def apply(events, model, volume, mode='standard'):
    if mode not in ('quiet', 'standard', 'loud'):
        raise ValueError('Invalid playback mode')
    settings = user_settings()
    measured = model.map_max['notes'] if model.map_max else {}
    for event in events:
        if 'note' not in event:
            continue
        pitch = event['note']
        ratio = max(0., min(1., volume / 100 * event.get('velocity', 1)))
        mapped = entry(settings, pitch, model.profile, model.reference) if settings else None
        if mapped:
            motors, bounds = mapped
            event['profile'] = point(pitch, motors, bounds, ratio)
        else:
            profile = event['profile']
            motor = profile['motor']
            record = measured.get(str(pitch))
            f = profile['hz']
            cap = manual_step_cap(f)
            if motor == 'Z' and pitch == 44 and record and record.get('reason') == 'signal_too_weak':
                motor, steps = 'B', 3
            elif motor in ('A', 'B') and 44 <= pitch <= 84:
                extra = 0
                if mode != 'quiet' and pitch >= 47 and (not record or
                        (record['status'] == 'ok' and (record['max'].get('thd') or 0.) <= .15)):
                    boost = 1 if mode == 'standard' else (3 if pitch in (57, 59) else 2)
                    extra = round(boost * ratio)
                if 'steps' in profile:
                    steps = min(cap, HIGH_STEPS[pitch] + 2, profile['steps'] + extra)
                    if steps <= profile['steps']:
                        continue
                else:
                    base = round(min(75 * f, 18500) * profile['level'] * math.sqrt(2) / (32 * f * f * SD))
                    limit = STEP_LIMITS.get(pitch, 5 if pitch < 63 else 4)
                    steps = min(cap, max(STEP_MINIMUMS.get(pitch, 2), base, min(limit, base + extra)))
            else:
                continue
            event['profile'] = {**profile, 'motor': motor, 'steps': steps, 'register': 'high', 'manual_steps': True,
                                'level': steps / cap, 'weighted': None, 'verified': False,
                                'status': 'estimated', 'flags': [*profile['flags'], mode]}
        event['predicted_level_db'] = None
        event['achieved_volume'] = None
