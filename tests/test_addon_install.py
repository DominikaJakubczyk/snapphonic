"""Offline checks of the U1 add-on installer: the printer has to start whatever happens to the add-on.

Run from the repository root:  python3 -m unittest tests.test_addon_install
"""
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = {'snapphonic/klipper_loader.py': ROOT / 'klipper/snapphonic_loader.py',
         'snapphonic/klipper_shaper.py': ROOT / 'klipper/snapphonic_shaper.py',
         'prototype/waveform.py': ROOT / 'prototype/waveform.py'}
CONFIG = b'[mcu]\nserial: /dev/ttyS6\n\n[include fluidd.cfg]\n'
SAVED = CONFIG + b'\n#*# <---------------------- SAVE_CONFIG ---------------------->\n#*# [extruder]\n#*# pid_kp = 21.5\n'


def load(name, home):
    source = (ROOT / 'installer' / name).read_text(encoding='utf-8').split('\n\ntry:\n    main()\n')[0]
    for path in ('/home/lava', '/run/', '/etc/'):
        source = source.replace(path, str(home) + path)
    source = source.replace('pwd.getpwuid(os.geteuid()).pw_dir', repr(str(home / 'home/lava')))
    scope = {'__name__': 'installer_' + name[:-3]}
    exec(compile(source, name, 'exec'), scope)
    return scope


class Printer(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='snapphonic-test-')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.base, self.config, self.extras, self.runtime = (self.root / name for name in (
            'home/lava/printer_data/snapphonic', 'home/lava/printer_data/config', 'home/lava/klipper/klippy/extras', 'run/snapphonic'))
        for path in (self.base, self.config, self.extras, self.runtime, self.root / 'etc/init.d', self.root / 'etc/default'):
            path.mkdir(parents=True)
        self.remote, self.boot = load('remote.py', self.root), load('boot.py', self.root)
        self.remote.update(stop=lambda: None, serve=lambda: None, publish_addon=lambda: None)

    def program(self, folder='app', **info):
        for name, source in FILES.items():
            path = self.base / folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source.read_bytes())
        data = {'owner': 'snapphonic-managed-v1', 'version': '1.1.29', 'files': list(FILES), 'state': 'ready',
                'sha256': {name: hashlib.sha256(source.read_bytes()).hexdigest() for name, source in FILES.items()}}
        (self.base / folder / 'installation.json').write_text(json.dumps(dict(data, **info)))

    def refused(self):
        with self.assertRaises(self.boot['Refused']) as caught:
            self.boot['publish']()
        self.assertFalse((self.runtime / 'klipper').exists())
        return str(caught.exception)

    def test_include_is_optional_and_removable(self):
        add, remove, block = self.remote['with_addon'], self.remote['without_addon'], self.remote['INCLUDE_BLOCK']
        self.assertIn(b'/*.cfg]', block)
        for data in (b'', CONFIG, SAVED, CONFIG.rstrip(), SAVED.replace(b'\n', b'\r\n')):
            changed = add(data)
            self.assertEqual(changed.count(block), 1)
            self.assertEqual(add(changed), changed)
            self.assertEqual(remove(changed), data)
        self.assertLess(add(SAVED).index(block), add(SAVED).index(b'SAVE_CONFIG'))

    def install(self, source, persist, supported=True):
        boot = self.boot
        boot.update(clean_folders=lambda: None, keep_after_restart=lambda: self.kept.append(True),
                    can_persist=lambda: supported, persistent=lambda: False,
                    write_file=lambda path, data, *rest, **more: self.written.append(data))
        boot['set_hook'] = lambda block: None
        boot['subprocess'] = type('Run', (), {'run': staticmethod(lambda *a, **k: None), 'DEVNULL': None})
        self.kept, self.written = [], []
        (self.runtime / 'status.json').write_text('{"active": true}')
        return boot['install'](source, persist)

    def test_windows_line_endings_do_not_stop_the_installer(self):
        source = (ROOT / 'installer/boot.py').read_bytes()
        self.assertNotIn(b'\r', source)
        for data in (source, source.replace(b'\n', b'\r\n')):
            self.assertEqual(self.install(data, False), {'active': True})
            self.assertEqual(self.written, [source])
        with self.assertRaises(self.boot['Refused']) as caught:
            self.install(b'broken', False)
        self.assertEqual(str(caught.exception), 'failed')

    def test_unknown_firmware_still_gets_the_addon(self):
        source = (ROOT / 'installer/boot.py').read_bytes()
        self.boot['ADVANCED'] = ()
        self.assertEqual(self.install(source, True, supported=False), {'active': True})
        self.assertEqual(self.kept, [])
        with self.assertRaises(self.boot['Refused']) as caught:
            self.install(source, True)
        self.assertEqual((str(caught.exception), self.written), ('advanced', []))
        self.boot['ADVANCED'] = (__file__,)
        self.install(source, True)
        self.assertEqual(self.kept, [True])

    def test_required_include_of_older_versions_is_removed(self):
        path = self.config / 'printer.cfg'
        path.write_bytes(SAVED + self.remote['LEGACY_INCLUDE'])
        (self.config / 'snapphonic_shaper.cfg').write_bytes(b'[snapphonic_shaper]\n')
        (self.extras / 'snapphonic_shaper.py').write_text('# belongs to someone else\n')
        self.remote['remove_legacy']()
        self.assertEqual(path.read_bytes(), SAVED)
        self.assertFalse((self.config / 'snapphonic_shaper.cfg').exists())
        self.assertTrue((self.extras / 'snapphonic_shaper.py').exists())

    def test_foreign_sections_are_reported(self):
        foreign = self.remote['foreign_reference']
        self.assertFalse(foreign(self.remote['with_addon'](SAVED)))
        self.assertTrue(foreign(CONFIG + b'[snapphonic_shaper]\n'))
        self.assertTrue(foreign(CONFIG + b'[include my/snapphonic.cfg]\n'))

    def test_only_errors_of_the_addon_unlock_the_installer(self):
        error = self.remote['addon_error']
        stopped = {'webhooks': {'state': 'error', 'state_message': "Section 'snapphonic_shaper' is not a valid config section"}}
        self.assertTrue(error(stopped))
        self.assertFalse(error(dict(stopped, print_stats={'state': 'printing'})))
        self.assertFalse(error({'webhooks': {'state': 'error', 'state_message': "Option 'pin' in section 'fan' must be specified"}}))
        self.assertFalse(error({'webhooks': {'state': 'shutdown', 'state_message': 'snapphonic'}}))

    def test_verified_files_are_published(self):
        self.program()
        self.assertEqual(self.boot['publish'](), '1.1.29')
        link = self.extras / 'snapphonic_addon'
        self.assertEqual(sorted(path.name for path in link.iterdir()), ['__init__.py', 'addon.cfg', 'shaper.py', 'waveform.py'])
        self.assertEqual((link / 'addon.cfg').read_text().splitlines()[-1], '[snapphonic_addon]')

    def test_damaged_missing_or_rejected_files_are_left_out(self):
        self.assertEqual(self.refused(), 'missing')
        self.program(blocked=True)
        self.assertEqual(self.refused(), 'blocked')
        for name in FILES:
            for damage in (b'', b'raise SystemExit(1)\n'):
                self.program()
                self.boot['publish']()
                (self.base / 'app' / name).write_bytes(damage)
                self.assertEqual(self.refused(), 'damaged')
        self.program()
        (self.base / 'app/installation.json').write_text('')
        self.assertEqual(self.refused(), 'damaged')

    def test_foreign_module_is_not_replaced(self):
        self.program()
        (self.extras / 'snapphonic_addon').mkdir()
        self.assertEqual(self.refused(), 'conflict')
        self.assertTrue((self.extras / 'snapphonic_addon').is_dir())

    def test_interrupted_update_keeps_the_previous_version(self):
        self.program(state='pending', version='1.1.30')
        self.program('.backup-' + '0' * 32)
        (self.base / ('.stage-' + '1' * 32)).mkdir()
        (self.base / 'moments.json').write_text('{}')
        self.assertEqual(self.boot['publish'](), '1.1.29')
        self.remote['recover']()
        self.assertEqual(self.remote['installation_version'](), '1.1.29')
        self.assertEqual(sorted(path.name for path in self.base.iterdir()), ['app', 'moments.json'])

    def test_unknown_folder_is_never_deleted(self):
        (self.base / 'app').mkdir()
        (self.base / 'app/notes.txt').write_text('mine')
        with self.assertRaises(RuntimeError):
            self.remote['recover']()
        self.assertEqual((self.base / 'app/notes.txt').read_text(), 'mine')

    def test_startup_hook_keeps_other_settings(self):
        path = self.root / 'etc/default/chrony'
        write = self.boot['write_file']
        self.boot.update(write_file=lambda name, data, mode, owner: write(name, data, mode))
        for own in (b'', b'DAEMON_ARGS="-d"\n'):
            path.unlink(missing_ok=True)
            if own:
                path.write_bytes(own)
            for _ in range(2):
                self.boot['set_hook'](self.boot['HOOK_BLOCK'])
                self.assertEqual(path.read_bytes(), own + self.boot['HOOK_BLOCK'])
            self.boot['set_hook'](b'')
            self.assertEqual(path.read_bytes() if path.exists() else b'', own)

    def test_startup_hook_runs_once_before_klipper(self):
        started, script, pid = self.root / 'started', self.root / 'etc/init.d/S59snapphonic', self.root / 'run/klipper.pid'
        script.write_text('#!/bin/sh\necho "$1" >> %s\n' % started)
        hook = self.root / 'etc/default/chrony'
        hook.write_bytes(self.boot['HOOK_BLOCK'])
        reader = ['sh', '-c', '[ -r "$0" ] && . "$0"\nexit 0', str(hook)]
        subprocess.run([*reader, 'start'], check=True)
        self.assertFalse(started.exists())
        os.chmod(script, 0o755)
        subprocess.run([*reader, 'stop'], check=True)
        subprocess.run([*reader, 'start'], check=True)
        pid.touch()
        subprocess.run([*reader, 'start'], check=True)
        self.assertEqual(started.read_text(), 'start\n')

    def test_loader_never_stops_klipper(self):
        objects = {}

        class Config:
            def get_printer(self):
                return type('Printer', (), {'add_object': staticmethod(objects.__setitem__)})

        folder = self.root / 'addon'
        folder.mkdir()
        (folder / '__init__.py').write_bytes(FILES['snapphonic/klipper_loader.py'].read_bytes())
        for shaper in (None, 'syntax error', 'def load_config(config, note):\n    raise RuntimeError("no")\n'):
            if shaper:
                (folder / 'shaper.py').write_text(shaper)
            scope = {'__file__': str(folder / '__init__.py'), '__name__': 'snapphonic_addon'}
            exec(compile((folder / '__init__.py').read_bytes(), 'loader', 'exec'), scope)
            with self.assertLogs(level='ERROR'):
                self.assertIsNotNone(scope['load_config'](Config()))
            self.assertFalse(objects['snapphonic_shaper'].get_status(0)['supported'])


if __name__ == '__main__':
    unittest.main()
