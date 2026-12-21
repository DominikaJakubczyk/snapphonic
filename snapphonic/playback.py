import json
import math
import threading
import time
import urllib.request

from .engine import plan
from prototype.waveform import MUSIC_CENTER as CENTER, note_waveform

MOTION_LOCK = threading.Lock()

MOONRAKER = 'http://127.0.0.1:7125'
SHAPER_VERSION = '1.0.4'
HEATERS = ('heater_bed', 'extruder', 'extruder1', 'extruder2', 'extruder3')


class MotorPlayer:
    def __init__(self):
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.worker = None
        self.state = 'idle'
        self.error = None
        self.completed = 0
        self.total = 0

    def _query(self):
        keys = 'webhooks&print_stats&toolhead&motion_report&stepper_enable&idle_timeout&virtual_sdcard&pause_resume&gcode_move&' + '&'.join(HEATERS)
        with urllib.request.urlopen(MOONRAKER + '/printer/objects/query?' + keys, timeout=4) as response:
            return json.load(response)['result']['status']

    def _ready(self, state, moving=False):
        steppers = state['stepper_enable']['steppers']
        return (state['webhooks']['state'] == 'ready'
                and state['print_stats']['state'] in ('standby', 'complete')
                and not state['virtual_sdcard']['is_active']
                and not state['pause_resume']['is_paused']
                and state['toolhead']['homed_axes'] == 'xyz'
                and all(steppers.get('stepper_' + axis) is True for axis in 'xyz')
                and all(state[name]['target'] == 0 for name in HEATERS)
                and state['gcode_move']['speed_factor'] == 1
                and (moving or (state['idle_timeout']['state'] in ('Idle', 'Ready')
                                and abs(state['motion_report']['live_velocity']) < .001)))

    def _send(self, lines, timeout=12):
        request = urllib.request.Request(MOONRAKER + '/printer/gcode/script',
                                         data=json.dumps({'script': '\n'.join(lines)}).encode(),
                                         headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.load(response)
        if result.get('result') != 'ok':
            raise RuntimeError('Klipper rejected a playback command')

    def _shaper_available(self):
        try:
            with urllib.request.urlopen(MOONRAKER + '/printer/objects/query?snapphonic_shaper', timeout=4) as response:
                status = json.load(response)['result']['status']['snapphonic_shaper']
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise RuntimeError('Snapphonic Input Shaper module is not active. Restart Klipper after installation.') from error
        if status.get('version') != SHAPER_VERSION or not status.get('supported') or status.get('active'):
            raise RuntimeError('Snapphonic Input Shaper module is unsupported or already in use')

    def _shaper_begin(self):
        self._send(['M400'], timeout=8)
        for _ in range(50):
            if self.cancel.is_set():
                raise InterruptedError('Snapphonic music mode cancelled')
            state = self._query()
            if self._ready(state):
                break
            if (state['webhooks']['state'] != 'ready'
                    or state['print_stats']['state'] not in ('standby', 'complete')
                    or state['virtual_sdcard']['is_active']
                    or state['pause_resume']['is_paused']):
                raise RuntimeError('Printer became busy before music mode started')
            time.sleep(.2)
        else:
            raise RuntimeError('Printer did not return to idle after positioning')
        with urllib.request.urlopen(MOONRAKER + '/printer/gcode/help', timeout=4) as response:
            commands = json.load(response)['result']
        if not all(name in commands for name in ('SNAPPHONIC_SHAPER_BEGIN',
                                                'SNAPPHONIC_SHAPER_HEARTBEAT',
                                                'SNAPPHONIC_SHAPER_END')):
            raise RuntimeError('Snapphonic RAM Input Shaper module is not installed or active')
        self._send(['SNAPPHONIC_SHAPER_BEGIN BED_CLEAR=1'], timeout=8)
        try:
            with urllib.request.urlopen(MOONRAKER + '/printer/objects/query?snapphonic_shaper', timeout=4) as response:
                status = json.load(response)['result']['status']['snapphonic_shaper']
            if status.get('version') != SHAPER_VERSION or not status.get('supported') or not status.get('active'):
                raise RuntimeError('Snapphonic Input Shaper did not enter music mode')
        except Exception:
            try:
                self._shaper_end()
            except Exception:
                raise RuntimeError('Snapphonic Input Shaper state is unknown. Restart Klipper before printing.')
            raise

    def _shaper_end(self):
        self._send(['M400', 'SNAPPHONIC_SHAPER_END'], timeout=15)
        with urllib.request.urlopen(MOONRAKER + '/printer/objects/query?snapphonic_shaper', timeout=4) as response:
            status = json.load(response)['result']['status']['snapphonic_shaper']
        if status.get('active') is not False:
            raise RuntimeError('Input Shaper restoration was not confirmed')

    def status(self):
        with self.lock:
            return {'state': self.state, 'completed': self.completed, 'total': self.total,
                    'error': self.error}

    def start(self, song, bed_clear, session):
        if bed_clear is not True or not session.status()['active']:
            raise ValueError('Music mode and explicit confirmation of a clear bed are required')
        track = plan(song, transpose=0, mode='equal')
        if track['seconds'] > 45 or len(track['events']) > 2048:
            raise ValueError('The song exceeds the guarded playback limits')
        if not self._ready(self._query()):
            raise RuntimeError('U1 is not homed, idle and safe for playback')
        self._shaper_available()
        with self.lock:
            if self.worker is not None and self.worker.is_alive():
                raise RuntimeError('A song is already playing')
            self.cancel.clear()
            self.error = None
            self.completed = 0
            self.total = len(track['events'])
            if not MOTION_LOCK.acquire(blocking=False):
                raise RuntimeError('Another Snapphonic motor operation is running')
            self.state = 'preparing'
            self.worker = threading.Thread(target=self._run, args=(track, session), daemon=True)
            try:
                self.worker.start()
            except Exception:
                MOTION_LOCK.release()
                raise
        return self.status()

    def stop(self):
        self.cancel.set()
        return self.status()

    def _move_to_center(self, session=None):
        state = self._query()
        x, y, z = state['gcode_move']['gcode_position'][:3]
        if not all(map(math.isfinite, (x, y, z))):
            raise RuntimeError('Unknown toolhead position')
        center = (*CENTER[:2], max(z, CENTER[2]))
        head = state['toolhead']
        if head['position'][2] + center[2] - z > head['axis_maximum'][2] - .1:
            raise RuntimeError('Insufficient Z travel for playback')
        moves = []
        if z < center[2]:
            moves.append(f'G1 Z{center[2]:.8f} F1800')
        if abs(x - center[0]) > .001 or abs(y - center[1]) > .001:
            moves.append(f'G1 X{center[0]:g} Y{center[1]:g} F9000')
        for move in moves:
            if self.cancel.is_set() or not self._ready(self._query(), moving=True):
                raise InterruptedError('Playback positioning interrupted')
            if session is not None and not session.positioning_ping():
                raise InterruptedError('Music session expired while positioning')
            self._send(['SAVE_GCODE_STATE NAME=snapphonic_position', 'G90', move,
                        'M400', 'RESTORE_GCODE_STATE NAME=snapphonic_position MOVE=0'], timeout=15)
        position = self._query()['gcode_move']['gcode_position']
        if any(abs(position[i]-center[i]) > .001 for i in range(3)):
            raise RuntimeError('Playback center was not reached')
        return center

    def _run(self, track, session):
        previous = None
        shaper_active = False
        note_state_saved = False
        try:
            initial = self._query()
            if not self._ready(initial) or not session.status()['active']:
                raise RuntimeError('Printer became busy')
            limits = initial['toolhead']
            previous = (limits['max_velocity'], limits['max_accel'],
                        limits['minimum_cruise_ratio'], limits['square_corner_velocity'])
            restore = ('SET_VELOCITY_LIMIT VELOCITY=%.5f ACCEL=%.5f '
                       'MINIMUM_CRUISE_RATIO=%.5f SQUARE_CORNER_VELOCITY=%.5f') % previous
            if not session.ping()["active"]:
                raise InterruptedError("Music session expired")
            center = self._move_to_center(session)
            self._shaper_begin()
            shaper_active = True
            if not session.ping()["active"]:
                raise InterruptedError("Music session expired")
            self._send(['SAVE_GCODE_STATE NAME=snapphonic_music', 'G90'], timeout=8)
            note_state_saved = True
            last_session_ping = time.monotonic()
            def keep_session():
                nonlocal last_session_ping
                if time.monotonic() - last_session_ping >= 20:
                    if not session.ping()["active"]:
                        raise InterruptedError("Music session expired")
                    last_session_ping = time.monotonic()
            with self.lock:
                self.state = 'playing'
            pending = []
            neutral = f'G1 X{center[0]:g} Y{center[1]:g} Z{center[2]} F'
            dwell_ms = 0
            batch_limit = 160
            for index, event in enumerate(track['events']):
                keep_session()
                if self.cancel.is_set() or not session.status()['active']:
                    raise InterruptedError('Playback stopped')
                high = False
                if 'rest' in event:
                    remaining = round(event['rest'] * 1000)
                    commands = []
                    while remaining > 0:
                        step = min(200, remaining)
                        commands.extend(('SNAPPHONIC_SHAPER_HEARTBEAT', f'G4 P{step}'))
                        remaining -= step
                else:
                    commands, _, gap = note_waveform(event['profile'], event['seconds'], event['gap'], center=center,
                                                     bend=event.get('bend'), vibrato_cents=event.get('vibratoCents', 0),
                                                     vibrato_hz=event.get('vibratoHz', 5),
                                                     attack=event.get('attack', True), release=event.get('release', True))
                    # High-register lines all end at a reversal, so a long note may be cut at any G1:
                    # about 0.75 s of music per request keeps Klipper's queue ahead and Stop responsive.
                    high = event['profile'].get('register') == 'high'
                    batch_limit = (min(1600, round(1.5 * event['profile']['hz'])) if high
                                   else min(768, max(64, round(3 * event['profile']['hz']))))
                    if gap > 0:
                        commands.append(f'G4 P{round(gap * 1000)}')
                for command in commands:
                    pending.append(command)
                    if command.startswith('G4 P'):
                        dwell_ms += int(command[4:])
                    if ((len(pending) >= batch_limit or dwell_ms >= 500)
                            and (command.startswith(neutral) or command.startswith('G4 P')
                                 or (high and command.startswith('G1 ')))):
                        keep_session()
                        state = self._query()
                        if (self.cancel.is_set() or not session.status()['active']
                                or not self._ready(state, moving=True)
                                or any(abs(state['gcode_move']['gcode_position'][j] - center[j]) > .15 for j in range(3))):
                            raise InterruptedError('Playback interrupted')
                        self._send(['SNAPPHONIC_SHAPER_HEARTBEAT', *pending], timeout=10)
                        pending.clear()
                        dwell_ms = 0
                with self.lock:
                    self.completed = index + 1
            if pending:
                keep_session()
                state = self._query()
                if (self.cancel.is_set() or not session.status()['active']
                        or not self._ready(state, moving=True)
                        or any(abs(state['gcode_move']['gcode_position'][j] - center[j]) > .15 for j in range(3))):
                    raise InterruptedError('Playback interrupted')
                self._send(['SNAPPHONIC_SHAPER_HEARTBEAT', *pending], timeout=10)
        except InterruptedError:
            with self.lock:
                self.state = 'stopped'
        except Exception as error:
            with self.lock:
                self.state = 'failed'
                self.error = str(error)[:200]
        finally:
            if note_state_saved:
                try:
                    self._send(['M400', 'RESTORE_GCODE_STATE NAME=snapphonic_music MOVE=0'], timeout=15)
                except Exception:
                    with self.lock:
                        self.state = 'failed'
                        self.error = 'G-code state restoration was not confirmed. Restart Klipper before printing.'
            if shaper_active:
                try:
                    self._shaper_end()
                except Exception:
                    with self.lock:
                        self.state = 'failed'
                        self.error = 'Input Shaper restoration not confirmed. Restart Klipper before printing.'
            if previous is not None:
                try:
                    self._send([restore], timeout=10)
                except Exception:
                    with self.lock:
                        self.state = 'failed'
                        self.error = 'Could not restore Klipper velocity limits. Restart Klipper before printing.'
            with self.lock:
                if self.state == 'playing':
                    self.state = 'stopped' if self.cancel.is_set() else 'completed'
            MOTION_LOCK.release()
