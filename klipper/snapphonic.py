import logging


class Snapphonic:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        self.toolhead = None
        self.shaper = None
        self.gcode_move = None
        self.saved_gcode = None
        self.timer = None
        self.active = False
        self.motion_verified = False
        self.deadline = 0.
        self.limits = None
        self.gcode.register_command('SNAPPHONIC_CHECK', self.cmd_SNAPPHONIC_CHECK,
                                    desc='Check Snapphonic playback conditions')
        self.gcode.register_command('SNAPPHONIC_BEGIN', self.cmd_SNAPPHONIC_BEGIN,
                                    desc='Begin a guarded Snapphonic shaper session')
        self.gcode.register_command('SNAPPHONIC_HEARTBEAT', self.cmd_SNAPPHONIC_HEARTBEAT,
                                    desc='Keep an active Snapphonic session alive')
        self.gcode.register_command('SNAPPHONIC_END', self.cmd_SNAPPHONIC_END,
                                    desc='Finish and restore a Snapphonic session')
        self.printer.register_event_handler('klippy:ready', self._ready)
        self.printer.register_event_handler('klippy:shutdown', self._shutdown)
        self.printer.register_event_handler('gcode:command_error', self._command_error)

    def _ready(self):
        self.toolhead = self.printer.lookup_object('toolhead')
        self.shaper = self.printer.lookup_object('input_shaper')
        self.gcode_move = self.printer.lookup_object('gcode_move')
        self.timer = self.reactor.register_timer(self._watchdog, self.reactor.NEVER)

    def _conditions(self, starting=False):
        state, category = self.printer.get_state_message()
        if category != 'ready':
            return 'Klipper is not ready'
        if self.printer.lookup_object('print_stats').state != 'standby':
            return 'Print job is not in standby'
        if self.printer.lookup_object('virtual_sdcard').is_active():
            return 'Virtual SDCard is active'
        if self.printer.lookup_object('pause_resume').is_paused:
            return 'Print is paused'
        for name in ('heater_bed', 'extruder', 'extruder1', 'extruder2', 'extruder3'):
            heater = self.printer.lookup_object(name, None)
            if heater is not None and heater.get_status(self.reactor.monotonic())['target'] > 0:
                return 'A heater is active'
        if self.active and any(abs(a-b) > .20 for a, b in zip(self.toolhead.get_position(), (135., 160., 250.))):
            return 'Playback moved outside the calibrated area'
        if starting:
            if self.printer.lookup_object('idle_timeout').state not in ('Idle', 'Ready'):
                return 'Machine is not idle'
            if self.toolhead.get_kinematics_name() != 'corexy':
                return 'Unsupported kinematics'
            if self.toolhead.get_status(self.reactor.monotonic())['homed_axes'] != 'xyz':
                return 'XYZ must be homed'
            steppers = self.printer.lookup_object('stepper_enable').get_status(self.reactor.monotonic())['steppers']
            if not all(steppers.get('stepper_' + axis, False) for axis in 'xyz'):
                return 'XYZ stepper motors must be enabled'
            if any(abs(a-b) > .20 for a, b in zip(self.toolhead.get_position(), (135.,160.,250.))):
                return 'Move to the calibrated location first with an empty bed'
        return None

    def _restore(self):
        if not self.active:
            return
        self.active = False
        self.reactor.update_timer(self.timer, self.reactor.NEVER)
        try:
            self.toolhead.wait_moves()
        finally:
            try:
                if self.shaper is not None:
                    self.shaper.enable_shaping()
            finally:
                if self.limits is not None:
                    velocity, accel, cruise, corner = self.limits
                    self.toolhead.max_velocity = velocity
                    self.toolhead.max_accel = accel
                    self.toolhead.min_cruise_ratio = cruise
                    self.toolhead.square_corner_velocity = corner
                    self.toolhead._calc_junction_deviation()
                self.limits = None
                if self.saved_gcode is not None:
                    gm = self.gcode_move
                    gm.absolute_coord, gm.absolute_extrude, gm.speed, gm.speed_factor, gm.extrude_factor = self.saved_gcode
                    gm.reset_last_position()
                    self.saved_gcode = None

    def _watchdog(self, eventtime):
        if not self.active:
            return self.reactor.NEVER
        try:
            reason = self._conditions() or ('Heartbeat expired' if eventtime >= self.deadline else None)
        except Exception:
            logging.exception('Snapphonic watchdog state read failed')
            reason = 'State could not be verified'
        if reason is not None:
            logging.error('Snapphonic session stopped: %s', reason)
            try:
                self._restore()
            except Exception:
                logging.exception('Snapphonic restore failed')
            return self.reactor.NEVER
        return eventtime + .25

    def _command_error(self, *args):
        if self.active:
            try:
                self._restore()
            except Exception:
                logging.exception('Snapphonic command error restore failed')

    def _shutdown(self):
        self.active = False
        self.limits = None
        self.saved_gcode = None

    def get_status(self, eventtime):
        return {'active': self.active, 'shaper_in_ram': self.active,
                'available': self.motion_verified and self.toolhead is not None,
                'reason': self._conditions(starting=True) if self.toolhead and not self.active else None}

    def cmd_SNAPPHONIC_CHECK(self, gcmd):
        reason = self._conditions(starting=not self.active)
        gcmd.respond_info('Snapphonic: %s' % (reason or 'ready'))

    def cmd_SNAPPHONIC_BEGIN(self, gcmd):
        if not self.motion_verified:
            raise gcmd.error('Snapphonic motion is unavailable until queue cancellation has been validated')
        if self.active:
            raise gcmd.error('Snapphonic is already active')
        if gcmd.get_int('BED_CLEAR', 0, minval=0, maxval=1) != 1:
            raise gcmd.error('Confirm the print bed is clear before playback')
        reason = self._conditions(starting=True)
        if reason:
            raise gcmd.error(reason)
        if any(axis.saved is not None for axis in self.shaper.get_shapers()):
            raise gcmd.error('Input Shaper is already disabled by another operation')
        self.toolhead.wait_moves()
        self.limits = (self.toolhead.max_velocity, self.toolhead.max_accel,
                       self.toolhead.min_cruise_ratio, self.toolhead.square_corner_velocity)
        gm = self.gcode_move
        self.saved_gcode = (gm.absolute_coord, gm.absolute_extrude, gm.speed,
                            gm.speed_factor, gm.extrude_factor)
        self.active = True
        try:
            self.shaper.disable_shaping()
            self.deadline = self.reactor.monotonic() + 2.
            self.reactor.update_timer(self.timer, self.reactor.monotonic() + .25)
        except Exception:
            self._restore()
            raise

    def cmd_SNAPPHONIC_HEARTBEAT(self, gcmd):
        if not self.active:
            raise gcmd.error('Snapphonic is not active')
        reason = self._conditions()
        if reason:
            self._restore()
            raise gcmd.error(reason)
        self.deadline = self.reactor.monotonic() + 2.

    def cmd_SNAPPHONIC_END(self, gcmd):
        self._restore()


def load_config(config):
    return Snapphonic(config)
