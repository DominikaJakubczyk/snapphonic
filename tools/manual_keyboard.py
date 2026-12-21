import json
import math
import os
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, '/oem/printer_data/snapphonic/app')
os.environ.setdefault('SNAPPHONIC_DATA_DIR', '/home/lava/printer_data/snapphonic/projects')

from prototype.waveform import HIGH_LAST, HIGH_STEPS, SD, manual_step_cap, note_waveform
from snapphonic.acoustic import hz, level_cap
from snapphonic.engine import profiles
from snapphonic.playback import MOTION_LOCK, MotorPlayer
from snapphonic.session import MusicSession

ROOT = Path(__file__).resolve().parent
SAVE = Path('/home/lava/printer_data/snapphonic/keyboard-presets.json')
PROFILE_STORE = SAVE.with_name('keyboard-profiles.json')
MODEL = profiles()
SESSION = MusicSession()
LOCK = threading.RLock()
PRESETS = {}
PROFILES = {}
HOMING = False
HOME_ERROR = None
KEY_LAST = 96

if SAVE.is_file() and not SAVE.is_symlink() and SAVE.stat().st_size < 200000:
    try:
        data = json.loads(SAVE.read_text())
        if isinstance(data, dict):
            PRESETS = data
    except (ValueError, OSError):
        pass


if PROFILE_STORE.is_file() and not PROFILE_STORE.is_symlink() and PROFILE_STORE.stat().st_size < 2000000:
    try:
        stored = json.loads(PROFILE_STORE.read_text())
        if (isinstance(stored, dict) and stored.get('version') == 1
                and stored.get('printer_serial') == MODEL.profile['printer_serial']
                and isinstance(stored.get('profiles'), dict)):
            PROFILES = stored['profiles']
    except (ValueError, OSError, UnicodeError, KeyError):
        pass


def factory(note, motor):
    if motor not in ('A', 'B', 'Z') or not 28 <= note <= KEY_LAST or motor == 'Z' and note > 65:
        return None
    if motor != 'Z':
        frequency = 2000 if note == 96 else hz(note)
        cap = manual_step_cap(frequency)
        record = MODEL.profile.get('motors', {}).get(motor, {}).get('notes', {}).get(str(note), {})
        measured = record.get('status') == 'ok' and note <= 65
        if note <= 65:
            old = (record['min']['level'], record['max']['level']) if measured else MODEL.reference.device_levels(motor, note)
            if old is None:
                old = (.2, .8)
            factor = min(75 * frequency, 18500) / (32 * frequency * frequency * SD)
            low = max(1, min(cap, round(old[0] * factor)))
            high = min(cap, max(8, round(old[1] * factor), low))
        else:
            low = min(cap, 2 if note <= 84 else 1)
            high = cap if note > 84 else min(cap, max(low, HIGH_STEPS.get(note, 1)))
        return {'min': low, 'max': high, 'cap': cap, 'measured': measured,
                'high': True, 'experimental': note > 84 or cap > HIGH_STEPS.get(note, 8), 'method': 'steps'}
    cap = level_cap(motor, note)
    if cap < .005:
        return None
    record = MODEL.profile.get('motors', {}).get(motor, {}).get('notes', {}).get(str(note), {})
    measured = record.get('status') == 'ok'
    values = (record['min']['level'], record['max']['level']) if measured else MODEL.reference.device_levels(motor, note)
    if values is None:
        values = (min(cap, max(.005, cap * .25)), min(cap, .65))
    lo = round(max(.001, min(cap, values[0])), 3)
    hi = round(max(lo, min(cap, values[1])), 3)
    return {'min': lo, 'max': hi, 'cap': cap, 'measured': measured, 'high': False, 'method': 'acceleration'}


def levels(note, motor):
    values = factory(note, motor)
    if values is None:
        return None
    override = PRESETS.get(f'{motor}:{note}')
    if isinstance(override, dict):
        try:
            lo, hi = float(override['min']), float(override['max'])
            if math.isfinite(lo) and math.isfinite(hi) and (1 <= lo <= hi <= values['cap'] if values['high']
                                                           else .001 <= lo <= hi <= values['cap']):
                values.update(min=int(lo) if values['high'] else lo,
                              max=int(hi) if values['high'] else hi, custom=True)
        except (ValueError, KeyError, TypeError):
            pass
    return values


def safe():
    state = PLAYER._query()
    return state, state['webhooks']['state'] == 'ready' and state['print_stats']['state'] in ('standby', 'complete') and not state['virtual_sdcard']['is_active'] and not state['pause_resume']['is_paused'] and all(state[k]['target'] == 0 for k in ('heater_bed', 'extruder', 'extruder1', 'extruder2', 'extruder3'))


def external_idle():
    with urllib.request.urlopen('http://127.0.0.1:8765/api/v1/playback', timeout=2) as response:
        current = json.load(response)
    with urllib.request.urlopen('http://127.0.0.1:8765/api/v1/calibration', timeout=2) as response:
        calibration = json.load(response)
    return current.get('state') not in ('playing', 'preparing') and calibration.get('state') != 'running'


def motors_for(note):
    saved = PRESETS.get('__mix__', {}).get(str(note))
    if isinstance(saved, list) and saved and len(saved) == len(set(saved)) and all(factory(note, motor) is not None for motor in saved):
        return saved
    return ['A']


def profile(note, motors, mode):
    mix = {motor: levels(note, motor)[mode] for motor in motors}
    frequency = 2000 if note == 96 else hz(note)
    if len(mix) > 1:
        return {'hz': frequency, 'motors': mix, 'motor': ''.join(motors),
                'register': 'high', 'manual_steps': True, 'level': 1., 'zlevel': 0., 'phase': 1}
    motor = motors[0]
    if motor == 'Z':
        return {'hz': frequency, 'motor': motor, 'level': mix[motor], 'zlevel': 0., 'phase': 1}
    return {'hz': frequency, 'motor': motor, 'level': mix[motor] / manual_step_cap(frequency),
            'steps': int(mix[motor]), 'register': 'high', 'manual_steps': True,
            'zlevel': 0., 'phase': 1}


class AuditionPlayer(MotorPlayer):
    def __init__(self):
        super().__init__()
        self.pending = None
        self.last_browser = 0.
        self.last_action = 0.
        self.armed = False
        self.current = None
        self.waiting = False
        self.last_heartbeat = 0.

    def status(self):
        with self.lock:
            return {'state': self.state, 'completed': self.completed, 'total': self.total,
                    'error': self.error, 'armed': self.armed, 'current': self.current, 'waiting': self.waiting}

    def arm(self, events=None):
        with self.lock:
            now = time.monotonic()
            self.last_browser = now
            if self.last_action == 0 or events is not None:
                self.last_action = now
            if self.worker is not None and self.worker.is_alive():
                if self.cancel.is_set():
                    raise RuntimeError('Kończenie poprzedniego odtwarzania')
                if events is not None:
                    self.pending = events
                    self.total = len(events)
                    self.completed = 0
                return self.status_unlocked()
            state, okay = safe()
            if not okay or not self._ready(state):
                raise RuntimeError('Najpierw zbazuj XYZ. Drukarka musi być zimna i bezczynna')
            if not external_idle():
                raise RuntimeError('Inne odtwarzanie lub strojenie Snapphonic jest aktywne')
            if not MOTION_LOCK.acquire(blocking=False):
                raise RuntimeError('Inny ruch silników jest aktywny')
            self.cancel.clear()
            self.error = None
            self.pending = events
            self.completed = 0
            self.total = len(events) if events else 0
            self.state = 'preparing'
            self.worker = threading.Thread(target=self._audition, daemon=True)
            try:
                self.worker.start()
            except BaseException:
                MOTION_LOCK.release()
                raise
            return self.status_unlocked()

    def status_unlocked(self):
        return {'state': self.state, 'completed': self.completed, 'total': self.total,
                'error': self.error, 'armed': self.armed, 'current': self.current, 'waiting': self.waiting}

    def stop(self):
        with self.lock:
            self.cancel.set()
            self.pending = None
            return self.status_unlocked()

    def _shaper_status(self):
        with urllib.request.urlopen('http://127.0.0.1:7125/printer/objects/query?snapphonic_shaper', timeout=4) as response:
            return json.load(response)['result']['status']['snapphonic_shaper']

    def _audition(self):
        previous = None
        shaper = False
        saved = False
        started = False
        try:
            state = self._query()
            if not self._ready(state):
                raise RuntimeError('Drukarka utraciła gotowość')
            deadline = time.monotonic() + 26
            while True:
                if self.cancel.is_set():
                    raise InterruptedError('Odtwarzanie zatrzymane')
                if not external_idle():
                    raise RuntimeError('Inne odtwarzanie lub strojenie Snapphonic jest aktywne')
                shaper_status = self._shaper_status()
                if not shaper_status.get('supported') or shaper_status.get('version') != '1.0.4':
                    raise RuntimeError('Wymagany moduł Input Shapera nie jest zainstalowany')
                if not shaper_status.get('active'):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError('Input Shaper jest zajęty przez inną sesję. Nie przejmuję sterowania.')
                with self.lock:
                    self.state = 'connecting'
                    self.waiting = True
                time.sleep(.35)
            with self.lock:
                self.waiting = False
            state = self._query()
            if not self._ready(state):
                raise RuntimeError('Drukarka utraciła gotowość podczas ponownego łączenia')
            limits = state['toolhead']
            previous = (limits['max_velocity'], limits['max_accel'], limits['minimum_cruise_ratio'],
                        limits['square_corner_velocity'])
            SESSION.start()
            started = True
            center = self._move_to_center(SESSION)
            self._shaper_begin()
            shaper = True
            self._send(['SAVE_GCODE_STATE NAME=snapphonic_music', 'G90'], timeout=8)
            saved = True
            with self.lock:
                self.armed = True
                self.state = 'idle'
                self.last_heartbeat = time.monotonic()
            while not self.cancel.is_set():
                with self.lock:
                    events = self.pending
                    self.pending = None
                    now = time.monotonic()
                    expired = now - self.last_browser > 90 or now - self.last_action > 3600 and self.last_action > 0
                if expired:
                    break
                if events:
                    with self.lock:
                        self.state = 'playing'
                        self.completed = 0
                        self.total = len(events)
                    for index, event in enumerate(events):
                        if self.cancel.is_set() or self.pending is not None:
                            break
                        state = self._query()
                        if not self._ready(state, moving=True):
                            raise RuntimeError('Drukarka przerwała bezpieczne odtwarzanie')
                        if 'rest' in event:
                            self._send(['SNAPPHONIC_SHAPER_HEARTBEAT', f'G4 P{round(event["rest"] * 1000)}'], timeout=8)
                        else:
                            commands, _, _ = note_waveform(event['profile'], event['seconds'], 0,
                                                            center=center)
                            high = event['profile'].get('register') == 'high'
                            count = max(80, round((.35 if high else 1.) * event['profile']['hz']))
                            batch = []
                            for line in commands:
                                batch.append(line)
                                if len(batch) >= count and line.startswith('G1 '):
                                    self._send(['SNAPPHONIC_SHAPER_HEARTBEAT', *batch], timeout=10)
                                    batch.clear()
                                    if self.cancel.is_set():
                                        break
                            if batch:
                                self._send(['SNAPPHONIC_SHAPER_HEARTBEAT', *batch], timeout=10)
                            self._send(['M400'], timeout=10)
                        with self.lock:
                            self.completed = index + 1
                    with self.lock:
                        self.state = 'idle'
                    continue
                if now - self.last_heartbeat > 3:
                    state = self._query()
                    if not self._ready(state, moving=True):
                        raise RuntimeError('Stan drukarki zmienił się podczas odsłuchu')
                    self._send(['SNAPPHONIC_SHAPER_HEARTBEAT'], timeout=5)
                    if not SESSION.ping()['active']:
                        raise RuntimeError('Sesja muzyczna wygasła')
                    self.last_heartbeat = time.monotonic()
                time.sleep(.09)
        except InterruptedError:
            with self.lock:
                self.state = 'stopped'
        except Exception as error:
            with self.lock:
                self.state = 'failed'
                self.error = str(error)[:200]
        finally:
            if saved:
                try:
                    self._send(['M400', f'G1 X{center[0]:g} Y{center[1]:g} Z{center[2]} F120',
                                'M400', 'RESTORE_GCODE_STATE NAME=snapphonic_music MOVE=0'], timeout=15)
                except Exception:
                    with self.lock:
                        self.state = 'failed'
                        self.error = 'Nie udało się potwierdzić przywrócenia G-code. Uruchom ponownie Klipper.'
            if shaper:
                try:
                    self._shaper_end()
                except Exception:
                    with self.lock:
                        self.state = 'failed'
                        self.error = 'Nie udało się przywrócić Input Shapera. Uruchom ponownie Klipper.'
            if previous is not None:
                try:
                    self._send(['SET_VELOCITY_LIMIT VELOCITY=%.5f ACCEL=%.5f MINIMUM_CRUISE_RATIO=%.5f SQUARE_CORNER_VELOCITY=%.5f' % previous], timeout=10)
                except Exception:
                    with self.lock:
                        self.state = 'failed'
                        self.error = 'Nie udało się przywrócić ograniczeń ruchu. Uruchom ponownie Klipper.'
            if started:
                SESSION.stop()
            with self.lock:
                self.armed = False
                self.waiting = False
                self.current = None
                if self.state in ('idle', 'playing', 'preparing'):
                    self.state = 'stopped' if self.cancel.is_set() else 'completed'
            MOTION_LOCK.release()


PLAYER = AuditionPlayer()


def play(data):
    mode = data.get('mode')
    if mode not in ('min', 'max') or data.get('bedClear') is not True:
        raise ValueError('Wybierz MIN/MAX i potwierdź pusty stół')
    duration = data.get('duration')
    if type(duration) not in (int, float) or not .1 <= duration <= .7:
        raise ValueError('Długość nuty musi wynosić 0.1-0.7 s')
    start = data.get('start')
    end = data.get('end', start)
    if type(start) is not int or type(end) is not int or not 28 <= start <= end <= KEY_LAST:
        raise ValueError('Nieprawidłowy zakres nut')
    if end - start + 1 > 69 or (end - start + 1) * (duration + .05) > 40:
        raise ValueError('Sekwencja jest za długa')
    events = []
    audition = data.get('solo')
    override = data.get('motors')
    if override is not None and (start != end or audition is not None or not isinstance(override, list)
                                 or not 1 <= len(override) <= 3 or len(override) != len(set(override))
                                 or any(motor not in ('A', 'B', 'Z') for motor in override)):
        raise ValueError('Nieprawidłowa kombinacja silników')
    for note in range(start, end + 1):
        motors = override if override is not None else ([audition] if audition else motors_for(note))
        if not motors or any(factory(note, motor) is None for motor in motors):
            raise ValueError('Ta nuta nie jest dostępna na wybranym silniku')
        events.append({'note': note, 'profile': profile(note, motors, mode),
                       'seconds': duration, 'gap': 0.})
        if end > start:
            events.append({'rest': .05})
    PLAYER.arm(events)
    return {'ok': True, 'notes': sum('note' in event for event in events)}


def home():
    global HOMING, HOME_ERROR
    with LOCK:
        if HOMING or PLAYER.worker is not None and PLAYER.worker.is_alive():
            raise RuntimeError('Trwa inny ruch drukarki')
        state, okay = safe()
        if not okay or state['idle_timeout']['state'] not in ('Ready', 'Idle'):
            raise RuntimeError('Drukarka jest zajeta lub podgrzewana')
        if not external_idle():
            raise RuntimeError('Inna operacja Snapphonic jest aktywna')
        with urllib.request.urlopen('http://127.0.0.1:7125/printer/objects/query?snapphonic_shaper', timeout=4) as response:
            shaper = json.load(response)['result']['status']['snapphonic_shaper']
        if shaper.get('active') or not shaper.get('supported'):
            raise RuntimeError('Input Shaper jest zajety')
        HOMING, HOME_ERROR = True, None

    def run():
        global HOMING, HOME_ERROR
        try:
            PLAYER._send(['G28', 'M400'], timeout=150)
            state = PLAYER._query()
            if state['toolhead']['homed_axes'] != 'xyz':
                raise RuntimeError('Bazowanie XYZ nie zostalo potwierdzone')
        except Exception as error:
            HOME_ERROR = str(error)[:160]
        finally:
            with LOCK:
                HOMING = False

    threading.Thread(target=run, daemon=True).start()
    return {'ok': True}


def persist():
    if SAVE.is_symlink():
        raise ValueError('Nieprawidłowy plik zapisów')
    SAVE.parent.mkdir(parents=True, exist_ok=True)
    path = SAVE.with_suffix('.tmp')
    if path.exists() and path.is_symlink():
        raise ValueError('Nieprawidłowy plik tymczasowy')
    path.write_text(json.dumps(PRESETS, ensure_ascii=False, indent=2))
    os.chmod(path, 0o600)
    os.replace(path, SAVE)


def validate_snapshot(settings):
    if not isinstance(settings, dict):
        raise ValueError('Nieprawidłowa zawartość profilu')
    mapping = settings.get('__mix__', {})
    if not isinstance(mapping, dict):
        raise ValueError('Nieprawidłowa mapa silników')
    output = {'__mix__': {}, '__confirmed__': {}}
    for note_text, motors in mapping.items():
        try:
            note = int(note_text)
        except (ValueError, TypeError):
            raise ValueError('Nieprawidłowa nuta w profilu')
        if (str(note) != note_text or not 28 <= note <= KEY_LAST or not isinstance(motors, list)
                or not 1 <= len(motors) <= 3 or len(motors) != len(set(motors))
                or any(factory(note, motor) is None for motor in motors)):
            raise ValueError('Nieprawidłowa kombinacja silników w profilu')
        output['__mix__'][note_text] = motors[:]
    confirmed = settings.get('__confirmed__', {})
    if not isinstance(confirmed, dict):
        raise ValueError('Nieprawidłowe potwierdzenia nut')
    for note_text, value in confirmed.items():
        if (not isinstance(note_text, str) or not note_text.isdecimal()
                or not 28 <= int(note_text) <= 90 or str(int(note_text)) != note_text
                or value is not True or note_text not in output['__mix__']):
            raise ValueError('Nieprawidłowe potwierdzenie nuty')
        output['__confirmed__'][note_text] = True
    for key, entry in settings.items():
        if key in ('__mix__', '__confirmed__'):
            continue
        if not isinstance(key, str) or ':' not in key:
            raise ValueError('Nieprawidłowy parametr profilu')
        motor, note_text = key.split(':', 1)
        try:
            note = int(note_text)
        except (ValueError, TypeError):
            raise ValueError('Nieprawidłowa nuta w profilu')
        limits = factory(note, motor) if str(note) == note_text else None
        if limits is None or not isinstance(entry, dict):
            raise ValueError('Nieprawidłowy parametr silnika')
        lo, hi = entry.get('min'), entry.get('max')
        if (type(lo) not in (int, float) or type(hi) not in (int, float)
                or not math.isfinite(lo) or not math.isfinite(hi)
                or not (1 <= lo <= hi <= limits['cap'] if limits['high']
                        else .001 <= lo <= hi <= limits['cap'])
                or (limits['high'] and (type(lo) is not int or type(hi) is not int))):
            raise ValueError('Nieprawidłowy poziom silnika w profilu')
        output[key] = {'min': lo, 'max': hi}
    return output


def profile_name(data):
    name = data.get('name')
    if (type(name) is not str or not 1 <= len(name.strip()) <= 48
            or any(ord(char) < 32 or char in ('/', chr(92)) for char in name)):
        raise ValueError('Nazwa profilu musi mieć od 1 do 48 znaków')
    return name.strip()


def persist_profiles():
    if PROFILE_STORE.is_symlink():
        raise ValueError('Nieprawidłowy plik profili')
    PROFILE_STORE.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps({'version': 1, 'printer_serial': MODEL.profile['printer_serial'],
                      'profiles': PROFILES}, ensure_ascii=False, separators=(',', ':'))
    if len(raw.encode('utf-8')) >= 2000000:
        raise ValueError('Przekroczono limit zapisanych profili')
    path = PROFILE_STORE.with_suffix('.tmp')
    if path.is_symlink():
        raise ValueError('Nieprawidłowy plik tymczasowy profili')
    path.write_text(raw)
    os.chmod(path, 0o600)
    os.replace(path, PROFILE_STORE)


class Handler(BaseHTTPRequestHandler):
    def respond(self, code, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in ('/', '/index.html'):
            raw = (ROOT / 'manual_keyboard.html').read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif path == '/api/state':
            try:
                state, ok = safe()
                self.respond(200, {'printer': ok, 'homed': state['toolhead']['homed_axes'] == 'xyz',
                                   'motors': state['stepper_enable']['steppers'],
                                   'playing': PLAYER.status(), 'homing': HOMING, 'homeError': HOME_ERROR,
                                   'cleaning': PLAYER.worker is not None and PLAYER.worker.is_alive() and PLAYER.cancel.is_set(),
                                   'manualActive': PRESETS.get('__active__') is True,
                                   'selectedProfile': PRESETS.get('__selected__', ''),
                                   'profileDirty': PRESETS.get('__dirty__') is True,
                                   'confirmedNotes': sorted(int(note) for note, value in PRESETS.get('__confirmed__', {}).items()
                                                            if value is True and str(note).isdecimal() and 28 <= int(note) <= 90),
                                   'profiles': sorted(PROFILES),
                                   'mix': {str(note): motors_for(note) for note in range(28, KEY_LAST + 1)},
                                   'notes': {str(note): {motor: levels(note, motor)
                                   for motor in ('A', 'B', 'Z') if levels(note, motor) is not None}
                                   for note in range(28, KEY_LAST + 1)}})
            except Exception as error:
                self.respond(503, {'error': str(error)[:160]})
        elif path == '/api/export':
            with LOCK:
                confirmed = PRESETS.get('__confirmed__', {})
                report = []
                for note in range(28, 91):
                    selected = motors_for(note)
                    values = {}
                    for motor in selected:
                        settings = levels(note, motor)
                        original = MODEL.profile.get('motors', {}).get(motor, {}).get('notes', {}).get(str(note), {})
                        measured = original.get('status') == 'ok'
                        values[motor] = {
                            'min': settings['min'], 'max': settings['max'],
                            'cap': settings['cap'],
                            'unit': 'microsteps' if settings['high'] else 'acceleration',
                            'manual_override': settings.get('custom', False),
                            'calibration': ({
                                'min': {'level': original['min']['level'], 'rms': original['min']['rms']},
                                'max': {'level': original['max']['level'], 'rms': original['max']['rms']},
                            } if measured else None),
                        }
                    report.append({'note': note, 'hz': hz(note), 'confirmed': str(note) in confirmed,
                                   'motors': selected, 'settings': values})
                self.respond(200, {
                    'format': 'snapphonic-u1-manual-map', 'version': 3,
                    'printer_serial': MODEL.profile['printer_serial'],
                    'profile_name': PRESETS.get('__selected__', ''),
                    'unsaved_changes': PRESETS.get('__dirty__') is True,
                    'active': PRESETS.get('__active__') is True,
                    'confirmed': sum(item['confirmed'] for item in report),
                    'total': len(report), 'notes': report,
                    'calibration_notice': 'LIS2DW RMS recorded at automatic calibration levels, not at manually selected levels',
                })
        elif path == '/favicon.ico':
            self.send_response(204)
            self.end_headers()
        else:
            self.send_error(404)

    def do_POST(self):
        if self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/json':
            self.respond(415, {'error': 'Wymagany JSON'})
            return
        origin = self.headers.get('Origin')
        if origin and origin != 'http://' + self.headers.get('Host', ''):
            self.respond(403, {'error': 'Inne zrodlo zablokowane'})
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size < 4096:
                raise ValueError('Nieprawidlowy rozmiar danych')
            data = json.loads(self.rfile.read(size))
            if self.path == '/api/play':
                result = play(data)
            elif self.path == '/api/arm':
                if data.get('bedClear') is not True:
                    raise ValueError('Potwierdź pusty stół')
                result = PLAYER.arm()
            elif self.path == '/api/ping':
                with PLAYER.lock:
                    PLAYER.last_browser = time.monotonic()
                result = {'ok': True, 'armed': PLAYER.armed}
            elif self.path == '/api/stop':
                PLAYER.stop()
                result = {'ok': True}
            elif self.path == '/api/home':
                if data.get('bedClear') is not True:
                    raise ValueError('Potwierdz pusty stol przed bazowaniem')
                result = home()
            elif self.path == '/api/mix':
                note, motors = data.get('note'), data.get('motors')
                if type(note) is not int or not 28 <= note <= KEY_LAST or not isinstance(motors, list) or not motors:
                    raise ValueError('Wybierz przynajmniej jeden silnik')
                if len(motors) != len(set(motors)) or any(factory(note, motor) is None for motor in motors):
                    raise ValueError('Niedostępny silnik dla tej nuty')
                with LOCK:
                    PRESETS.setdefault('__mix__', {})[str(note)] = motors
                    PRESETS.setdefault('__confirmed__', {}).pop(str(note), None)
                    PRESETS['__dirty__'] = True
                    PRESETS['__active__'] = False
                    persist()
                with PLAYER.lock:
                    PLAYER.last_action = time.monotonic()
                result = {'ok': True}
            elif self.path == '/api/note/confirm':
                note = data.get('note')
                if type(note) is not int or not 28 <= note <= 90:
                    raise ValueError('Nieprawidłowa nuta')
                with LOCK:
                    PRESETS.setdefault('__mix__', {})[str(note)] = motors_for(note)
                    PRESETS.setdefault('__confirmed__', {})[str(note)] = True
                    PRESETS['__dirty__'] = True
                    PRESETS['__active__'] = False
                    persist()
                result = {'ok': True, 'note': note}
            elif self.path == '/api/profile/save':
                name = profile_name(data)
                with LOCK:
                    if name in PROFILES and data.get('replace') is not True:
                        raise ValueError('Profil o tej nazwie już istnieje')
                    if name not in PROFILES and len(PROFILES) >= 20:
                        raise ValueError('Limit 20 profili')
                    settings = validate_snapshot({key: value for key, value in PRESETS.items()
                                                  if not key.startswith('__') or key in ('__mix__', '__confirmed__')})
                    if not settings['__mix__'] and len(settings) == 1:
                        raise ValueError('Najpierw dostrój przynajmniej jedną nutę')
                    before = PROFILES.get(name)
                    PROFILES[name] = {'saved_at': int(time.time()), 'settings': settings}
                    try:
                        persist_profiles()
                    except Exception:
                        if before is None:
                            PROFILES.pop(name, None)
                        else:
                            PROFILES[name] = before
                        raise
                    PRESETS['__selected__'] = name
                    PRESETS['__dirty__'] = False
                    persist()
                result = {'ok': True, 'name': name}
            elif self.path == '/api/profile/load':
                name = profile_name(data)
                with LOCK:
                    if PLAYER.worker is not None and PLAYER.worker.is_alive() or HOMING:
                        raise RuntimeError('Najpierw zakończ odsłuch lub bazowanie')
                    saved = PROFILES.get(name)
                    if not isinstance(saved, dict):
                        raise ValueError('Nie znaleziono profilu')
                    settings = validate_snapshot(saved.get('settings'))
                    settings.update(__active__=False, __selected__=name, __dirty__=False)
                    old = PRESETS.copy()
                    PRESETS.clear()
                    PRESETS.update(settings)
                    try:
                        persist()
                    except Exception:
                        PRESETS.clear()
                        PRESETS.update(old)
                        raise
                result = {'ok': True, 'name': name}
            elif self.path == '/api/profile/delete':
                name = profile_name(data)
                with LOCK:
                    if name not in PROFILES:
                        raise ValueError('Nie znaleziono profilu')
                    removed = PROFILES.pop(name)
                    try:
                        persist_profiles()
                    except Exception:
                        PROFILES[name] = removed
                        raise
                    if PRESETS.get('__selected__') == name:
                        PRESETS.pop('__selected__', None)
                        PRESETS['__dirty__'] = True
                        persist()
                result = {'ok': True}
            elif self.path == '/api/activate':
                with LOCK:
                    if data.get('active') is True and not PRESETS.get('__mix__'):
                        raise ValueError('Najpierw ustaw silniki i poziomy przynajmniej jednej nuty')
                    PRESETS['__active__'] = data.get('active') is True
                    persist()
                result = {'ok': True, 'active': PRESETS['__active__']}
            elif self.path == '/api/save':
                motor, note = data.get('motor'), data.get('note')
                if motor not in ('A', 'B', 'Z') or type(note) is not int:
                    raise ValueError('Nieprawidlowa nuta lub silnik')
                entry = factory(note, motor)
                if entry is None:
                    raise ValueError('Ta nuta nie jest dostepna na tym silniku')
                lo, hi = data.get('min'), data.get('max')
                if type(lo) not in (int, float) or type(hi) not in (int, float) or not math.isfinite(lo) or not math.isfinite(hi):
                    raise ValueError('Nieprawidlowe poziomy')
                if entry['high']:
                    if type(lo) is not int or type(hi) is not int or not 1 <= lo <= hi <= entry['cap']:
                        raise ValueError('Niedozwolona amplituda wysokiej nuty')
                elif not .001 <= lo <= hi <= entry['cap']:
                    raise ValueError('Niedozwolona amplituda')
                with LOCK:
                    PRESETS[f'{motor}:{note}'] = {'min': lo, 'max': hi}
                    PRESETS.setdefault('__mix__', {}).setdefault(str(note), ['A'])
                    PRESETS.setdefault('__confirmed__', {}).pop(str(note), None)
                    PRESETS['__dirty__'] = True
                    PRESETS['__active__'] = False
                    persist()
                with PLAYER.lock:
                    PLAYER.last_action = time.monotonic()
                result = {'ok': True}
            else:
                self.send_error(404)
                return
            self.respond(200, result)
        except (ValueError, RuntimeError, OSError, KeyError, TypeError) as error:
            print(f'Klawiatura {self.path}: {error}', flush=True)
            self.respond(409, {'error': str(error)[:200]})

    def log_message(self, fmt, *args):
        pass


if __name__ == '__main__':
    ThreadingHTTPServer(('127.0.0.1', 8768), Handler).serve_forever()
