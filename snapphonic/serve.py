import argparse
import json
import os
import signal
import threading
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .library import Library, LibraryError
from .calibration_status import CalibrationProgress
from .engine import acoustic_status, profile_status
from .session import MusicSession
from .playback import MotorPlayer
from .tuner import MotorTuner


ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get('SNAPPHONIC_DATA_DIR',
                            str(Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'snapphonic' / 'projects')))
PRINTER_URL = os.environ.get('SNAPPHONIC_MOONRAKER', 'http://127.0.0.1:7125').rstrip('/')
QUERY = ('webhooks&toolhead&print_stats&idle_timeout&motion_report&virtual_sdcard&'
         'pause_resume&stepper_enable&heater_bed&extruder&extruder1&extruder2&extruder3')
LIBRARY = Library(DATA_DIR)
CALIBRATION = CalibrationProgress(DATA_DIR.parent / "calibration.json")
SESSION = MusicSession()
PLAYER = MotorPlayer()
TUNER = MotorTuner(CALIBRATION, SESSION)


def read_status():
    try:
        with urllib.request.urlopen(PRINTER_URL + '/printer/objects/query?' + QUERY, timeout=2) as response:
            state = json.load(response)['result']['status']
    except (OSError, ValueError, KeyError):
        return {'connected': False, 'klipper_state': 'offline', 'print_state': 'unknown',
                'homed_axes': '', 'motion_idle': False, 'paused': False,
                'motion_adapter': False, 'safe_to_play': False,
                'reason': 'Brak połączenia z Moonraker U1', 'reason_code': 'printer.offline'}
    ready = state['webhooks']['state'] == 'ready'
    print_state = state['print_stats']['state']
    paused = state['pause_resume']['is_paused']
    inactive = (not state['virtual_sdcard']['is_active'] and not paused
                and print_state in ('standby', 'complete')
                and abs(state['motion_report']['live_velocity']) < .001
                and state['idle_timeout']['state'] in ('Idle', 'Ready'))
    homed = state['toolhead']['homed_axes']
    steppers = state['stepper_enable']['steppers']
    motors_on = all(steppers.get('stepper_' + axis, False) for axis in 'xyz')
    heaters_off = all(state[key]['target'] == 0 for key in
                      ('heater_bed', 'extruder', 'extruder1', 'extruder2', 'extruder3'))
    reason_code = ('printer.unhomed' if homed != 'xyz' else
                   'printer.motorsOff' if not motors_on else
                   'printer.busy' if not inactive else
                   'printer.heating' if not heaters_off else 'printer.moduleMissing')
    reason = ('Najpierw zbazuj XYZ' if homed != 'xyz' else
              'Osie XYZ mają wyłączone silniki' if not motors_on else
              'Drukarka jest zajęta' if not inactive else
              'Wyłącz grzanie' if not heaters_off else
              'Bezpieczny moduł ruchu Snapphonic nie jest jeszcze zainstalowany')
    return {'connected': True, 'klipper_state': state['webhooks']['state'],
            'print_state': print_state, 'motion_idle': inactive,
            'homed_axes': homed, 'motors_enabled': motors_on, 'heaters_off': heaters_off,
            'paused': paused, 'motion_adapter': False, 'safe_to_play': False,
            'reason': reason, 'reason_code': reason_code}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / 'studio'), **kwargs)

    def respond(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        try:
            if path == '/api/v1/status':
                self.respond(200, read_status())
            elif path == '/api/v1/calibration':
                profile = profile_status()
                progress = CALIBRATION.read()
                if progress.get('printer_serial') != profile.get('printer_serial') or not profile.get('printer_serial'):
                    progress = {'available': False, 'state': 'unavailable'}
                try:
                    with urllib.request.urlopen(PRINTER_URL + '/printer/objects/query?snapphonic_shaper', timeout=2) as response:
                        shaper = json.load(response)['result']['status'].get('snapphonic_shaper', {})
                except (OSError, ValueError, KeyError, TypeError):
                    shaper = {}
                self.respond(200, {**progress, 'profile': profile,
                                   'shaper': {'supported': shaper.get('supported') is True,
                                              'active': shaper.get('active') is True}})
            elif path == '/api/v1/acoustic':
                try:
                    self.respond(200, acoustic_status())
                except (OSError, ValueError, KeyError, TypeError) as error:
                    self.respond(503, {'ready': False, 'message': str(error)[:160]})
            elif path == '/api/v1/playback':
                self.respond(200, PLAYER.status())
            elif path == '/api/v1/library':
                self.respond(200, {'items': LIBRARY.list(), 'storage': 'shared'})
            elif path.startswith('/api/v1/library/'):
                self.respond(200, LIBRARY.get(path.rsplit('/', 1)[-1]))
            else:
                super().do_GET()
        except LibraryError as error:
            self.respond(error.status, {'message': str(error), 'code': getattr(error, 'code', 'api.unknown')})
        except OSError:
            self.respond(500, {'message': 'Błąd odczytu biblioteki'})

    def read_body(self):
        origin = self.headers.get('Origin')
        host = self.headers.get('Host', '')
        if origin and origin not in ('http://' + host, 'https://' + host):
            raise LibraryError('Żądanie z innej strony zostało odrzucone', 403)
        if self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/json':
            raise LibraryError('Wymagany format JSON', 415)
        try:
            size = int(self.headers.get('Content-Length', '-1'))
        except ValueError:
            raise LibraryError('Nieprawidłowa długość żądania', 400)
        if not 0 < size <= 1024 * 1024:
            raise LibraryError('Żądanie przekracza limit 1 MB', 413)
        try:
            return json.loads(self.rfile.read(size))
        except (ValueError, UnicodeDecodeError):
            raise LibraryError('Nieprawidłowe dane JSON')

    def do_POST(self):
        path = urlsplit(self.path).path
        if path in ('/api/v1/calibration/start', '/api/v1/calibration/resume', '/api/v1/calibration/stop', '/api/v1/calibration/ping'):
            if self.client_address[0] != '127.0.0.1':
                self.respond(403, {'message': 'Local calibration endpoint only'})
                return
            try:
                request = self.read_body()
                response = (TUNER.start(request.get('bed_clear'), resume=path.endswith('/resume'))
                            if path.endswith(('/start', '/resume')) else TUNER.ping()
                            if path.endswith('/ping') else TUNER.stop())
                self.respond(200, response)
            except (LibraryError, ValueError, RuntimeError, KeyError, TypeError, OSError) as error:
                self.respond(error.status if isinstance(error, LibraryError) else 409, {'message': str(error)})
            return
        if path in ('/api/v1/playback/start', '/api/v1/playback/stop'):
            if self.client_address[0] != '127.0.0.1':
                self.respond(403, {'message': 'Local playback endpoint only'})
                return
            try:
                request = self.read_body()
                if path.endswith('/start'):
                    response = PLAYER.start(request['song'], request.get('bed_clear'), SESSION)
                else:
                    response = PLAYER.stop()
                self.respond(200, response)
            except (LibraryError, ValueError, RuntimeError, KeyError, TypeError, OSError) as error:
                self.respond(error.status if isinstance(error, LibraryError) else 409, {'message': str(error)})
            return
        if path == '/api/v1/plan':
            if self.client_address[0] != '127.0.0.1':
                self.respond(403, {'message': 'Local planning endpoint only'})
                return
            try:
                from .engine import plan
                request = self.read_body()
                details = plan(request['song'], transpose=0, mode='equal')
                self.respond(200, {'transpose': details['transpose'], 'seconds': details['seconds'],
                                   'events': len(details['events']), 'mode': details['mode'],
                                   'target': details['target'], 'limited': details['limited'],
                                   'approximate': details['approximate'],
                                   'high_register': details['high_register'],
                                   'note_count': sum('note' in event for event in details['events'])})
            except (LibraryError, ValueError, KeyError, TypeError, OSError) as error:
                self.respond(error.status if isinstance(error, LibraryError) else 422, {'message': str(error)})
            return
        if path.startswith('/api/v1/session/'):
            if self.client_address[0] != '127.0.0.1':
                self.respond(403, {'message': 'Local session endpoint only'})
                return
            try:
                self.read_body()
                operation = path.rsplit('/', 1)[-1]
                if operation not in ('start', 'ping', 'stop', 'status'):
                    raise LibraryError('Unknown music session action', 404)
                self.respond(200, getattr(SESSION, operation)())
            except (LibraryError, RuntimeError, OSError, ValueError, KeyError) as error:
                self.respond(error.status if isinstance(error, LibraryError) else 409, {'message': str(error)})
            return
        if path not in ('/api/v1/library', '/api/v1/library/import'):
            self.respond(404, {'message': 'Nieznany adres'})
            return
        try:
            body = self.read_body()
            if path.endswith('/import'):
                self.respond(200, LIBRARY.import_projects(body.get('projects')))
            else:
                self.respond(201, LIBRARY.save(body.get('project')))
        except (LibraryError, AttributeError) as error:
            self.respond(error.status if isinstance(error, LibraryError) else 400, {'message': str(error), 'code': getattr(error, 'code', 'api.unknown')})
        except OSError:
            self.respond(500, {'message': 'Nie można zapisać biblioteki', 'code': 'msg.094'})

    def do_PUT(self):
        path = urlsplit(self.path).path
        if not path.startswith('/api/v1/library/'):
            self.respond(404, {'message': 'Nieznany adres'})
            return
        try:
            body = self.read_body()
            self.respond(200, LIBRARY.save(body.get('project'), path.rsplit('/', 1)[-1], body.get('revision')))
        except (LibraryError, AttributeError) as error:
            self.respond(error.status if isinstance(error, LibraryError) else 400, {'message': str(error), 'code': getattr(error, 'code', 'api.unknown')})
        except OSError:
            self.respond(500, {'message': 'Nie można zapisać biblioteki', 'code': 'msg.094'})

    def do_DELETE(self):
        path = urlsplit(self.path).path
        if not path.startswith('/api/v1/library/'):
            self.respond(404, {'message': 'Nieznany adres'})
            return
        try:
            body = self.read_body()
            LIBRARY.delete(path.rsplit('/', 1)[-1], body.get('revision'))
            self.respond(200, {'deleted': True})
        except (LibraryError, AttributeError) as error:
            self.respond(error.status if isinstance(error, LibraryError) else 400, {'message': str(error), 'code': getattr(error, 'code', 'api.unknown')})
        except OSError:
            self.respond(500, {'message': 'Nie można usunąć melodii', 'code': 'msg.098'})


def main():
    parser = argparse.ArgumentParser(description='Snapphonic Studio - U1 music, calibration and library service')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    # Warm the serial number and profile model so the first tuning status answer is quick.
    threading.Thread(target=profile_status, daemon=True).start()
    def terminate(signum, frame):
        raise KeyboardInterrupt
    if os.name == 'posix':
        signal.signal(signal.SIGTERM, terminate)
    try:
        print('Snapphonic Studio: http://%s:%d' % (args.host, args.port), flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        TUNER.stop()
        PLAYER.stop()
        if TUNER.worker is not None:
            TUNER.worker.join(timeout=15)
        if PLAYER.worker is not None:
            PLAYER.worker.join(timeout=12)
        SESSION.stop()
        server.server_close()


if __name__ == '__main__':
    main()
