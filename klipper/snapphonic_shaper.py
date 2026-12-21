import hashlib
import logging
import json
import runpy
from pathlib import Path


BASE = Path('/home/lava/printer_data/snapphonic')
MODULE_VERSION = '1.0.5'
OEM_SHAPER_SHA256 = '54b7c7c4130f0600f784b9f5940c1d3dd3350b879140ec9f01da2818fd29aac2'


class SnapphonicShaper:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        self.active = False
        self.playing = False
        self.last_moment = None
        self.played = set()
        self.printer.register_event_handler('print_stats:start', self.played.clear)
        self.printer.register_event_handler('print_stats:stop', self._print_event)
        self.printer.register_event_handler('print_stats:paused', self._print_event)
        self.deadline = 0.
        self.reason = 'Waiting for Klipper'
        self.shaper = None
        self.timer = None
        self.gcode.register_command('SNAPPHONIC_SHAPER_BEGIN', self.cmd_begin,
                                    desc='Enable Snapphonic music mode without changing the printer configuration')
        self.gcode.register_command('SNAPPHONIC_SHAPER_HEARTBEAT', self.cmd_heartbeat,
                                    desc='Keep the active Snapphonic music mode alive')
        self.gcode.register_command('SNAPPHONIC_SHAPER_END', self.cmd_end,
                                    desc='Restore Input Shaper after Snapphonic music mode')
        self.printer.register_event_handler('klippy:ready', self._ready)
        self.printer.register_event_handler('klippy:shutdown', self._shutdown)
        self.printer.register_event_handler('gcode:command_error', self._command_error)

    def _ready(self):
        self.reason = 'Unsupported OEM Input Shaper implementation'
        source = Path(__file__).with_name('input_shaper.py')
        try:
            if hashlib.sha256(source.read_bytes()).hexdigest() != OEM_SHAPER_SHA256:
                return
            self.shaper = self.printer.lookup_object('input_shaper')
            if not all(hasattr(self.shaper, attr) for attr in ('get_shapers', 'disable_shaping', 'enable_shaping')):
                self.shaper = None
                return
            self.waveform = runpy.run_path(str(BASE / 'app/prototype/waveform.py'))['note_waveform']
            self._before_off('PRINT_END', 'printDone')
            self._before_off('CANCEL_PRINT', 'printStopped')
            self.reason = None
            self.timer = self.reactor.register_timer(self._watchdog, self.reactor.NEVER)
        except Exception:
            logging.exception('Snapphonic Input Shaper compatibility check failed')
            self.shaper = None

    def _before_off(self, name, key):
        macro = self.printer.lookup_object('gcode_macro ' + name, None)
        if macro is None:
            return
        template = macro.template
        original = template.run_gcode_from_command

        def run(context=None):
            stats = self.printer.lookup_object('print_stats')
            if (stats.state not in ('printing', 'paused') or
                    (key == 'printStopped' and not stats.exception_details and not stats.error_message)):
                return original(context)
            script = template.render(context)
            lines = script.splitlines()
            index = next((i for i, line in enumerate(lines) if line.strip() == 'M84'), None)
            if index is None:
                return self.gcode.run_script_from_command(script)
            toolhead = self.printer.lookup_object('toolhead')
            start_z = toolhead.get_position()[2]
            self.gcode.run_script_from_command('\n'.join(lines[:index]))
            self._moment(key, start_z)
            self.gcode.run_script_from_command('\n'.join(lines[index:]))

        template.run_gcode_from_command = run

    def _print_event(self):
        stats = self.printer.lookup_object('print_stats')
        state = stats.state
        if state == 'complete':
            key = 'printDone'
        elif state == 'error' or state == 'paused' and (stats.error_message or stats.exception_details):
            key = 'printStopped'
        else:
            return
        if key in self.played:
            return

        def after_print(eventtime):
            with self.gcode.get_mutex():
                if stats.state == state:
                    self._moment(key)

        self.reactor.register_callback(after_print)

    def _moment(self, key, start_z=None):
        path = BASE / 'moments.json'
        if key in self.played or self.active or self.playing or self.reason:
            return
        try:
            if not path.is_file():
                return
            events = json.loads(path.read_bytes())['tracks'].get(key)
            if not events:
                return
            self.last_moment = {'event': key, 'state': 'skipped'}
            if self.printer.get_state_message()[1] != 'ready' or any(axis.saved is not None for axis in self.shaper.get_shapers()):
                return
            toolhead = self.printer.lookup_object('toolhead')
            toolhead.wait_moves()
            now = self.reactor.monotonic()
            limits = toolhead.get_status(now)
            steppers = self.printer.lookup_object('stepper_enable').get_status(now)['steppers']
            if limits['homed_axes'] != 'xyz' or not all(steppers.get('stepper_' + axis) for axis in 'xyz'):
                return
            if any(self.printer.lookup_object(name).get_status(now)['target'] for name in
                   ('heater_bed', 'extruder', 'extruder1', 'extruder2', 'extruder3')):
                return
            pos = toolhead.get_position()[:3]
            if not all(lo + .2 < v < hi - .2 for v, lo, hi in zip(pos, limits['axis_minimum'], limits['axis_maximum'])):
                return
            move = self.printer.lookup_object('gcode_move').get_status(now)
            x, y, z = center = tuple(move['gcode_position'][:3])
            parked = abs(x - 5) < .5 and abs(y - 5) < .5 and z >= 195
            if not parked and (start_z is None or pos[2] - start_z < .5):
                return
            self.played.add(key)
            self.playing = True
            self.last_moment['state'] = 'playing'
            run = self.gcode.run_script_from_command
            restore = ('SET_VELOCITY_LIMIT ACCEL=%s MINIMUM_CRUISE_RATIO=%s'
                       % (limits['max_accel'], limits['minimum_cruise_ratio']))
            run('SAVE_GCODE_STATE NAME=snapphonic_alert')
            try:
                run('G90\nM220 S100')
                self.shaper.disable_shaping()
                for event in events:
                    if self.printer.get_state_message()[1] != 'ready':
                        raise RuntimeError('Printer stopped')
                    if 'rest' in event:
                        run('G4 P%d' % round(event['rest'] * 1000))
                        continue
                    lines, _, gap = self.waveform(event['profile'], event['seconds'], event['gap'], center=center,
                        bend=event.get('bend'), vibrato_cents=event.get('vibratoCents', 0),
                        vibrato_hz=event.get('vibratoHz', 5), attack=event.get('attack', True),
                        release=event.get('release', True))
                    if gap > 0:
                        lines.append('G4 P%d' % round(gap * 1000))
                    run('\n'.join(lines))
                toolhead.wait_moves()
            finally:
                try:
                    self.shaper.enable_shaping()
                finally:
                    run(restore + '\nRESTORE_GCODE_STATE NAME=snapphonic_alert MOVE=0')
            self.last_moment['state'] = 'finished'
            logging.info('Snapphonic finished %s (%d events)', key, len(events))
        except Exception:
            self.last_moment = {'event': key, 'state': 'failed'}
            logging.exception('Snapphonic could not play %s', key)
        finally:
            self.playing = False

    def _conditions(self, starting=False):
        if self.reason:
            return self.reason
        _, state = self.printer.get_state_message()
        if state != 'ready':
            return 'Klipper is not ready'
        if self.printer.lookup_object('print_stats').state not in ('standby', 'complete'):
            return 'A print job is active'
        if self.printer.lookup_object('virtual_sdcard').is_active():
            return 'SD print is active'
        if self.printer.lookup_object('pause_resume').is_paused:
            return 'Printing is paused'
        for name in ('heater_bed', 'extruder', 'extruder1', 'extruder2', 'extruder3'):
            heater = self.printer.lookup_object(name, None)
            if heater is not None and heater.get_status(self.reactor.monotonic())['target']:
                return 'A heater is active'
        if starting:
            toolhead = self.printer.lookup_object('toolhead')
            if toolhead.get_status(self.reactor.monotonic())['homed_axes'] != 'xyz':
                return 'XYZ not homed'
            if self.printer.lookup_object('idle_timeout').state not in ('Idle', 'Ready'):
                return 'Printer is not idle'
            if any(axis.saved is not None for axis in self.shaper.get_shapers()):
                return 'Input Shaper already belongs to another operation'
        return None

    def _restore(self):
        if not self.active:
            return
        self.reactor.update_timer(self.timer, self.reactor.NEVER)
        try:
            self.printer.lookup_object('toolhead').wait_moves()
            self.shaper.enable_shaping()
            self.active = False
        except Exception:
            self.printer.invoke_shutdown('Snapphonic could not restore Input Shaper')
            raise

    def _watchdog(self, eventtime):
        if not self.active:
            return self.reactor.NEVER
        try:
            problem = self._conditions() or ('Snapphonic heartbeat expired' if eventtime > self.deadline else None)
            if problem:
                logging.warning('Snapphonic restoring Input Shaper: %s', problem)
                self._restore()
                return self.reactor.NEVER
        except Exception:
            logging.exception('Snapphonic could not restore Input Shaper')
            self.printer.invoke_shutdown('Snapphonic Input Shaper restoration failed')
            return self.reactor.NEVER
        return eventtime + .5

    def _command_error(self, *args):
        if self.active:
            try:
                self._restore()
            except Exception:
                logging.exception('Snapphonic could not restore Input Shaper on command error')
                self.printer.invoke_shutdown('Snapphonic Input Shaper restoration failed')

    def _shutdown(self):
        self.active = False

    def get_status(self, eventtime):
        return {'version': MODULE_VERSION, 'supported': self.shaper is not None and self.reason is None,
                'active': self.active or self.playing, 'reason': self.reason, 'last_moment': self.last_moment,
                'remaining': max(0., self.deadline - eventtime) if self.active else 0.}

    def cmd_begin(self, gcmd):
        if self.active or self.playing:
            raise gcmd.error('Snapphonic already owns Input Shaper')
        if gcmd.get_int('BED_CLEAR', 0, minval=0, maxval=1) != 1:
            raise gcmd.error('Clear bed confirmation required')
        problem = self._conditions(starting=True)
        if problem:
            raise gcmd.error(problem)
        self.printer.lookup_object('toolhead').wait_moves()
        self.active = True
        try:
            self.shaper.disable_shaping()
            self.deadline = self.reactor.monotonic() + 20
            self.reactor.update_timer(self.timer, self.reactor.monotonic() + .5)
        except Exception:
            self._restore()
            raise

    def cmd_heartbeat(self, gcmd):
        if not self.active:
            raise gcmd.error('No Snapphonic Input Shaper session')
        problem = self._conditions()
        if problem:
            self._restore()
            raise gcmd.error(problem)
        self.deadline = self.reactor.monotonic() + 20

    def cmd_end(self, gcmd):
        self._restore()


def load_config(config):
    return SnapphonicShaper(config)
