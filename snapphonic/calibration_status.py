import json
import os
import re
import time
import uuid
from pathlib import Path


STAGES = ('max_scan', 'solo_z', 'solo_a', 'solo_b', 'assist_az', 'assist_bz', 'corexy_x', 'corexy_y', 'sequence', 'position', 'analysis', 'save')
# Single motors, motor-map mixes (canonical A, B, Z order) and the legacy CoreXY axes.
MOTORS = ('A', 'B', 'Z', 'AB', 'AZ', 'BZ', 'ABZ', 'X', 'Y')
NOTE_LOW, NOTE_HIGH = 28, 84
POINT_LIMIT = 400


def _number(value, low, high):
    return type(value) in (int, float) and low <= value <= high


def _valid_point(point):
    return (isinstance(point, list) and len(point) == 10
            and type(point[0]) is int and 1 <= point[0] <= 100000
            and type(point[1]) is int and NOTE_LOW <= point[1] <= NOTE_HIGH
            and point[2] in MOTORS and point[3] in (0, 1)
            and isinstance(point[4], list) and 1 <= len(point[4]) <= 4
            and all(_number(value, 0, 100000) for value in point[4])
            and _number(point[5], 0, 1200) and _number(point[6], -200, 200)
            and _number(point[7], 0, 1000)
            and isinstance(point[8], list) and len(point[8]) <= 4
            and all(_number(value, 0, 100000) for value in point[8])
            and _number(point[9], 0, 1e10))


def _telemetry(data, sample, sequence):
    hz, snr, thd, harmonics = (sample.get(key) for key in ('hz', 'snr', 'thd', 'harmonics'))
    if (not _number(hz, 0, 1200) or not _number(snr, -200, 200) or not _number(thd, 0, 1000)
            or not isinstance(harmonics, list)
            or not all(_number(value, 0, 100000) for value in harmonics[:4])):
        return
    points = data.get('points')
    if not isinstance(points, list) or not all(_valid_point(point) for point in points):
        points = data['points'] = []
    level = 0 if sample.get('level') == 'min' else 1
    point = next((item for item in points
                  if item[1] == sample['note'] and item[2] == sample['motor'] and item[3] == level), None)
    if point is None:
        if len(points) >= POINT_LIMIT:
            return
        point = [sequence, sample['note'], sample['motor'], level, [], 0, 0, 0, [], 0]
        points.append(point)
    point[4] = (point[4] + [round(sample['rms'], 2)])[-4:]
    point[0] = sequence
    point[5:] = [round(hz, 3), round(snr, 2), round(thd, 4),
                 [round(value, 2) for value in harmonics[:4]], round(time.time(), 1)]


class CalibrationProgress:
    def __init__(self, path):
        self.path = Path(path)

    def read(self):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            stages = data['stages']
            if (data['state'] not in ('running', 'completed', 'failed', 'cancelled')
                    or not isinstance(data.get('printer_serial'), str) or not data['printer_serial']
                    or not isinstance(data.get('run_id'), str)
                    or re.fullmatch(r'[0-9a-f]{32}', data['run_id']) is None
                    or not isinstance(stages, list) or not stages
                    or len({stage.get('name') for stage in stages if isinstance(stage, dict)}) != len(stages)
                    or any(s['name'] not in STAGES or type(s['total']) is not int
                           or type(s['completed']) is not int or not 0 <= s['completed'] <= s['total']
                           or s['total'] <= 0 for s in stages)):
                raise ValueError('Invalid calibration progress')
            total = sum(s['total'] for s in stages)
            completed = sum(s['completed'] for s in stages)
            if data['state'] == 'completed' and completed != total:
                raise ValueError('Incomplete calibration')
            current = next((s for s in stages if s['completed'] < s['total']), stages[-1])
            curve = data.get('curve', [])
            if not isinstance(curve, list) or len(curve) > 190 or any(
                    not isinstance(point, dict) or type(point.get('note')) is not int
                    or not NOTE_LOW <= point['note'] <= NOTE_HIGH
                    or any(key not in ('note', 'Amin', 'Bmin', 'Zmin') + MOTORS
                           or (key != 'note' and (type(value) not in (int, float)
                               or not 0 <= value < 100000)) for key, value in point.items())
                    for point in curve):
                raise ValueError('Invalid individual calibration curve')
            points = data.get('points', [])
            if (not isinstance(points, list) or len(points) > POINT_LIMIT
                    or not all(_valid_point(point) for point in points)):
                points = []
            return {'available': True, 'state': data['state'], 'run_id': data['run_id'],
                    'printer_serial': data['printer_serial'], 'curve': curve, 'points': points,
                    'stages': [{'name': s['name'], 'completed': s['completed'], 'total': s['total']} for s in stages],
                    'stage': current['name'], 'stage_completed': current['completed'],
                    'stage_total': current['total'], 'completed': completed, 'total': total,
                    'remaining': total - completed,
                    'percent': 100 if data['state'] == 'completed' else min(99, completed * 100 // total),
                    'updated_at': data['updated_at'], 'error': data.get('error')}
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            return {'available': False, 'state': 'unavailable'}

    def _write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise ValueError('Calibration state cannot be a symlink')
        temp = self.path.with_name(self.path.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            with temp.open('x', encoding='utf-8') as file:
                json.dump(data, file, ensure_ascii=False, separators=(',', ':'))
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)

    def begin(self, stages, printer_serial):
        if self.read().get('state') == 'running':
            raise ValueError('Calibration is already running')
        if (not isinstance(printer_serial, str) or not printer_serial
                or not isinstance(stages, dict) or not stages or
                any(name not in STAGES or type(total) is not int or total < 1
                    for name, total in stages.items())):
            raise ValueError('Invalid calibration stages')
        data = {'run_id': uuid.uuid4().hex, 'state': 'running', 'printer_serial': printer_serial,
                'stages': [{'name': name, 'completed': 0, 'total': stages[name]}
                           for name in STAGES if name in stages], 'updated_at': time.time()}
        self._write(data)
        return self.read()

    def resume(self, stages, printer_serial):
        previous = self.read()
        if not previous.get('available') or previous['state'] not in ('failed', 'cancelled'):
            raise ValueError('No interrupted calibration to resume')
        data = json.loads(self.path.read_text(encoding='utf-8'))
        if data['printer_serial'] != printer_serial or {
                stage['name']: stage['total'] for stage in data['stages']} != stages:
            raise ValueError('Individual calibration plan or U1 identity changed')
        if any(stage['completed'] for stage in data['stages']
               if stage['name'] in ('sequence', 'analysis', 'save')):
            raise ValueError('Resume is unsupported after sequence verification begins')
        data.update(state='running', error=None, updated_at=time.time())
        self._write(data)
        return self.read()

    def advance(self, stage, sample=None):
        data = json.loads(self.path.read_text(encoding='utf-8'))
        if data['state'] != 'running':
            raise ValueError('Calibration is not running')
        current = next((s for s in data['stages'] if s['completed'] < s['total']), None)
        if current is None or current['name'] != stage:
            raise ValueError('Unexpected calibration stage')
        current['completed'] += 1
        if sample is not None:
            if (not isinstance(sample, dict) or type(sample.get('note')) is not int
                    or not NOTE_LOW <= sample['note'] <= NOTE_HIGH or sample.get('motor') not in MOTORS
                    or sample.get('level', 'max') not in ('min', 'max')
                    or type(sample.get('rms')) not in (int, float) or not 0 <= sample['rms'] < 100000):
                raise ValueError('Invalid measured calibration sample')
            curve = data.setdefault('curve', [])
            row = next((point for point in curve if point['note'] == sample['note']), None)
            if row is None:
                row = {'note': sample['note']}
                curve.append(row)
            row[sample['motor'] + ('min' if sample.get('level') == 'min' else '')] = sample['rms']
            _telemetry(data, sample, sum(s['completed'] for s in data['stages']))
        data['updated_at'] = time.time()
        self._write(data)
        return self.read()

    def finish(self):
        from .engine import profile_status
        data = json.loads(self.path.read_text(encoding='utf-8'))
        if data['state'] != 'running' or any(s['completed'] != s['total'] for s in data['stages']):
            raise ValueError('Cannot finish incomplete calibration')
        profile = profile_status()
        if not profile['ready'] or profile['printer_serial'] != data['printer_serial']:
            raise ValueError('Cannot finish calibration without verified individual U1 profile')
        data.update(state='completed', updated_at=time.time())
        self._write(data)
        return self.read()

    def stop(self, state, error=None):
        if state not in ('failed', 'cancelled'):
            raise ValueError('Invalid stop state')
        data = json.loads(self.path.read_text(encoding='utf-8'))
        if data['state'] != 'running' and not (state == 'failed' and data['state'] in ('failed', 'cancelled', 'completed')):
            raise ValueError('Calibration is not running')
        data.update(state=state, updated_at=time.time(), error=str(error)[:200] if error else None)
        self._write(data)
        return self.read()
