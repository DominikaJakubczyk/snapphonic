import hashlib
import logging
from pathlib import Path


MODULE_VERSION = '1.0.4'
OEM_SHAPER_SHA256 = '54b7c7c4130f0600f784b9f5940c1d3dd3350b879140ec9f01da2818fd29aac2'


class SnapphonicShaper:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        self.active = False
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
            self.reason = None
            self.timer = self.reactor.register_timer(self._watchdog, self.reactor.NEVER)
        except Exception:
            logging.exception('Snapphonic Input Shaper compatibility check failed')
            self.shaper = None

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
                'active': self.active, 'reason': self.reason,
                'remaining': max(0., self.deadline - eventtime) if self.active else 0.}

    def cmd_begin(self, gcmd):
        if self.active:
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
