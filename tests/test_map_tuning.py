"""Offline checks of the map-max tuning: a fake U1 answers G-code and writes synthetic LIS2DW captures.

Run from the repository root:  python3 -m unittest tests.test_map_tuning
"""
import io
import json
import math
import os
import random
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix='snapphonic-test-'))
(WORK / 'snapphonic' / 'projects').mkdir(parents=True)
os.environ['SNAPPHONIC_DATA_DIR'] = str(WORK / 'snapphonic' / 'projects')
sys.path.insert(0, str(ROOT))

from snapphonic import engine, tuner  # noqa: E402
from snapphonic.calibration_status import CalibrationProgress  # noqa: E402
from prototype.waveform import MUSIC_CENTER  # noqa: E402

SERIAL = 'TEST-U1-SERIAL'
RATE = 1606.4
CAPTURES = WORK / 'captures'
CAPTURES.mkdir()
engine.device_serial = lambda: SERIAL
tuner.device_serial = lambda: SERIAL


def _path(*parts):
    if parts and str(parts[0]) == '/tmp':
        return Path(CAPTURES, *parts[1:])
    return Path(*parts)


tuner.Path = _path


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def fake_urlopen(url, timeout=None):
    config = {'printer': {'max_accel': '20000'},
              **{f'stepper_{axis}': {'position_min': '0', 'position_max': '270'} for axis in 'xyz'}}
    return FakeResponse(json.dumps({'result': {'status': {'configfile': {'config': config}}}}).encode())


tuner.urllib.request.urlopen = fake_urlopen


class FakePlayer:
    """Answers like a homed, idle U1 and writes a synthetic LIS2DW capture for every measurement."""

    def __init__(self, weak=()):
        self.cancel = None
        self.weak = set(weak)
        self.sent = []

    def _query(self):
        return {'toolhead': {'max_accel': 20000., 'max_velocity': 500., 'minimum_cruise_ratio': .5,
                             'square_corner_velocity': 8.},
                'gcode_move': {'gcode_position': list(MUSIC_CENTER)}}

    def _ready(self, state, moving=False):
        return True

    def _shaper_available(self):
        return True

    def _move_to_center(self):
        return MUSIC_CENTER

    def _shaper_begin(self):
        pass

    def _shaper_end(self):
        pass

    def _send(self, lines, timeout=10):
        self.sent.extend(lines)
        for line in lines:
            if line.startswith('ACCELEROMETER_MEASURE CHIP=e0_lis2dw NAME=sc'):
                name = line.split('NAME=')[1]
                note = int(name.split('_')[2])
                self._capture(CAPTURES / f'lis2dw-e0_lis2dw-{name}.csv', note)

    def _capture(self, path, note):
        frequency = 440 * 2 ** ((note - 69) / 12)
        amplitude = 0. if note in self.weak else 900. / (1 + (note - 28) / 20)
        rng = random.Random(note)
        with path.open('w') as out:
            out.write('#time,accel_x,accel_y,accel_z\n')
            for i in range(int(RATE * 1.3)):
                t = 50 + i / RATE
                on = .3 < t - 50 < .3 + .565
                x = (amplitude if on else 0.) * math.sin(2 * math.pi * frequency * t) + rng.gauss(0, 6)
                y = (amplitude * .6 if on else 0.) * math.sin(2 * math.pi * frequency * t + .4) + rng.gauss(0, 6)
                out.write(f'{t:.6f},{x:.3f},{y:.3f},{9810 + rng.gauss(0, 6):.3f}\n')


def make_tuner(player):
    progress = CalibrationProgress(WORK / 'snapphonic' / 'calibration.json')
    motor_tuner = tuner.MotorTuner(progress, None)
    player.cancel = motor_tuner.cancel
    motor_tuner.motor = player
    return motor_tuner, progress


def wait(motor_tuner, progress, limit=600):
    started = time.monotonic()
    while motor_tuner.worker.is_alive():
        motor_tuner.ping()
        if time.monotonic() - started > limit:
            motor_tuner.stop()
            raise AssertionError('tuning did not finish')
        time.sleep(.2)
    return progress.read()


class MapTuning(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(WORK, ignore_errors=True)

    def setUp(self):
        for name in ('calibration', 'calibration-history', 'calibration-runs', 'calibration.json', 'keyboard-presets.json'):
            target = WORK / 'snapphonic' / name
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        engine.MODEL_CACHE.update(key=None, model=None)

    def write_user_map(self):
        presets = {'__active__': True, '__selected__': 'test',
                   '__mix__': {'40': ['Z', 'A'], '48': ['A', 'B', 'Z'], '70': ['B'], '84': ['A', 'B']},
                   'A:40': {'min': 4, 'max': 9}, 'Z:40': {'min': .2, 'max': .5},
                   'A:48': {'min': 2, 'max': 6}, 'B:48': {'min': 2, 'max': 5}, 'Z:48': {'min': .1, 'max': .4},
                   'B:70': {'min': 2, 'max': 6}, 'A:84': {'min': 1, 'max': 3}, 'B:84': {'min': 1, 'max': 3}}
        path = WORK / 'snapphonic' / 'keyboard-presets.json'
        path.write_text(json.dumps(presets))
        return path

    def test_full_run_keeps_map_and_archives_previous_profile(self):
        presets = self.write_user_map()
        before = presets.read_bytes()
        calibration = WORK / 'snapphonic' / 'calibration'
        calibration.mkdir(parents=True)
        (calibration / 'profile.json').write_text('{"schema_version": 4, "old": true}')
        player = FakePlayer(weak=(77,))
        motor_tuner, progress = make_tuner(player)
        state = motor_tuner.start(True)
        self.assertEqual([stage['name'] for stage in state['stages']], ['max_scan', 'analysis', 'save'])
        self.assertEqual(state['stages'][0]['total'], 57 * 2)
        state = wait(motor_tuner, progress)
        self.assertEqual(state['state'], 'completed', state.get('error'))
        # only MAX was measured, for every editor note, with the map's motors
        self.assertTrue(all(point[3] == 1 for point in state['points']))
        self.assertEqual(sorted({point[1] for point in state['points']}), list(range(28, 85)))
        labels = {point[1]: point[2] for point in state['points']}
        self.assertEqual((labels[40], labels[48], labels[70], labels[84]), ('AZ', 'ABZ', 'B', 'AB'))
        self.assertEqual(presets.read_bytes(), before, 'the user map must never be written')
        profile = json.loads((calibration / 'profile.json').read_text())
        self.assertEqual((profile['schema_version'], profile['method']), (5, 'map-max'))
        self.assertEqual(profile['notes']['77']['status'], 'check')
        self.assertEqual(profile['notes']['40']['source'], 'user')
        self.assertEqual(profile['notes']['40']['motors'], {'Z': [.2, .5], 'A': [4, 9]})
        archived = list((WORK / 'snapphonic' / 'calibration-history').glob('*/profile.json'))
        self.assertEqual(len(archived), 1)
        self.assertIn('"old": true', archived[0].read_text())
        status = engine.profile_status()
        self.assertTrue(status['ready'])
        self.assertEqual(status['method'], 'map-max')
        self.assertEqual([item['note'] for item in status['check']], [77])
        self.assertFalse(status['map_changed'])
        # the tuning measured the very waveform songs play: compare the plan of a song with the map
        song = {'format': 'snapphonic-song', 'volume': 100, 'bpm': 120,
                'notes': [{'pitch': pitch, 'startBeat': index, 'durationBeats': 1, 'velocity': 1}
                          for index, pitch in enumerate((40, 48, 70, 84, 60))]}
        events = [event for event in engine.plan(song, transpose=0)['events'] if 'note' in event]
        self.assertEqual(events[0]['profile']['motors'], {'Z': .5, 'A': 9})
        self.assertEqual(events[1]['profile']['motors'], {'A': 6, 'B': 5, 'Z': .4})
        self.assertEqual(events[2]['profile']['steps'], 6)
        self.assertEqual(events[3]['profile']['motors'], {'A': 3, 'B': 3})
        self.assertNotIn('manual_map', events[4]['profile']['flags'])
        # a changed map is reported, never silently "fixed"
        presets.write_text(before.decode().replace('"max": 9', '"max": 10'))
        self.assertTrue(engine.profile_status()['map_changed'])

    def test_resume_after_interruption(self):
        player = FakePlayer()
        motor_tuner, progress = make_tuner(player)
        motor_tuner.start(True)
        deadline = time.monotonic() + 120
        while progress.read()['completed'] < 5 and time.monotonic() < deadline:
            motor_tuner.ping()
            time.sleep(.1)
        motor_tuner.stop()
        state = wait(motor_tuner, progress)
        self.assertEqual(state['state'], 'cancelled')
        done = state['completed']
        self.assertGreaterEqual(done, 5)
        state = motor_tuner.start(True, resume=True)
        self.assertEqual(state['completed'], done)
        state = wait(motor_tuner, progress)
        self.assertEqual(state['state'], 'completed', state.get('error'))
        self.assertTrue(engine.profile_status()['ready'])


if __name__ == '__main__':
    unittest.main()
