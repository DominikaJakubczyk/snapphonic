import hashlib
import json
import math
import statistics
from bisect import bisect_right
from pathlib import Path

from .loudness import LoudnessReference

REFERENCE_FILE = Path(__file__).with_name('acoustic_reference.json')
NOTES = tuple(range(28, 66))
MOTORS = ('Z', 'A', 'B')
GAINS = ('low', 'mid', 'high')
XY_CAP = 18500.
Z_CAP = 500.
MAX_DROP_DB = 1.
MIN_SPAN_DB = 2.
MIN_LEVEL_RATIO = 1.1
GRID = 49
CORE_NOTES = range(40, 63)
TARGET_QUANTILE = .35
DEVIATION_TOLERANCE_DB = 1.
LOUDNESS_LIMIT_DB = 3.
SHAPE_LIMIT_DB = 6.
OUTLIER_DB = 6.
RANGE_TOLERANCE = .005
CLARITY_PENALTY = {'clear': 0., 'virtual': 1.5, 'ambiguous': 10., 'unknown': 4.}
UNCERTAINTY_PENALTY = {'approximate': 1.5, 'shape_mismatch': 2., 'scale_outlier': 2.}


class AcousticError(ValueError):
    pass


def hz(note):
    return 440 * 2 ** ((note - 69) / 12)


def accel_unit(motor, note):
    return Z_CAP if motor == 'Z' else min(75 * hz(note), XY_CAP)


def accel(motor, note, level):
    return accel_unit(motor, note) * level


def level_cap(motor, note, xy_cap=XY_CAP):
    if motor == 'Z':
        return 1.
    frequency = hz(note)
    unit = accel_unit(motor, note)
    return math.floor(min(1., .04 * 32 * frequency * frequency / unit, xy_cap * .9 / unit) * 1000 + 1e-9) / 1000


def weighting(frequency):
    square = frequency * frequency
    response = (12194 ** 2 * square * square) / (
        (square + 20.6 ** 2) * math.sqrt((square + 107.7 ** 2) * (square + 737.9 ** 2)) * (square + 12194 ** 2))
    return 20 * math.log10(response) + 2.


def pchip(xs, ys, x):
    count = len(xs)
    if count == 1 or x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    index = bisect_right(xs, x) - 1
    steps = [xs[i + 1] - xs[i] for i in range(count - 1)]
    slopes = [(ys[i + 1] - ys[i]) / steps[i] for i in range(count - 1)]
    if count == 2:
        return ys[0] + slopes[0] * (x - xs[0])
    tangents = [0.] * count
    for i in range(1, count - 1):
        if slopes[i - 1] * slopes[i] > 0:
            first, second = 2 * steps[i] + steps[i - 1], steps[i] + 2 * steps[i - 1]
            tangents[i] = (first + second) / (first / slopes[i - 1] + second / slopes[i])

    def edge(step_a, step_b, slope_a, slope_b):
        value = ((2 * step_a + step_b) * slope_a - step_a * slope_b) / (step_a + step_b)
        if value * slope_a <= 0:
            return 0.
        if slope_a * slope_b <= 0 and abs(value) > 3 * abs(slope_a):
            return 3 * slope_a
        return value

    tangents[0] = edge(steps[0], steps[1], slopes[0], slopes[1])
    tangents[-1] = edge(steps[-1], steps[-2], slopes[-1], slopes[-2])
    step, t = steps[index], (x - xs[index]) / steps[index]
    return ((2 * t ** 3 - 3 * t ** 2 + 1) * ys[index] + (t ** 3 - 2 * t ** 2 + t) * step * tangents[index]
            + (-2 * t ** 3 + 3 * t ** 2) * ys[index + 1] + (t ** 3 - t ** 2) * step * tangents[index + 1])


def isotonic(values):
    drop = max([0.] + [values[i] - values[i + 1] for i in range(len(values) - 1)])
    blocks = []
    for value in values:
        blocks.append([value, 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            second, first = blocks.pop(), blocks.pop()
            total = first[1] + second[1]
            blocks.append([(first[0] * first[1] + second[0] * second[1]) / total, total])
    pooled = []
    for value, size in blocks:
        pooled.extend([value] * size)
    return pooled, drop


class Reference:
    def __init__(self, data, digest=''):
        if not isinstance(data, dict) or data.get('format') != 'snapphonic-acoustic-reference' or data.get('schema_version') != 1:
            raise AcousticError('Unsupported acoustic reference')
        self.data = data
        self.digest = digest
        self.identity = data['reference_id']
        self.version = data['reference_version']
        self.motors = {motor: {entry['note']: entry for entry in record['notes']}
                       for motor, record in data['motors'].items()}
        if set(self.motors) != {'A', 'Z'} or any(set(notes) != set(NOTES) for notes in self.motors.values()):
            raise AcousticError('Incomplete acoustic reference')
        self._support = {}
        self._curves = {}

    @classmethod
    def load(cls, path=REFERENCE_FILE):
        file = Path(path)
        if file.is_symlink() or not file.is_file() or file.stat().st_size > 4_000_000:
            raise AcousticError('Acoustic reference is unavailable')
        raw = file.read_bytes()
        return cls(json.loads(raw.decode('utf-8')), hashlib.sha256(raw).hexdigest())

    @staticmethod
    def source(motor):
        return 'A' if motor == 'B' else motor

    def entry(self, motor, note):
        return self.motors[self.source(motor)].get(note)

    def support(self, motor, note):
        key = (self.source(motor), note)
        if key not in self._support:
            self._support[key] = self._evaluate(*key)
        return self._support[key]

    def _evaluate(self, source, note):
        entry = self.motors[source].get(note)
        levels = [gain for gain in GAINS if gain in entry['curve']['usable_levels']] if entry else []
        if len(levels) < 2:
            return {'ok': False, 'reason': 'single_level' if levels else 'no_reference', 'levels': levels}
        weighted, drop = isotonic([entry['levels'][gain]['weighted'] for gain in levels])
        if drop > MAX_DROP_DB:
            return {'ok': False, 'reason': 'nonmonotonic', 'levels': levels}
        if weighted[-1] - weighted[0] < MIN_SPAN_DB:
            return {'ok': False, 'reason': 'flat_response', 'levels': levels}
        return {'ok': True, 'reason': None, 'levels': levels, 'weighted': weighted}

    def curve(self, motor, note):
        key = (self.source(motor), note)
        if key not in self._curves:
            support = self.support(motor, note)
            if not support['ok']:
                raise AcousticError('No usable reference curve for ' + motor + str(note))
            self._curves[key] = Curve(self.entry(motor, note), support)
        return self._curves[key]

    def device_levels(self, motor, note, xy_cap=XY_CAP):
        support = self.support(motor, note)
        if not support['ok']:
            return None
        levels = self.entry(motor, note)['levels']
        low, high = levels[support['levels'][0]]['level'], levels[support['levels'][-1]]['level']
        high = min(high, level_cap(motor, note, xy_cap))
        if high < low * MIN_LEVEL_RATIO:
            return None
        return round(low, 3), round(high, 3)

    def plan(self, xy_cap=XY_CAP):
        result = []
        for motor in MOTORS:
            for note in NOTES:
                levels = self.device_levels(motor, note, xy_cap)
                if levels is not None:
                    result.append({'motor': motor, 'note': note, 'min': levels[0], 'max': levels[1]})
        return result

    def nominal_motors(self, xy_cap=XY_CAP):
        """Per-motor MIN/MAX of this reference as a measured profile with zero device gain.

        Map-max tuning measures notes the way the motor map plays them, not single motors, so the engine
        keeps the reference shape for its internal routing; the map decides what is actually played.
        """
        motors = {motor: {'notes': {}} for motor in MOTORS}
        for item in self.plan(xy_cap):
            motor, note = item['motor'], item['note']
            curve = self.curve(motor, note)
            record = {'status': 'ok', 'reason': None, 'nominal': True}
            for name in ('min', 'max'):
                x = min(max(math.log10(accel(motor, note, item[name])), curve.low), curve.high)
                record[name] = {'level': item[name], 'rms': round(curve.at_vibration(x), 4)}
            motors[motor]['notes'][str(note)] = record
        return motors


class Curve:
    def __init__(self, entry, support):
        self.entry = entry
        gains = support['levels']
        self.xs = [math.log10(entry['levels'][gain]['accel']) for gain in gains]
        self.weighted = list(support['weighted'])
        vibration = [max(entry['levels'][gain]['vibration'], 1e-3) for gain in gains]
        self.vibration = [math.log10(value) for value in isotonic(vibration)[0]]
        f0 = [(x, entry['levels'][gain]['burst']['f0']) for x, gain in zip(self.xs, gains)
              if entry['levels'][gain]['burst'] and entry['levels'][gain]['quality_f0'] in ('good', 'fair')]
        self.f0 = f0
        self.harmonics = []
        for order in range(5):
            points = [(x, entry['levels'][gain]['burst']['harmonics'][order]) for x, gain in zip(self.xs, gains)
                      if entry['levels'][gain]['burst'] and order < len(entry['levels'][gain]['burst']['harmonics'])
                      and entry['levels'][gain]['burst']['harmonics'][order] is not None]
            self.harmonics.append(points)

    @property
    def low(self):
        return self.xs[0]

    @property
    def high(self):
        return self.xs[-1]

    def at_weighted(self, x):
        return pchip(self.xs, self.weighted, x)

    def at_vibration(self, x):
        return 10 ** pchip(self.xs, self.vibration, x)

    def at_f0(self, x):
        return pchip([p[0] for p in self.f0], [p[1] for p in self.f0], x) if self.f0 else None

    def at_harmonics(self, x):
        values = [self.at_f0(x)]
        for points in self.harmonics:
            values.append(pchip([p[0] for p in points], [p[1] for p in points], x) if points else None)
        return values


def clarity(frequency, levels):
    weighted = [10 ** ((level + weighting(frequency * order)) / 10) if level is not None else 0.
                for order, level in enumerate(levels, 1)]
    top = max(weighted, default=0.)
    if top <= 0:
        return 'unknown'
    strong = [order for order, value in enumerate(weighted, 1) if value >= top * 10 ** -1.2]
    if weighted[0] >= top * 10 ** -.6:
        return 'clear'
    if len(strong) >= 2 and any(order + 1 in strong for order in strong):
        return 'virtual'
    return 'ambiguous'


class DeviceModel:
    def __init__(self, reference, profile, loudness=None):
        self.reference = reference
        self.loudness = loudness if loudness is not None else LoudnessReference.load()
        self.profile = profile
        self.entries = {}
        for motor in MOTORS:
            for note in NOTES:
                self.entries[motor, note] = self._build(motor, note)
        self._flag_outliers()
        self.equalization = None

    def _record(self, motor, note):
        return self.profile.get('motors', {}).get(motor, {}).get('notes', {}).get(str(note))

    def _build(self, motor, note):
        support = self.reference.support(motor, note)
        if not support['ok']:
            return {'status': 'unsupported', 'reason': support['reason']}
        record = self._record(motor, note)
        if record is None:
            limited = self.reference.device_levels(motor, note, self.profile.get('xy_cap', XY_CAP)) is None
            return {'status': 'unsupported' if limited else 'missing', 'reason': 'motion_limit' if limited else 'not_measured'}
        if record.get('status') != 'ok':
            return {'status': 'uncalibrated', 'reason': record.get('reason') or 'rejected'}
        low, high = record['min'], record['max']
        curve = self.reference.curve(motor, note)
        x0, x1 = math.log10(accel(motor, note, low['level'])), math.log10(accel(motor, note, high['level']))
        if not curve.low - RANGE_TOLERANCE <= x0 < x1 <= curve.high + RANGE_TOLERANCE:
            return {'status': 'uncalibrated', 'reason': 'outside_reference_range'}
        x0, x1 = max(x0, curve.low), min(x1, curve.high)
        gain_low = 20 * math.log10(low['rms'] / curve.at_vibration(x0))
        gain_high = 20 * math.log10(high['rms'] / curve.at_vibration(x1))
        entry = {'status': 'approximate' if motor == 'B' else 'calibrated', 'reason': None, 'curve': curve,
                 'x0': x0, 'x1': x1, 'min_level': low['level'], 'max_level': high['level'],
                 'gain': (gain_low, gain_high), 'flags': set()}
        if abs(gain_high - gain_low) > SHAPE_LIMIT_DB:
            entry['flags'].add('shape_mismatch')
        return entry

    def _flag_outliers(self):
        for motor in MOTORS:
            gains = {note: (sum(self.entries[motor, note]['gain']) / 2) for note in NOTES if 'gain' in self.entries[motor, note]}
            for note, gain in gains.items():
                near = [gains[other] for other in range(note - 2, note + 3) if other != note and other in gains]
                if len(near) >= 2 and abs(gain - statistics.median(near)) > OUTLIER_DB:
                    self.entries[motor, note]['flags'].add('scale_outlier')

    def playable(self, motor, note):
        return 'curve' in self.entries[motor, note]

    def _gain(self, entry, x):
        ratio = (x - entry['x0']) / (entry['x1'] - entry['x0'])
        return entry['gain'][0] + (entry['gain'][1] - entry['gain'][0]) * min(max(ratio, 0.), 1.)

    def _x(self, motor, note, level):
        return math.log10(accel(motor, note, level))

    def predict(self, motor, note, level):
        entry = self.entries[motor, note]
        if 'curve' not in entry:
            raise AcousticError('No calibrated prediction for ' + motor + str(note))
        x = self._x(motor, note, min(max(level, entry['min_level']), entry['max_level']))
        gain = self._gain(entry, x)
        curve = entry['curve']
        harmonics = curve.at_harmonics(x)
        return {'weighted': curve.at_weighted(x) + gain, 'gain': gain,
                'f0': None if harmonics[0] is None else harmonics[0] + gain,
                'harmonics': [None if value is None else value + gain for value in harmonics[1:]],
                'class': clarity(hz(note), harmonics)}

    def weighted_range(self, motor, note):
        entry = self.entries[motor, note]
        return (entry['curve'].at_weighted(entry['x0']) + entry['gain'][0],
                entry['curve'].at_weighted(entry['x1']) + entry['gain'][1])

    def _grid(self, motor, note):
        entry = self.entries[motor, note]
        points = []
        for i in range(GRID):
            x = entry['x0'] + (entry['x1'] - entry['x0']) * i / (GRID - 1)
            points.append((x, entry['curve'].at_weighted(x) + self._gain(entry, x)))
        rising, best = [], -math.inf
        for x, value in points:
            best = max(best, value)
            rising.append((x, best))
        return rising

    def level_for(self, motor, note, target):
        entry = self.entries[motor, note]
        grid = self._grid(motor, note)
        if target <= grid[0][1]:
            return entry['min_level']
        if target >= grid[-1][1]:
            return entry['max_level']
        for (x0, y0), (x1, y1) in zip(grid, grid[1:]):
            if y0 <= target <= y1:
                ratio = 0. if y1 == y0 else (target - y0) / (y1 - y0)
                x = x0 + (x1 - x0) * ratio
                level = 10 ** x / accel_unit(motor, note)
                return round(min(max(level, entry['min_level']), entry['max_level']), 4)
        return entry['max_level']

    def candidate(self, motor, note, target, target_shift=0.):
        entry = self.entries[motor, note]
        if 'curve' not in entry:
            return None
        level = self.level_for(motor, note, target + target_shift)
        prediction = self.predict(motor, note, level)
        deviation = target + target_shift - prediction['weighted']
        score = max(0., abs(deviation) - DEVIATION_TOLERANCE_DB) + CLARITY_PENALTY[prediction['class']]
        for flag in entry['flags']:
            score += UNCERTAINTY_PENALTY.get(flag, 0.)
        if entry['status'] == 'approximate':
            score += UNCERTAINTY_PENALTY['approximate']
        limited = ('quiet' if deviation > LOUDNESS_LIMIT_DB else 'loud' if deviation < -LOUDNESS_LIMIT_DB else None)
        return {'motor': motor, 'level': level, 'weighted': prediction['weighted'], 'f0': prediction['f0'],
                'class': prediction['class'], 'deviation': deviation, 'limited': limited, 'score': score,
                'status': entry['status'], 'flags': sorted(entry['flags'])}

    def potential(self, motor, note):
        entry = self.entries[motor, note]
        if 'curve' not in entry:
            return None
        high = self.weighted_range(motor, note)[1]
        penalty = CLARITY_PENALTY[self.predict(motor, note, entry['max_level'])['class']]
        for flag in entry['flags']:
            penalty += UNCERTAINTY_PENALTY.get(flag, 0.)
        return high - .5 * penalty - (UNCERTAINTY_PENALTY['approximate'] if entry['status'] == 'approximate' else 0.)

    def target(self):
        potentials = {}
        for note in NOTES:
            values = [value for value in (self.potential(motor, note) for motor in MOTORS) if value is not None]
            if values:
                potentials[note] = max(values)
        core = sorted(value for note, value in potentials.items() if note in CORE_NOTES)
        if len(core) < 8:
            core = sorted(potentials.values())
        if not core:
            return None
        return core[min(len(core) - 1, int(round((len(core) - 1) * TARGET_QUANTILE)))]

    def equalize(self):
        target = self.target()
        result = {'target': target, 'notes': {}}
        if target is not None:
            for note in NOTES:
                options = [option for option in (self.candidate(motor, note, target) for motor in MOTORS) if option]
                if options:
                    chosen = min(options, key=lambda option: (option['score'], abs(option['deviation'])))
                    chosen['options'] = [option['motor'] for option in options]
                    quiet_target = target + self.loudness.shift_db(note, 0)
                    quiet = self.candidate(chosen['motor'], note, quiet_target)
                    chosen['quiet_target_db'] = quiet_target
                    chosen['quiet_level'] = quiet['level']
                    chosen['quiet_limited'] = quiet['limited']
                    result['notes'][note] = chosen
        self.equalization = result
        return result

    def best_strong(self, note):
        options = []
        for motor in MOTORS:
            if not self.playable(motor, note):
                continue
            entry = self.entries[motor, note]
            level = entry['max_level']
            prediction = self.predict(motor, note, level)
            cost = -prediction['weighted'] + CLARITY_PENALTY[prediction['class']] + sum(
                UNCERTAINTY_PENALTY.get(flag, 0.) for flag in entry['flags'])
            if entry['status'] == 'approximate':
                cost += UNCERTAINTY_PENALTY['approximate']
            options.append((cost, {'motor': motor, 'level': level, 'weighted': prediction['weighted'],
                                   'f0': prediction['f0'], 'class': prediction['class'], 'deviation': 0.,
                                   'limited': None, 'status': entry['status'], 'flags': sorted(entry['flags'])}))
        return min(options, key=lambda item: item[0])[1] if options else None

    def describe(self):
        if self.equalization is None:
            self.equalize()
        motors = {}
        for motor in MOTORS:
            rows = {}
            for note in NOTES:
                entry = self.entries[motor, note]
                row = {'status': entry['status']}
                if entry.get('reason'):
                    row['reason'] = entry['reason']
                if 'curve' in entry:
                    low = self.predict(motor, note, entry['min_level'])
                    high = self.predict(motor, note, entry['max_level'])
                    row.update(levels=[entry['min_level'], entry['max_level']],
                               weighted=[round(low['weighted'], 2), round(high['weighted'], 2)],
                               f0=[None if value is None else round(value, 2) for value in (low['f0'], high['f0'])],
                               gain=[round(value, 2) for value in entry['gain']],
                               flags=sorted(entry['flags']))
                rows[str(note)] = row
            motors[motor] = rows
        target = self.equalization['target']
        notes = {str(note): {'motor': item['motor'], 'level': item['level'], 'weighted': round(item['weighted'], 2),
                             'f0': None if item['f0'] is None else round(item['f0'], 2), 'class': item['class'],
                             'deviation': round(item['deviation'], 2), 'limited': item['limited'],
                             'status': item['status'], 'flags': item['flags'],
                             'quiet_target_db': round(item['quiet_target_db'], 2),
                             'quiet_level': item['quiet_level'], 'quiet_limited': item['quiet_limited']}
                 for note, item in self.equalization['notes'].items()}
        return {'target': None if target is None else round(target, 2), 'motors': motors, 'notes': notes,
                'loudness_reference': self.loudness.identity(),
                'tolerance_db': DEVIATION_TOLERANCE_DB, 'limit_db': LOUDNESS_LIMIT_DB}
