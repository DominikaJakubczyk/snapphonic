import hashlib
import io
import json
import os
import pwd
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import urllib.error
import uuid
import zipfile
from pathlib import Path


HOME = Path(pwd.getpwuid(os.geteuid()).pw_dir)
STORAGE = HOME / 'printer_data'
BASE = STORAGE / 'snapphonic'
APP = BASE / 'app'
PID = BASE / 'server.pid'
MARK = 'snapphonic-managed-v1'
MOONRAKER = 'http://127.0.0.1:7125'
CONFIG_DIR = STORAGE / 'config'
CONFIG_NAMES = ('printer.cfg', 'printer_v2.cfg')
# Klipper loads modules only from its own directory, which belongs to the root file system that the U1 resets
# on every boot. The persistent printer configuration therefore only keeps an optional wildcard include, and
# the boot script fills the add-on directory in /run with verified files before Klipper starts. A printer
# without that script, after a firmware update or with damaged files starts without the add-on.
EXTRAS = Path('/home/lava/klipper/klippy/extras')
ADDON = EXTRAS / 'snapphonic_addon'
RUN = Path('/run/snapphonic')
PACKAGE = RUN / 'klipper'
BOOT = Path('/etc/init.d/S59snapphonic')
BOOT_HOOK = Path('/etc/default/chrony')
PERSISTENT = Path('/oem/.debug')
ADVANCED = (STORAGE / '.fluidd', Path('/oem/.factory'))
ADDON_FILES = (('snapphonic/klipper_loader.py', '__init__.py'), ('snapphonic/klipper_shaper.py', 'shaper.py'),
               ('prototype/waveform.py', 'waveform.py'))
INCLUDE = b'[include /home/lava/klipper/klippy/extras/snapphonic_addon/*.cfg]'
INCLUDE_BLOCK = b'\n# snapphonic-managed-v2\n' + INCLUDE + b'\n'
INCLUDE_LINES = re.compile(rb'(?m)^(?:#[ \t]*snapphonic-managed-v2[ \t]*\r?\n)?' + re.escape(INCLUDE) + rb'[ \t]*(?:\r?\n|\Z)')
AUTOSAVE = re.compile(rb'(?m)^#\*# <-+ SAVE_CONFIG -+>')
# Snapphonic 1.1.28 and older required the module in printer.cfg, so Klipper stopped after every power-on.
LEGACY_INCLUDE = b'\n# snapphonic-managed-v1\n[include snapphonic_shaper.cfg]\n'
LEGACY_LINES = re.compile(rb'(?m)^(?:#[ \t]*snapphonic-managed-v1[ \t]*\r?\n)?\[include snapphonic_shaper\.cfg\][ \t]*(?:\r?\n|\Z)')
LEGACY_MODULE = EXTRAS / 'snapphonic_shaper.py'
LEGACY_MODULES = ('0bc2b60aa9ad0859ec1480e089a2955a978e6cc592e0ca5242a6057a1754574c',
                  '6c3805d3309dce323c5d957d294419c7a245bfb4c7d1f3eefe8c4dc961e4b794')
LEGACY_CFG_DATA = b'[snapphonic_shaper]\n'
LEGACY_CFGS = (CONFIG_DIR / 'snapphonic_shaper.cfg', CONFIG_DIR / 'bespok3d/klipper/snapphonic_shaper.cfg')
SHAPER_VERSION = '1.1.0'
REQUIRED_FILES = {
    'prototype/waveform.py', 'snapphonic/__init__.py', 'snapphonic/acoustic.py',
    'snapphonic/acoustic_reference.json', 'snapphonic/calibration_status.py', 'snapphonic/combination.py',
    'snapphonic/engine.py', 'snapphonic/klipper_loader.py', 'snapphonic/klipper_shaper.py', 'snapphonic/library.py',
    'snapphonic/loudness.py', 'snapphonic/loudness_reference.json', 'snapphonic/manual_map.py',
    'snapphonic/playback.py', 'snapphonic/profile_builder.py', 'snapphonic/serve.py', 'snapphonic/session.py',
    'snapphonic/spectrum.py', 'snapphonic/tuner.py', 'snapphonic/version.json', 'studio/acoustic-model.js', 'studio/acoustic-reference.js',
    'studio/acoustic-strings.js', 'studio/acoustic-ui.js', 'studio/acoustic.css', 'studio/app.js',
    'studio/assets/app-icon.png', 'studio/index.html', 'studio/locales/bundle.js', 'tools/manual_keyboard.html',
    'tools/manual_keyboard.py',
}
PROGRAM = {'installation.json', 'prototype', 'snapphonic', 'studio', 'tools'}


def report(**data):
    print(json.dumps(data, separators=(',', ':'), ensure_ascii=False), flush=True)


def regular_dir(path):
    return path.is_dir() and not path.is_symlink()


def json_file(path):
    return json.loads(path.read_text(encoding='utf-8'))


def query(path, timeout=3):
    with urllib.request.urlopen(MOONRAKER + path, timeout=timeout) as response:
        return json.load(response)['result']


def plugin_status():
    try:
        data = query('/printer/objects/query?snapphonic_shaper')['status'].get('snapphonic_shaper')
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        data = None
    if not isinstance(data, dict):
        return {'version': None, 'supported': False, 'active': False, 'reason': 'Module requires Klipper restart'}
    version = data.get('version')
    return {'version': version if isinstance(version, str) else None, 'supported': data.get('supported') is True,
            'active': data.get('active') is True, 'reason': data.get('reason')}


def klipper_status():
    try:
        status = query('/printer/objects/query?webhooks&print_stats&virtual_sdcard')['status']
        return status if isinstance(status, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def klipper_state(status):
    return (status.get('webhooks') or {}).get('state')


def addon_error(status):
    # Klipper stopped while reading its configuration and names Snapphonic as the reason. It never connected
    # to the motor and heater boards, so nothing can move or heat. Any other error still blocks every change.
    hooks, stats, card = (status.get(name) or {} for name in ('webhooks', 'print_stats', 'virtual_sdcard'))
    return (hooks.get('state') == 'error' and 'snapphonic' in str(hooks.get('state_message')).lower()
            and stats.get('state', 'standby') not in ('printing', 'paused') and not card.get('is_active'))


def idle():
    url = ('/printer/objects/query?'
           'webhooks&print_stats&idle_timeout&motion_report&virtual_sdcard&pause_resume&heater_bed&extruder&extruder1&extruder2&extruder3')
    try:
        data = query(url)['status']
        if plugin_status()['active']:
            return False
        pid = owned_server()
        if pid is not None and installation_version() not in ('1.0.0', '1.0.1', '1.0.2'):
            with urllib.request.urlopen('http://127.0.0.1:8765/api/v1/calibration', timeout=3) as response:
                calibration = json.load(response)
            with urllib.request.urlopen('http://127.0.0.1:8765/api/v1/playback', timeout=3) as response:
                playback = json.load(response)
            if calibration.get('state') == 'running' or playback.get('state') in ('preparing', 'playing'):
                return False
        return (data['webhooks']['state'] == 'ready'
                and data['print_stats']['state'] in ('standby', 'complete')
                and data['idle_timeout']['state'] in ('Idle', 'Ready')
                and abs(data['motion_report']['live_velocity']) < .001
                and data['virtual_sdcard']['is_active'] is False
                and data['pause_resume']['is_paused'] is False
                and all(data[name]['target'] == 0 for name in
                        ('heater_bed', 'extruder', 'extruder1', 'extruder2', 'extruder3')))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def sync_dir(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def write_atomic(path, data, mode=None):
    temp = path.parent / ('.snapphonic-' + uuid.uuid4().hex)
    try:
        with temp.open('xb') as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temp, path.stat().st_mode & 0o777 if mode is None else mode)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    sync_dir(path.parent)


def owned_server():
    try:
        data = json.loads(PID.read_text(encoding='ascii'))
        pid = data['pid']
        if type(pid) is not int or pid < 2 or not isinstance(data['start'], str):
            return None
        proc = Path('/proc') / str(pid)
        stat = (proc / 'stat').read_text(encoding='ascii').rsplit(')', 1)[1].split()
        if stat[0] == 'Z' or stat[19] != data['start'] or proc.stat().st_uid != os.geteuid():
            return None
        command = (proc / 'cmdline').read_bytes().replace(b'\0', b' ')
        if (b'-m snapphonic.serve' in command
                and (proc / 'cwd').resolve(strict=True) == APP.resolve(strict=True)):
            return pid
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        pass
    return None


def manifest(root=APP):
    path = root / 'installation.json'
    try:
        data = json_file(path) if regular_dir(root) and path.is_file() and not path.is_symlink() else None
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and data.get('owner') == MARK and isinstance(data.get('files'), list):
        return data
    return None


def installed():
    return (manifest() or {'state': None}).get('state', 'ready') == 'ready'


def installation_version():
    version = manifest().get('version') if installed() else None
    return version if isinstance(version, str) and re.fullmatch(r'1\.\d+\.\d+', version) else None


def check_owned_files(root=APP):
    # A power loss can damage the manifest. The directory still holds only program files, never the owner's data.
    if manifest(root) is None and not (regular_dir(root) and {path.name for path in root.iterdir()} <= PROGRAM):
        raise RuntimeError('Unrecognized Snapphonic installation')


def stop():
    pid = owned_server()
    if pid is None:
        try:
            with socket.create_connection(('127.0.0.1', 8765), timeout=.3):
                raise RuntimeError('Unrecognized service on Snapphonic port')
        except OSError:
            PID.unlink(missing_ok=True)
            return
    os.kill(pid, signal.SIGTERM)
    for _ in range(60):
        if owned_server() is None:
            PID.unlink(missing_ok=True)
            return
        time.sleep(.1)
    raise RuntimeError('Snapphonic server did not stop')


def serve():
    log = BASE / 'server.log'
    with log.open('ab') as output:
        process = subprocess.Popen(
            [sys.executable, '-m', 'snapphonic.serve', '--host', '127.0.0.1', '--port', '8765'],
            cwd=APP, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
            env={'HOME': str(HOME), 'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                 'SNAPPHONIC_DATA_DIR': str(BASE / 'projects'), 'PYTHONDONTWRITEBYTECODE': '1'},
            start_new_session=True, close_fds=True)
    stat = (Path('/proc') / str(process.pid) / 'stat').read_text(encoding='ascii').rsplit(')', 1)[1].split()
    PID.write_text(json.dumps({'pid': process.pid, 'start': stat[19]}), encoding='ascii')
    for _ in range(60):
        if process.poll() is not None:
            break
        try:
            with urllib.request.urlopen('http://127.0.0.1:8765/api/v1/status', timeout=.3) as response:
                if response.status == 200 and owned_server() == process.pid:
                    return
        except OSError:
            time.sleep(.12)
    stop()
    raise RuntimeError('Snapphonic service could not start')


# --- Klipper configuration ---------------------------------------------------------------------

def config_files():
    return [CONFIG_DIR / name for name in CONFIG_NAMES]


def read_config(path):
    if path.is_symlink() or path.exists() and not path.is_file():
        raise RuntimeError('Unsafe Klipper config path')
    return path.read_bytes() if path.exists() else None


def without_addon(data):
    for block in (LEGACY_INCLUDE, INCLUDE_BLOCK):
        data = data.replace(block, b'')
    return INCLUDE_LINES.sub(b'', LEGACY_LINES.sub(b'', data))


def with_addon(data):
    # Before the SAVE_CONFIG block, because Klipper ignores that block when anything follows it.
    data = without_addon(data)
    match = AUTOSAVE.search(data)
    position = match.start() if match else len(data)
    return data[:position] + INCLUDE_BLOCK + data[position:]


def foreign_reference(data):
    return re.search(rb'(?im)^[ \t]*\[[ \t]*(?:snapphonic_|include[^\]\r\n]*snapphonic)', without_addon(data)) is not None


def active_config():
    try:
        path = Path(query('/printer/info')['config_file'])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return CONFIG_DIR / path.name if path.name in CONFIG_NAMES else None


def check_configs():
    if CONFIG_DIR.is_symlink() or not CONFIG_DIR.is_dir() or not regular_dir(EXTRAS):
        raise RuntimeError('No verified Klipper addon include path')
    active = active_config()
    if active is None or read_config(active) is None:
        raise RuntimeError('No verified Klipper addon include path')
    for path in config_files():
        data = read_config(path)
        if data is not None and foreign_reference(data):
            raise RuntimeError('Existing Klipper config does not belong to Snapphonic')
    return active


def set_include(active):
    for path in config_files():
        data = read_config(path)
        if data is None:
            continue
        wanted = with_addon(data) if path == active else without_addon(data)
        if wanted != data:
            write_atomic(path, wanted)


def remove_legacy():
    # Klipper cannot start with this include once the U1 has reset its root file system, so it never stays.
    for path in config_files():
        data = path.read_bytes() if path.is_file() and not path.is_symlink() else b''
        clean = LEGACY_LINES.sub(b'', data.replace(LEGACY_INCLUDE, b''))
        if clean != data:
            write_atomic(path, clean)
    for path in LEGACY_CFGS:
        if path.is_file() and not path.is_symlink() and path.read_bytes() == LEGACY_CFG_DATA:
            path.unlink()
            sync_dir(path.parent)
    if LEGACY_MODULE.is_file() and not LEGACY_MODULE.is_symlink() and sha256(LEGACY_MODULE.read_bytes()) in LEGACY_MODULES:
        LEGACY_MODULE.unlink()
        sync_dir(EXTRAS)


# --- Klipper add-on ----------------------------------------------------------------------------

def addon_status():
    try:
        hashes = manifest()['sha256']
        ready = (os.readlink(ADDON) == str(PACKAGE) and (PACKAGE / 'addon.cfg').is_file()
                 and all(sha256((PACKAGE / target).read_bytes()) == hashes[name] for name, target in ADDON_FILES))
    except (OSError, ValueError, KeyError, TypeError):
        ready = False
    try:
        script = sha256(BOOT.read_bytes())
    except OSError:
        script = None
    try:
        hook = b'# snapphonic-managed-boot begin\n' in BOOT_HOOK.read_bytes()
    except OSError:
        hook = False
    active = active_config()
    included = active is not None and active.is_file() and INCLUDE in active.read_bytes()
    persistent = PERSISTENT.is_file()
    advanced = any(path.is_file() for path in ADVANCED)
    return {'ready': ready, 'script': script, 'hook': hook, 'persistent': persistent, 'advanced': advanced,
            'automatic': ready and script is not None and hook and included and persistent and advanced}


def publish_addon():
    # The boot script does the same before every start of Klipper. Until it is installed, root runs it.
    if BOOT.is_file() and regular_dir(RUN) and os.access(RUN, os.W_OK | os.X_OK):
        try:
            subprocess.run([str(BOOT), 'start'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=40, check=False)
        except (OSError, subprocess.SubprocessError):
            pass


def withdraw_addon():
    if PACKAGE.exists():
        old = RUN / ('.old-' + uuid.uuid4().hex)
        os.rename(PACKAGE, old)
        shutil.rmtree(old, ignore_errors=True)


def block_addon():
    # Klipper refused to start with the add-on: keep it out, also after a restart, until the next installation.
    withdraw_addon()
    write_atomic(APP / 'installation.json', json.dumps(dict(manifest(), blocked=True)).encode('utf-8'))


# --- Installation ------------------------------------------------------------------------------

def discard(path):
    removed = BASE / ('.removed-' + uuid.uuid4().hex)
    os.replace(path, removed)
    shutil.rmtree(removed, ignore_errors=True)


def leftovers(kind):
    paths = [path for path in BASE.iterdir() if re.fullmatch(r'\.%s-[0-9a-f]{32}' % kind, path.name)]
    if any(not regular_dir(path) for path in paths):
        raise RuntimeError('Installation needs manual recovery')
    return paths


def recover():
    # Klipper needs none of these files to start, so an interrupted operation is only finished or undone here.
    if not regular_dir(BASE):
        return
    for path in leftovers('stage') + leftovers('removed'):
        shutil.rmtree(path)
    for path in (*BASE.iterdir(), *(CONFIG_DIR.iterdir() if CONFIG_DIR.is_dir() else ())):
        if re.fullmatch(r'\.snapphonic-[0-9a-f]{32}', path.name) and path.is_file():
            path.unlink()
    if APP.is_symlink() or APP.exists() and not regular_dir(APP):
        raise RuntimeError('Unsafe installation directory')
    backups = leftovers('backup')
    present = [APP, *backups] if APP.exists() else backups
    for path in present:
        check_owned_files(path)
    if installed():
        for path in backups:
            discard(path)
        return
    usable = [path for path in backups if manifest(path)]
    if len(usable) > 1 or (manifest() or {'state': 'pending'}).get('state') != 'pending':
        raise RuntimeError('Installation needs manual recovery')
    if present:
        stop()
    for path in present:
        if path not in usable:
            discard(path)
    if not usable:
        set_include(None)
        return
    os.replace(usable[0], APP)
    sync_dir(BASE)
    publish_addon()
    try:
        serve()
    except (OSError, RuntimeError):
        pass


def write_new(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def read_package(digest):
    payload = sys.stdin.buffer.read(8_000_001)
    if len(payload) > 8_000_000 or hashlib.sha256(payload).hexdigest() != digest:
        raise RuntimeError('Invalid package integrity')
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        names = archive.namelist()
        if (not names or len(names) > 180 or len(set(names)) != len(names)
                or sum(archive.getinfo(name).file_size for name in names) > 8_000_000
                or any(not (name.startswith('studio/') or name.startswith('snapphonic/')
                            or name.startswith('prototype/') or name.startswith('tools/'))
                       or '..' in Path(name).parts or name.endswith('/')
                       or '\\' in name or not name.isascii()
                       or ((archive.getinfo(name).external_attr >> 16) & 0o170000) == 0o120000
                       or archive.getinfo(name).file_size > 2_000_000
                       for name in names)):
            raise RuntimeError('Unexpected package content')
        if not REQUIRED_FILES <= set(names):
            raise RuntimeError('Incomplete Snapphonic package')
        files = {name: archive.read(name) for name in names}
    package_info = json.loads(files['snapphonic/version.json'])
    version = package_info.get('version')
    if (not isinstance(version, str) or not re.fullmatch(r'1\.\d+\.\d+', version)
            or package_info.get('api_version') != 1):
        raise RuntimeError('Invalid Snapphonic version')
    return files, version


def install(digest):
    if sys.version_info < (3, 11):
        raise RuntimeError('Python 3.11 or newer is required')
    if (APP.exists() or APP.is_symlink()) and not installed():
        raise RuntimeError('Existing app directory is not managed by Snapphonic')
    previous = APP.exists()
    if previous:
        check_owned_files()
    if shutil.disk_usage(BASE).free < 24_000_000:
        raise RuntimeError('Insufficient free space')
    files, version = read_package(digest)
    if previous:
        old_version = installation_version()
        if old_version is None:
            raise RuntimeError('Unknown installed Snapphonic version')
        if tuple(map(int, version.split('.'))) < tuple(map(int, old_version.split('.'))):
            raise RuntimeError('Snapphonic downgrade is blocked')
    active = check_configs()
    stage = BASE / ('.stage-' + uuid.uuid4().hex)
    backup = BASE / ('.backup-' + uuid.uuid4().hex)
    info = {'owner': MARK, 'version': version, 'checksum': digest, 'installed_at': int(time.time()),
            'files': list(files), 'sha256': {name: sha256(data) for name, data in files.items()}, 'state': 'pending'}
    stopped = False
    try:
        stage.mkdir(mode=0o700)
        for name, data in files.items():
            write_new(stage / name, data)
        write_new(stage / 'installation.json', json.dumps(info).encode('utf-8'))
        for folder in {stage, *(path for path in stage.rglob('*') if path.is_dir())}:
            sync_dir(folder)
        if not changeable():
            raise RuntimeError('Printer is not idle or heaters are active')
        stop()
        stopped = True
        if previous:
            os.replace(APP, backup)
        os.replace(stage, APP)
        sync_dir(BASE)
        serve()
        set_include(active)
        info['state'] = 'ready'
        write_atomic(APP / 'installation.json', json.dumps(info).encode('utf-8'))
    except Exception:
        if stopped:
            try:
                stop()
            except (OSError, RuntimeError):
                pass
            if APP.exists() and not (previous and not backup.exists()):
                discard(APP)
            if backup.exists():
                os.replace(backup, APP)
                sync_dir(BASE)
            if previous:
                try:
                    serve()
                except (OSError, RuntimeError):
                    pass
            else:
                set_include(None)
        raise
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
    if backup.exists():
        try:
            discard(backup)
        except OSError:
            pass
    publish_addon()
    report_state()


def start():
    if not installed():
        raise RuntimeError('Snapphonic is not installed')
    if owned_server() is None:
        serve()
    report_state()


def uninstall():
    if installed():
        check_owned_files()
        stop()
        discard(APP)
    set_include(None)
    withdraw_addon()
    if ADDON.is_symlink() and os.readlink(ADDON) == str(PACKAGE):
        ADDON.unlink()
    (BASE / 'server.log').unlink(missing_ok=True)
    report_state(projects_preserved=True)


def firmware_restart():
    request = urllib.request.Request(MOONRAKER + '/printer/firmware_restart', data=b'{}',
                                     headers={'Content-Type': 'application/json'})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=15):
            pass
    except OSError:
        pass  # Klipper may drop the request while it restarts. The state below decides.
    restarted = False
    while time.monotonic() - started < 120:
        time.sleep(.5)
        status = klipper_status()
        state = klipper_state(status)
        restarted = restarted or state in (None, 'startup')
        if state in ('ready', 'error', 'shutdown') and (restarted or time.monotonic() - started > 20):
            return status
    return {}


def restart_klipper():
    managed = installed()
    if managed:
        set_include(check_configs())
        publish_addon()
        if not addon_status()['ready']:
            raise RuntimeError('Snapphonic Klipper module is not installed correctly')
    status = firmware_restart()
    if managed and addon_error(status):
        block_addon()
        if klipper_state(firmware_restart()) == 'ready':
            raise RuntimeError('Klipper restarted without the Snapphonic module')
        raise RuntimeError('Klipper restart was not confirmed')
    if klipper_state(status) != 'ready':
        raise RuntimeError('Klipper restart was not confirmed')
    if managed:
        plugin = {}
        for _ in range(20):
            plugin = plugin_status()
            if plugin['version'] == SHAPER_VERSION and plugin['supported']:
                break
            time.sleep(.5)
        else:
            if plugin['version'] not in (None, SHAPER_VERSION):
                raise RuntimeError('Klipper cached the previous module')
            raise RuntimeError('Klipper restarted but the Snapphonic shaper module is unsupported')
    report_state(restarted=True)


def changeable():
    return idle() or addon_error(klipper_status())


def report_state(**extra):
    present, plugin, addon = installed(), plugin_status(), addon_status()
    stopped = addon_error(klipper_status())
    loaded = plugin['version'] == SHAPER_VERSION
    try:
        modes = json_file(APP / 'snapphonic/version.json').get('sound_modes', []) if present else []
    except (OSError, ValueError, AttributeError):
        modes = []
    report(ok=True, installed=present, running=owned_server() is not None, version=installation_version(), sound_modes=modes,
           idle=stopped or idle(), plugin=plugin, addon=addon, klipper_stopped=stopped,
           restart_required=stopped or (addon['ready'] and not loaded if present else plugin['version'] is not None),
           **extra)


def main():
    if pwd.getpwuid(os.geteuid()).pw_name != 'lava':
        raise RuntimeError('SSH account lava is required')
    action = sys.argv[1]
    if action not in ('inspect', 'install', 'uninstall', 'start', 'restart', 'calibration', 'calibration_start', 'calibration_resume', 'calibration_stop', 'calibration_ping', 'session_start', 'session_ping', 'session_stop', 'session_status', 'music_play', 'music_status', 'music_stop', 'acoustic', 'moments'):
        raise RuntimeError('Unknown installer action')
    if not STORAGE.is_dir() or not os.access(STORAGE, os.W_OK | os.X_OK):
        raise RuntimeError('Persistent storage is not available')
    if BASE.is_symlink():
        raise RuntimeError('Unsafe installation directory')
    if action == 'moments':
        if not installed():
            raise RuntimeError('Snapphonic is not installed')
        path = BASE / 'moments.json'
        data = sys.stdin.buffer.read(2_000_001)
        if not data:
            report(ok=True, settings=json.loads(path.read_bytes())['settings'] if path.is_file() else None)
            return
        if len(data) > 2_000_000:
            raise ValueError('Settings too large')
        settings = json.loads(data)
        if settings['mode'] not in ('quiet', 'standard', 'loud'):
            raise ValueError('Invalid playback mode')
        os.environ['SNAPPHONIC_DATA_DIR'] = str(BASE / 'projects')
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(APP))
        from snapphonic.engine import plan
        tracks = {}
        for key in ('printDone', 'printStopped'):
            item = settings[key]
            song = item.pop('play', None)
            if item.get('on') is True:
                if not song or not song.get('volume', 100):
                    raise ValueError('Empty melody')
                track = plan(dict(song, soundMode=settings['mode']), transpose=0)
                tracks[key] = track['events']
        temp = BASE / ('moments-' + uuid.uuid4().hex + '.tmp')
        try:
            with temp.open('x') as out:
                json.dump({'settings': settings, 'tracks': tracks}, out, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
                out.flush()
                os.fsync(out.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
        report(ok=True)
        return
    if action.startswith('music_'):
        if not installed() or owned_server() is None:
            raise RuntimeError('Snapphonic server is not running')
        if action == 'music_play':
            payload = sys.stdin.buffer.read(1_000_001)
            if not payload or len(payload) > 1_000_000:
                raise RuntimeError('Invalid playback request')
            body = json.loads(payload)
            if not isinstance(body, dict) or type(body.get('bed_clear')) is not bool:
                raise RuntimeError('Invalid playback request')
            request = urllib.request.Request('http://127.0.0.1:8765/api/v1/playback/start',
                                             data=payload, headers={'Content-Type': 'application/json'})
        elif action == 'music_status':
            request = urllib.request.Request('http://127.0.0.1:8765/api/v1/playback')
        else:
            request = urllib.request.Request('http://127.0.0.1:8765/api/v1/playback/stop',
                                             data=b'{}', headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            try:
                details = json.load(error)
                raise RuntimeError(details.get('message', 'Playback unavailable')) from error
            except (ValueError, KeyError, TypeError):
                raise RuntimeError('Playback unavailable') from error
        report(ok=True, playback=result)
        return
    if action.startswith('session_'):
        if not installed() or owned_server() is None:
            raise RuntimeError('Snapphonic server is not running')
        request = urllib.request.Request('http://127.0.0.1:8765/api/v1/session/' + action[8:],
                                         data=b'{}', headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError('Unable to manage music session') from error
        report(ok=True, session=result)
        return
    if action.startswith('calibration_'):
        if not installed() or owned_server() is None:
            raise RuntimeError('Snapphonic server is not running')
        if action in ('calibration_start', 'calibration_resume'):
            payload = sys.stdin.buffer.read(200)
            if not payload or len(payload) > 160:
                raise RuntimeError('Invalid calibration confirmation')
            body = json.loads(payload)
            if not isinstance(body, dict) or body.get('bed_clear') is not True:
                raise RuntimeError('Confirm a clear bed before calibration')
        else:
            payload = b'{}'
        request = urllib.request.Request('http://127.0.0.1:8765/api/v1/calibration/' + action[12:],
                                         data=payload, headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            try:
                details = json.load(error)
                raise RuntimeError(details.get('message', 'Calibration unavailable')) from error
            except (ValueError, KeyError, TypeError):
                raise RuntimeError('Calibration unavailable') from error
        report(ok=True, calibration=result)
        return
    if action == 'acoustic':
        data = {'ready': False}
        if installed() and owned_server() is not None:
            try:
                with urllib.request.urlopen('http://127.0.0.1:8765/api/v1/acoustic', timeout=8) as response:
                    result = json.load(response)
                if isinstance(result, dict):
                    data = result
            except (OSError, ValueError):
                pass
        report(ok=True, acoustic=data)
        return
    if action == 'calibration':
        data = {'available': False, 'state': 'unavailable'}
        if installed() and owned_server() is not None:
            # The first answer after a restart reads the serial from Moonraker and rebuilds the profile model,
            # which can take several seconds. A timeout is reported as unreachable, never as "not tuned".
            data['reachable'] = False
            try:
                with urllib.request.urlopen('http://127.0.0.1:8765/api/v1/calibration', timeout=15) as response:
                    result = json.load(response)
                if isinstance(result, dict):
                    data = result
            except (OSError, ValueError):
                pass
        report(ok=True, calibration=data)
        return
    if action == 'inspect' and not BASE.exists():
        if changeable():
            remove_legacy()
        report_state()
        return
    BASE.mkdir(mode=0o700, parents=True, exist_ok=True)
    import fcntl
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    descriptor = os.open(BASE / '.install.lock', flags, 0o600)
    with os.fdopen(descriptor, 'rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another Snapphonic operation is running') from None
        safe = changeable()
        if safe:
            recover()
            remove_legacy()
        if action == 'inspect':
            report_state()
        elif not safe:
            raise RuntimeError('Printer is not idle or heaters are active')
        elif action == 'install' and len(sys.argv) == 3:
            install(sys.argv[2])
        elif action == 'uninstall':
            uninstall()
        elif action == 'start':
            start()
        elif action == 'restart':
            restart_klipper()
        else:
            raise RuntimeError('Unknown installer action')


try:
    main()
except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as error:
    codes = {
        'SSH account lava is required': 'onlyLava',
        'Printer is not idle or heaters are active': 'busy',
        'Python 3.11 or newer is required': 'python',
        'Existing app directory is not managed by Snapphonic': 'foreignFiles',
        'Unsafe installation directory': 'unsafePath',
        'Insufficient free space': 'noSpace',
        'Invalid package integrity': 'integrity',
        'Unexpected package content': 'integrity',
        'Incomplete Snapphonic package': 'integrity',
        'Invalid Snapphonic version': 'integrity',
        'Snapphonic server did not stop': 'stopFailed',
        'Snapphonic service could not start': 'startFailed',
        'Unknown installer action': 'action',
        'Another Snapphonic operation is running': 'busyOperation',
        'Unrecognized Snapphonic installation': 'foreignFiles',
        'Snapphonic is not installed': 'notInstalled',
        'No newer Snapphonic version': 'noUpdate',
        'Snapphonic downgrade is blocked': 'noUpdate',
        'Unknown installed Snapphonic version': 'recovery',
        'Installation needs manual recovery': 'recovery',
        'Unrecognized service on Snapphonic port': 'portBusy',
        'Persistent storage is not available': 'storage',
        'No verified Klipper addon include path': 'shaperPath',
        'Existing Klipper module does not belong to Snapphonic': 'shaperConflict',
        'Existing Klipper config does not belong to Snapphonic': 'shaperConflict',
        'Unsafe Klipper config path': 'unsafePath',
        'Snapphonic Klipper module is not installed correctly': 'shaperMissing',
        'Klipper restarted but the Snapphonic shaper module is unsupported': 'shaperUnsupported',
        'Klipper cached the previous module': 'powerCycle',
        'Klipper restarted without the Snapphonic module': 'addonRejected',
        'Klipper restart was not confirmed': 'restartFailed',
    }
    report(ok=False, code=codes.get(str(error), 'installFailed'), message=str(error)[:200])
    sys.exit(1)
