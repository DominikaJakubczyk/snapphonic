import json
import threading
import time
import urllib.request

MOONRAKER = 'http://127.0.0.1:7125'
HEATERS = ('heater_bed', 'extruder', 'extruder1', 'extruder2', 'extruder3')


class MusicSession:
    def __init__(self):
        self.lock = threading.RLock()
        self.original_timeout = None
        self.deadline = 0
        self.restoring = False
        threading.Thread(target=self._watchdog, daemon=True).start()

    def _query(self):
        with urllib.request.urlopen(MOONRAKER + '/printer/objects/query?webhooks&print_stats&idle_timeout&toolhead&motion_report&stepper_enable&virtual_sdcard&pause_resume&configfile&' + '&'.join(HEATERS), timeout=4) as response:
            return json.load(response)['result']['status']

    def _set_timeout(self, value):
        request = urllib.request.Request(MOONRAKER + '/printer/gcode/script',
                                         data=json.dumps({'script': f'SET_IDLE_TIMEOUT TIMEOUT={value}'}).encode(),
                                         headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=8) as response:
            result = json.load(response)
        if result.get('result') != 'ok':
            raise RuntimeError('Klipper rejected the timeout change')

    def _send_dwell(self):
        request = urllib.request.Request(MOONRAKER + '/printer/gcode/script',
                                         data=b'{"script":"G4 P1"}',
                                         headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=5) as response:
            if json.load(response).get('result') != 'ok':
                raise RuntimeError('Klipper rejected music mode keepalive')

    def _safe(self, state):
        steppers = state['stepper_enable']['steppers']
        return (state['webhooks']['state'] == 'ready'
                and state['print_stats']['state'] in ('standby', 'complete')
                and state['idle_timeout']['state'] in ('Idle', 'Ready')
                and not state['virtual_sdcard']['is_active']
                and not state['pause_resume']['is_paused']
                and state['toolhead']['homed_axes'] == 'xyz'
                and abs(state['motion_report']['live_velocity']) < .001
                and all(steppers.get('stepper_' + axis) is True for axis in 'xyz')
                and all(state[name]['target'] == 0 for name in HEATERS))

    def start(self):
        with self.lock:
            if self.restoring:
                raise RuntimeError('Previous music session has not been restored')
            state = self._query()
            if not self._safe(state):
                raise RuntimeError('Printer is not homed, idle and safe for a music session')
            if self.original_timeout is None:
                configured = state['configfile']['config'].get('idle_timeout', {}).get('timeout', '600')
                original = float(configured)
                if not 30 <= original <= 3600:
                    raise RuntimeError('Unknown original idle timeout')
                if state['idle_timeout']['state'] == 'Idle':
                    self._send_dwell()
                self._set_timeout(max(int(original), 900))
                self.original_timeout = original
            self.deadline = time.monotonic() + 50
            return self.status()

    def _active_music_motion(self, state):
        steppers = state['stepper_enable']['steppers']
        if (state['webhooks']['state'] != 'ready'
                or state['print_stats']['state'] not in ('standby', 'complete')
                or state['virtual_sdcard']['is_active'] or state['pause_resume']['is_paused']
                or state['toolhead']['homed_axes'] != 'xyz'
                or not all(steppers.get('stepper_' + axis) is True for axis in 'xyz')
                or any(state[name]['target'] != 0 for name in HEATERS)):
            return False
        with urllib.request.urlopen(MOONRAKER + '/printer/objects/query?snapphonic_shaper', timeout=4) as response:
            shaper = json.load(response)['result']['status']['snapphonic_shaper']
        return shaper.get('supported') is True and shaper.get('active') is True

    def ping(self):
        with self.lock:
            if self.original_timeout is None or self.restoring:
                return self.status()
            state = self._query()
            if not self._safe(state):
                if self._active_music_motion(state):
                    self.deadline = time.monotonic() + 50
                    return self.status()
                self._restore()
                return self.status()
            if state['idle_timeout']['state'] == 'Idle':
                self._send_dwell()
            self._set_timeout(max(int(self.original_timeout), 900))
            self.deadline = time.monotonic() + 50
            return self.status()

    def positioning_ping(self):
        with self.lock:
            if self.original_timeout is None or self.restoring:
                return False
            self.deadline = time.monotonic() + 50
            return True

    def status(self):
        return {'active': self.original_timeout is not None and not self.restoring,
                'remaining': max(0, int(self.deadline - time.monotonic())) if self.original_timeout is not None else 0,
                'restoring': self.restoring}

    def stop(self):
        with self.lock:
            self._restore()
            return self.status()

    def _restore(self):
        if self.original_timeout is None:
            self.restoring = False
            return
        self.restoring = True
        try:
            state = self._query()
            if state['webhooks']['state'] != 'ready':
                return
            self._set_timeout(self.original_timeout)
            self.original_timeout = None
            self.deadline = 0
            self.restoring = False
        except (OSError, KeyError, ValueError, RuntimeError):
            pass

    def _watchdog(self):
        while True:
            time.sleep(5)
            with self.lock:
                if self.original_timeout is not None and (self.restoring or time.monotonic() > self.deadline):
                    self._restore()
