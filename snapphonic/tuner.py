import hashlib
import json
import shutil
import threading
import time
import urllib.request
from pathlib import Path

from .acoustic import AcousticError, Reference, hz
from .engine import DATA_DIR, device_serial
from .playback import MOTION_LOCK, MotorPlayer
from .profile_builder import MAP_STAGE, REPEATS, build_map, map_plan, map_scan_header
from .spectrum import measure, measure_tone
from prototype.waveform import MUSIC_CENTER as CENTER, neutral_batches, note_waveform

# Map-max tuning: every Studio editor note (28-84) is played once per sweep at MAX, with exactly the motors and
# amplitude of the motor map, and measured by the LIS2DW. MIN is never measured: it follows the map.
# Two sweeps over all notes give the repeat check; the map file itself is only read.


class MotorTuner:
    def __init__(self, progress, session):
        self.progress = progress
        self.session = session
        self.motor = MotorPlayer()
        self.cancel = threading.Event()
        self.motor.cancel = self.cancel
        self.lock = threading.Lock()
        self.worker = None
        self.run_id = None
        self.deadline = 0.
        self.xy_cap = 0.
        self.reference = None
        self.plan = []
        self.header = None
        state = self.progress.read()
        if state.get('state') == 'running':
            self.progress.stop('failed', 'Measurement interrupted by Snapphonic service restart. Confirm Klipper limits before another calibration.')

    def _jobs(self):
        return {MAP_STAGE: [(item, repeat) for repeat in range(REPEATS) for item in self.plan]}

    @staticmethod
    def _label(item, repeat):
        return f"mx_{item['note']}_{repeat}"

    def _previous_measurements(self, directory, jobs, serial, run_id, stages):
        if not directory.is_dir() or directory.is_symlink():
            raise RuntimeError('Interrupted calibration directory is missing or unsafe')
        offsets = {stage['name']: stage['completed'] for stage in stages}
        for stage, cases in jobs.items():
            for item, repeat in cases[:offsets.get(stage, 0)]:
                label = self._label(item, repeat)
                record = directory / (label + '.json')
                raw = directory / (label + '.csv')
                if (not record.is_file() or record.is_symlink() or not raw.is_file()
                        or raw.is_symlink() or not 1000 <= raw.stat().st_size < 2_000_000):
                    raise RuntimeError('A previously completed calibration measurement is missing')
                measurement = json.loads(record.read_text(encoding='utf-8'))
                if measurement.get('map_sha256') != self.header['map_sha256']:
                    raise RuntimeError('The motor map changed since the interrupted tuning. Start a new tuning.')
                if (measurement.get('printer_serial') != serial or measurement.get('run_id') != run_id
                        or any(measurement.get(field) != value for field, value in (
                            ('note', item['note']), ('motor', item['motor']), ('repeat', repeat)))
                        or measurement.get('csv_sha256') != hashlib.sha256(raw.read_bytes()).hexdigest()):
                    raise RuntimeError('An interrupted calibration measurement failed integrity checks')
        return offsets

    def start(self, bed_clear, resume=False):
        if bed_clear is not True:
            raise ValueError('Confirm clear build plate and unobstructed XYZ axes before calibration')
        with self.lock:
            if self.worker is not None and self.worker.is_alive():
                raise RuntimeError('Individual calibration is already running')
            state = self.motor._query()
            if not self.motor._ready(state):
                raise RuntimeError('Printer is not homed, idle, cool and ready for motor calibration')
            self.motor._shaper_available()
            with urllib.request.urlopen('http://127.0.0.1:7125/printer/objects/query?configfile', timeout=4) as response:
                config = json.load(response)['result']['status']['configfile']['config']
            for i, axis in enumerate('xyz'):
                bounds = config['stepper_' + axis]
                if not float(bounds.get('position_min', '0')) + .1 < CENTER[i] < float(bounds['position_max']) - .1:
                    raise RuntimeError('Calibration position is outside U1 motion limits')
            self.xy_cap = min(18500., float(state['toolhead']['max_accel']), float(config['printer']['max_accel']))
            if not 1500 <= self.xy_cap <= 18500:
                raise RuntimeError('U1 CoreXY acceleration limits are not suitable for calibration')
            if not shutil.disk_usage(DATA_DIR.parent).free >= 250_000_000:
                raise RuntimeError('Not enough space for individual LIS2DW captures (250 MB required)')
            if not MOTION_LOCK.acquire(blocking=False):
                raise RuntimeError('Another Snapphonic motor operation is running')
            try:
                serial = device_serial()
                if not isinstance(serial, str) or not serial:
                    raise RuntimeError('Could not verify U1 serial number')
                try:
                    self.reference = Reference.load()
                except (AcousticError, OSError, ValueError, KeyError) as error:
                    raise RuntimeError('The built-in acoustic reference is missing or invalid') from error
                try:
                    self.plan = map_plan(self.reference, self.xy_cap, serial)
                except (AcousticError, OSError, ValueError, KeyError, TypeError) as error:
                    raise RuntimeError('The motor map cannot be read for tuning') from error
                self.header = map_scan_header(self.reference, self.xy_cap, self.plan)
                jobs = self._jobs()
                self.cancel.clear()
                plan = {stage: len(cases) for stage, cases in jobs.items() if cases}
                plan.update(analysis=1, save=1)
                if not plan.get(MAP_STAGE):
                    raise RuntimeError('The motor map does not cover the editor notes')
                offsets = None
                if resume:
                    previous = self.progress.read()
                    if (not previous.get('available') or previous['state'] not in ('failed', 'cancelled')
                            or previous['printer_serial'] != serial):
                        raise RuntimeError('No compatible interrupted calibration for this U1')
                    directory = DATA_DIR.parent / 'calibration-runs' / previous['run_id']
                    offsets = self._previous_measurements(directory, jobs, serial, previous['run_id'],
                                                          json.loads(self.progress.path.read_text())['stages'])
                    run = self.progress.resume(plan, serial)
                else:
                    run = self.progress.begin(plan, serial)
                self.run_id = run['run_id']
                self.deadline = time.monotonic() + 60
                self.worker = threading.Thread(target=self._run, args=(serial, jobs, offsets), daemon=True)
                try:
                    self.worker.start()
                except Exception:
                    self.progress.stop('failed', 'Could not start calibration worker')
                    raise
            except BaseException:
                MOTION_LOCK.release()
                raise
        return self.progress.read()

    def stop(self):
        self.cancel.set()
        return self.progress.read()

    def ping(self):
        with self.lock:
            if self.worker is not None and self.worker.is_alive() and not self.cancel.is_set():
                self.deadline = time.monotonic() + 60
        return self.progress.read()

    def _ready(self):
        if time.monotonic() > self.deadline:
            raise InterruptedError('Calibration stopped after losing contact with Snapphonic Studio')
        if self.cancel.is_set():
            raise InterruptedError('Calibration cancelled')
        state = self.motor._query()
        if not self.motor._ready(state, moving=True):
            raise RuntimeError('U1 became busy, lost homing or activated a heater')
        if any(abs(state['gcode_move']['gcode_position'][i] - self.center[i]) > .15 for i in range(3)):
            raise RuntimeError('Calibration center changed unexpectedly')

    def _capture(self, directory, item, repeat):
        self._ready()
        label = self._label(item, repeat)
        capture_name = 'sc' + self.run_id[:9] + '_' + label.replace('-', 'm')
        path = Path('/tmp') / ('lis2dw-e0_lis2dw-' + capture_name + '.csv')
        if path.exists() or path.is_symlink():
            raise RuntimeError('Accelerometer output already exists: ' + capture_name)
        # The very waveform a song plays for this note at full volume (map motors and MAX amplitude).
        commands, _, _ = note_waveform(dict(item['profile']), .565, 0, center=self.center)
        measured = False
        original = self.motor._query()['toolhead']
        restore = ('SET_VELOCITY_LIMIT VELOCITY=%.5f ACCEL=%.5f '
                   'MINIMUM_CRUISE_RATIO=%.5f SQUARE_CORNER_VELOCITY=%.5f') % (
                       original['max_velocity'], original['max_accel'],
                       original['minimum_cruise_ratio'], original['square_corner_velocity'])
        started = False
        try:
            self.motor._send(['SNAPPHONIC_SHAPER_HEARTBEAT',
                              'ACCELEROMETER_MEASURE CHIP=e0_lis2dw', 'G4 P180'], timeout=8)
            started = True
            active_limit = None
            for batch in neutral_batches(commands, center=self.center):
                self._ready()
                prefix = [active_limit] if active_limit and not batch[0].startswith('SET_VELOCITY_LIMIT') else []
                for command in batch:
                    if command.startswith('SET_VELOCITY_LIMIT'):
                        active_limit = command
                self.motor._send(['SNAPPHONIC_SHAPER_HEARTBEAT',
                                  'SAVE_GCODE_STATE NAME=snapphonic_scan', 'G90', *prefix, *batch,
                                  'M400', restore, 'RESTORE_GCODE_STATE NAME=snapphonic_scan MOVE=0'], timeout=14)
            self.motor._send(['M400', 'G4 P120', 'ACCELEROMETER_MEASURE CHIP=e0_lis2dw NAME=' + capture_name], timeout=12)
            measured = True
            started = False
            for _ in range(40):
                if path.is_file() and path.stat().st_size >= 1000:
                    break
                time.sleep(.1)
            if not path.is_file() or path.is_symlink() or not 1000 <= path.stat().st_size < 2_000_000:
                raise RuntimeError('LIS2DW failed to save a valid capture')
            name = label + '.csv'
            raw = path.read_bytes()
            (directory / name).write_bytes(raw)
            return self._store(directory, label, item, repeat, raw)
        finally:
            if started:
                try:
                    self.motor._send(['M400', 'ACCELEROMETER_MEASURE CHIP=e0_lis2dw NAME=abort' + self.run_id[:9]], timeout=12)
                except Exception:
                    pass
            try:
                self.motor._send([restore], timeout=10)
            except Exception as error:
                raise RuntimeError('Klipper motion limits could not be restored. Restart the Klipper firmware.') from error
            if measured:
                path.unlink(missing_ok=True)

    def _store(self, directory, label, item, repeat, raw):
        frequency = hz(item['note'])
        path = directory / (label + '.csv')
        result = measure(path, frequency)
        try:
            tone = measure_tone(path, frequency)
        except ValueError:
            tone = {'tone_rms': 0., 'tone_floor': 0., 'tone_snr_db': 0., 'tone_hz': 0.,
                    'tone_bursts': 0, 'tone_burst_spread': 0.}
        result.update(tone, note=item['note'], motor=item['motor'], motors=item['motors'], source=item['source'],
                      level=1., repeat=repeat, map_sha256=self.header['map_sha256'],
                      printer_serial=self.serial, run_id=self.run_id, csv_sha256=hashlib.sha256(raw).hexdigest())
        (directory / (label + '.json')).write_text(json.dumps(result, separators=(',', ':')) + '\n', encoding='utf-8')
        return result

    def _run(self, serial, jobs, offsets=None):
        self.serial = serial
        directory = DATA_DIR.parent / 'calibration-runs' / self.run_id
        limits = None
        stages = {stage: 'completed' for stage, cases in jobs.items()
                  if offsets is not None and offsets.get(stage, 0) == len(cases)}
        shaper_active = False
        try:
            if offsets is None:
                if directory.exists() or directory.is_symlink():
                    raise RuntimeError('Calibration run directory already exists')
                directory.mkdir(parents=True, mode=0o700)
            elif not directory.is_dir() or directory.is_symlink():
                raise RuntimeError('Calibration run directory is unavailable')
            state = self.motor._query()
            if not self.motor._ready(state):
                raise RuntimeError('Printer became busy before calibration')
            limits = state['toolhead']
            self.center = self.motor._move_to_center()
            self.motor._shaper_begin()
            shaper_active = True
            for stage, cases in jobs.items():
                for i in range(offsets.get(stage, 0) if offsets else 0, len(cases)):
                    item, repeat = cases[i]
                    result = self._capture(directory, item, repeat)
                    self.progress.advance(stage, {'note': item['note'], 'motor': item['motor'], 'level': 'max',
                                                   'rms': result['rms'],
                                                   'hz': result.get('tone_hz') if result.get('tone_bursts') and result.get('tone_hz') else result.get('hz'),
                                                   'snr': result.get('tone_snr_db'), 'thd': result.get('thd'),
                                                   'harmonics': result.get('harmonics_rms')})
                    if i % 24 == 23:
                        for _ in range(15):
                            if self.cancel.wait(.25):
                                raise InterruptedError('Calibration cancelled')
                stages[stage] = 'completed'
            self.motor._shaper_end()
            shaper_active = False
            (directory / 'scan.json').write_text(json.dumps({
                'printer_serial': serial, 'run_id': self.run_id, 'state': 'measurements_completed', 'stages': stages,
                **self.header}), encoding='utf-8')
            self.progress.advance('analysis')
            if self.cancel.is_set() or time.monotonic() > self.deadline:
                raise InterruptedError('Calibration cancelled or Studio connection lost')
            restore = ('SET_VELOCITY_LIMIT VELOCITY=%.5f ACCEL=%.5f '
                       'MINIMUM_CRUISE_RATIO=%.5f SQUARE_CORNER_VELOCITY=%.5f') % (
                           limits['max_velocity'], limits['max_accel'],
                           limits['minimum_cruise_ratio'], limits['square_corner_velocity'])
            self.motor._send([restore], timeout=10)
            limits = None
            build_map(directory, serial)
            self.progress.advance('save')
            self.progress.finish()
        except InterruptedError as error:
            self.progress.stop('cancelled', error)
        except Exception as error:
            self.progress.stop('failed', error)
        finally:
            try:
                if shaper_active:
                    try:
                        self.motor._shaper_end()
                    except Exception:
                        self.progress.stop('failed', 'Input Shaper restoration not confirmed. Restart Klipper before printing.')
                if limits is not None:
                    restore = ('SET_VELOCITY_LIMIT VELOCITY=%.5f ACCEL=%.5f '
                               'MINIMUM_CRUISE_RATIO=%.5f SQUARE_CORNER_VELOCITY=%.5f') % (
                                   limits['max_velocity'], limits['max_accel'],
                                   limits['minimum_cruise_ratio'], limits['square_corner_velocity'])
                    try:
                        self.motor._send([restore], timeout=10)
                    except Exception:
                        self.progress.stop('failed', 'Cannot restore motion limits. Restart Klipper.')
            finally:
                MOTION_LOCK.release()
