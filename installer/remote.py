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
PLUGIN = Path('/home/lava/klipper/klippy/extras/snapphonic_shaper.py')
KLIPPER_CFG = STORAGE / 'config/printer.cfg'
PLUGIN_CFG = STORAGE / 'config/snapphonic_shaper.cfg'
LEGACY_PLUGIN_CFG = STORAGE / 'config/bespok3d/klipper/snapphonic_shaper.cfg'
PLUGIN_CFG_DATA = b'[snapphonic_shaper]\n'
PLUGIN_INCLUDE = b'\n# snapphonic-managed-v1\n[include snapphonic_shaper.cfg]\n'
SHAPER_VERSION = '1.0.5'


def plugin_status():
    try:
        with urllib.request.urlopen('http://127.0.0.1:7125/printer/objects/query?snapphonic_shaper', timeout=3) as response:
            data = json.load(response)['result']['status'].get('snapphonic_shaper', {})
        return {'version': data.get('version'), 'supported': data.get('supported') is True, 'active': data.get('active') is True,
                'reason': data.get('reason')}
    except (OSError, ValueError, KeyError, TypeError):
        return {'version': None, 'supported': False, 'active': False, 'reason': 'Module requires Klipper restart'}


def plugin_validate(source, previous=None):
    if (not PLUGIN.parent.is_dir() or PLUGIN.parent.is_symlink()
            or not KLIPPER_CFG.is_file() or KLIPPER_CFG.is_symlink()
            or PLUGIN_CFG.parent.is_symlink()):
        raise RuntimeError('No verified Klipper addon include path')
    config = KLIPPER_CFG.read_bytes()
    if (config.count(PLUGIN_INCLUDE) > 1 or
            config.count(b'[include snapphonic_shaper.cfg]') != config.count(PLUGIN_INCLUDE)):
        raise RuntimeError('Existing Klipper config does not belong to Snapphonic')
    if (PLUGIN.exists() or PLUGIN.is_symlink()) and (PLUGIN.is_symlink() or not PLUGIN.is_file()
            or PLUGIN.read_bytes() not in (source, previous)):
        raise RuntimeError('Existing Klipper module does not belong to Snapphonic')
    if (PLUGIN_CFG.exists() or PLUGIN_CFG.is_symlink()) and (PLUGIN_CFG.is_symlink()
            or not PLUGIN_CFG.is_file() or PLUGIN_CFG.read_bytes() != PLUGIN_CFG_DATA):
        raise RuntimeError('Existing Klipper config does not belong to Snapphonic')
    if (LEGACY_PLUGIN_CFG.exists() or LEGACY_PLUGIN_CFG.is_symlink()) and (
            LEGACY_PLUGIN_CFG.is_symlink() or not LEGACY_PLUGIN_CFG.is_file()
            or LEGACY_PLUGIN_CFG.read_bytes() != PLUGIN_CFG_DATA):
        raise RuntimeError('Existing Klipper config does not belong to Snapphonic')


def plugin_sync(source):
    for path, data in ((PLUGIN, source), (PLUGIN_CFG, PLUGIN_CFG_DATA)):
        if path.is_file() and path.read_bytes() == data:
            continue
        temp = path.parent / ('.snapphonic-' + uuid.uuid4().hex)
        try:
            with temp.open('xb') as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    config = KLIPPER_CFG.read_bytes()
    if PLUGIN_INCLUDE not in config:
        temp = KLIPPER_CFG.parent / ('.snapphonic-' + uuid.uuid4().hex)
        try:
            with temp.open('xb') as file:
                file.write(config + PLUGIN_INCLUDE)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temp, KLIPPER_CFG.stat().st_mode & 0o777)
            os.replace(temp, KLIPPER_CFG)
        finally:
            temp.unlink(missing_ok=True)
    if LEGACY_PLUGIN_CFG.is_file() and LEGACY_PLUGIN_CFG.read_bytes() == PLUGIN_CFG_DATA:
        LEGACY_PLUGIN_CFG.unlink()


def plugin_remove():
    config = KLIPPER_CFG.read_bytes()
    if PLUGIN_INCLUDE in config:
        temp = KLIPPER_CFG.parent / ('.snapphonic-' + uuid.uuid4().hex)
        try:
            with temp.open('xb') as file:
                file.write(config.replace(PLUGIN_INCLUDE, b'', 1))
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temp, KLIPPER_CFG.stat().st_mode & 0o777)
            os.replace(temp, KLIPPER_CFG)
        finally:
            temp.unlink(missing_ok=True)
    PLUGIN_CFG.unlink(missing_ok=True)
    if LEGACY_PLUGIN_CFG.is_file() and LEGACY_PLUGIN_CFG.read_bytes() == PLUGIN_CFG_DATA:
        LEGACY_PLUGIN_CFG.unlink()
    PLUGIN.unlink(missing_ok=True)


def report(**data):
    print(json.dumps(data, separators=(',', ':'), ensure_ascii=False), flush=True)


def regular_dir(path):
    return path.is_dir() and not path.is_symlink()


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


def idle():
    url = ('http://127.0.0.1:7125/printer/objects/query?'
           'webhooks&print_stats&idle_timeout&motion_report&virtual_sdcard&pause_resume&heater_bed&extruder&extruder1&extruder2&extruder3')
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            data = json.load(response)['result']['status']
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


def installed():
    try:
        if not regular_dir(APP):
            return False
        data = json.loads((APP / 'installation.json').read_text(encoding='utf-8'))
        return data.get('owner') == MARK and data.get('state', 'ready') == 'ready'
    except (OSError, ValueError):
        return False


def installation_version():
    if not installed():
        return None
    try:
        version = json.loads((APP / 'installation.json').read_text(encoding='utf-8')).get('version')
        return version if isinstance(version, str) and re.fullmatch(r'1\.\d+\.\d+', version) else None
    except (OSError, ValueError):
        return None


def check_owned_files(root=APP):
    marker = root / 'installation.json'
    if not regular_dir(root) or marker.is_symlink() or not marker.is_file():
        raise RuntimeError('Unrecognized Snapphonic installation')
    data = json.loads(marker.read_text(encoding='utf-8'))
    if data.get('owner') != MARK or not isinstance(data.get('files'), list):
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



def recover():
    if not regular_dir(BASE):
        return
    backups = [path for path in BASE.iterdir()
               if re.fullmatch(r'\.backup-[0-9a-f]{32}', path.name)]
    if len(backups) > 1 or any(not regular_dir(path) for path in backups):
        raise RuntimeError('Installation needs manual recovery')
    backup = backups[0] if backups else None
    stage_dirs = [path for path in BASE.iterdir()
                  if re.fullmatch(r'\.stage-[0-9a-f]{32}', path.name)]
    removed_dirs = [path for path in BASE.iterdir()
                    if re.fullmatch(r'\.removed-[0-9a-f]{32}', path.name)]
    if any(not regular_dir(path) for path in stage_dirs + removed_dirs):
        raise RuntimeError('Installation needs manual recovery')
    for path in stage_dirs + removed_dirs:
        shutil.rmtree(path)
    if APP.exists() or APP.is_symlink():
        if not regular_dir(APP):
            raise RuntimeError('Unsafe installation directory')
        state = json.loads((APP / 'installation.json').read_text(encoding='utf-8')).get('state', 'ready')
        check_owned_files()
        if state == 'pending':
            next_plugin = (APP / 'snapphonic/klipper_shaper.py').read_bytes()
            if backup:
                check_owned_files(backup)
                previous_plugin = (backup / 'snapphonic/klipper_shaper.py').read_bytes()
                plugin_validate(previous_plugin, next_plugin)
            else:
                plugin_validate(next_plugin, next_plugin)
            stop()
            if backup:
                plugin_sync(previous_plugin)
            else:
                plugin_remove()
            removed = BASE / ('.removed-' + uuid.uuid4().hex)
            os.replace(APP, removed)
            if backup:
                os.replace(backup, APP)
            shutil.rmtree(removed)
            if backup:
                try:
                    serve()
                except (OSError, RuntimeError):
                    pass
            return
        if state != 'ready':
            raise RuntimeError('Installation needs manual recovery')
        if backup:
            check_owned_files(backup)
            removed = BASE / ('.removed-' + uuid.uuid4().hex)
            os.replace(backup, removed)
            try:
                shutil.rmtree(removed)
            except OSError:
                pass
    elif backup:
        check_owned_files(backup)
        stop()
        os.replace(backup, APP)
        serve()



def install(digest):
    if not idle():
        raise RuntimeError('Printer is not idle or heaters are active')
    if sys.version_info < (3, 11):
        raise RuntimeError('Python 3.11 or newer is required')
    if (APP.exists() or APP.is_symlink()) and not installed():
        raise RuntimeError('Existing app directory is not managed by Snapphonic')
    previous = APP.exists()
    if previous:
        check_owned_files()
    if shutil.disk_usage(BASE).free < 24_000_000:
        raise RuntimeError('Insufficient free space')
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
        if not {'snapphonic/__init__.py', 'snapphonic/serve.py',
                'snapphonic/library.py', 'snapphonic/calibration_status.py', 'snapphonic/session.py',
                'snapphonic/engine.py', 'snapphonic/profile_builder.py', 'snapphonic/spectrum.py', 'snapphonic/acoustic.py', 'snapphonic/combination.py', 'snapphonic/acoustic_reference.json', 'snapphonic/loudness_reference.json', 'snapphonic/loudness.py', 'snapphonic/manual_map.py', 'snapphonic/tuner.py', 'snapphonic/playback.py', 'snapphonic/klipper_shaper.py', 'prototype/waveform.py',
                'snapphonic/version.json', 'tools/manual_keyboard.py', 'tools/manual_keyboard.html',
                'studio/index.html', 'studio/app.js', 'studio/locales/bundle.js',
                'studio/acoustic-reference.js', 'studio/acoustic-strings.js',
                'studio/acoustic-model.js', 'studio/acoustic-ui.js', 'studio/acoustic.css',
                'studio/assets/app-icon.png'} <= set(names):
            raise RuntimeError('Incomplete Snapphonic package')
        package_info = json.loads(archive.read('snapphonic/version.json'))
        version = package_info.get('version')
        if (not isinstance(version, str) or not re.fullmatch(r'1\.\d+\.\d+', version)
                or package_info.get('api_version') != 1):
            raise RuntimeError('Invalid Snapphonic version')
        previous_plugin = (APP / 'snapphonic/klipper_shaper.py').read_bytes() if previous and (APP / 'snapphonic/klipper_shaper.py').is_file() else None
        next_plugin = archive.read('snapphonic/klipper_shaper.py')
        plugin_validate(next_plugin, previous_plugin)
        if previous:
            old_version = installation_version()
            if old_version is None:
                raise RuntimeError('Unknown installed Snapphonic version')
            proposed = tuple(map(int, version.split('.')))
            installed_version = tuple(map(int, old_version.split('.')))
            if proposed < installed_version:
                raise RuntimeError('Snapphonic downgrade is blocked')
        stage = BASE / ('.stage-' + uuid.uuid4().hex)
        backup = BASE / ('.backup-' + uuid.uuid4().hex)
        stage.mkdir(mode=0o700)
        moved = False
        stopped = False
        plugin_backup = {path: path.read_bytes() if path.is_file() else None
                         for path in (PLUGIN, PLUGIN_CFG, KLIPPER_CFG, LEGACY_PLUGIN_CFG)}
        try:
            for name in names:
                target = stage / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as source, target.open('xb') as dest:
                    shutil.copyfileobj(source, dest)
            manifest = {'owner': MARK, 'version': version, 'checksum': digest,
                        'installed_at': int(time.time()), 'files': names, 'state': 'pending'}
            (stage / 'installation.json').write_text(json.dumps(manifest), encoding='utf-8')
            if not idle():
                raise RuntimeError('Printer is not idle or heaters are active')
            stop()
            stopped = True
            if previous:
                os.replace(APP, backup)
            os.replace(stage, APP)
            moved = True
            serve()
            plugin_sync(next_plugin)
            manifest['state'] = 'ready'
            marker = APP / 'installation.json'
            temporary = APP / '.installation.tmp'
            with temporary.open('w', encoding='utf-8') as file:
                json.dump(manifest, file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, marker)
        except Exception:
            for path, old in plugin_backup.items():
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    temp = path.parent / ('.snapphonic-rollback-' + uuid.uuid4().hex)
                    try:
                        temp.write_bytes(old)
                        if path == KLIPPER_CFG:
                            os.chmod(temp, path.stat().st_mode & 0o777)
                        os.replace(temp, path)
                    finally:
                        temp.unlink(missing_ok=True)
            retired = None
            if moved:
                stop()
                retired = BASE / ('.removed-' + uuid.uuid4().hex)
                os.replace(APP, retired)
            if previous and backup.exists() and not APP.exists():
                os.replace(backup, APP)
            if retired:
                try:
                    shutil.rmtree(retired)
                except OSError:
                    pass
            if previous and stopped and installed():
                try:
                    serve()
                except Exception:
                    pass
            raise
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    report(ok=True, installed=True, running=True, version=version, autostart=False,
           restart_required=plugin_status()['version'] != SHAPER_VERSION)
    if previous:
        try:
            removed = BASE / ('.removed-' + uuid.uuid4().hex)
            os.replace(backup, removed)
            shutil.rmtree(removed)
        except OSError:
            pass


def start():
    if not installed():
        raise RuntimeError('Snapphonic is not installed')
    if not idle():
        raise RuntimeError('Printer is not idle or heaters are active')
    if owned_server() is None:
        serve()
    report(ok=True, installed=True, running=True, version=installation_version(), autostart=False)


def uninstall():
    if not installed():
        report(ok=True, installed=False, running=False, version=None)
        return
    if not idle() or plugin_status()['active']:
        raise RuntimeError('Printer is not idle or heaters are active')
    check_owned_files()
    source = APP / 'snapphonic/klipper_shaper.py'
    if source.is_file():
        plugin_validate(source.read_bytes(), source.read_bytes())
    old_files = {path: path.read_bytes() if path.is_file() else None
                 for path in (PLUGIN, PLUGIN_CFG, KLIPPER_CFG, LEGACY_PLUGIN_CFG)}
    stop()
    removed = BASE / ('.removed-' + uuid.uuid4().hex)
    os.replace(APP, removed)
    try:
        if (removed / 'snapphonic/klipper_shaper.py').is_file():
            plugin_remove()
    except Exception:
        for path, contents in old_files.items():
            if contents is None:
                path.unlink(missing_ok=True)
            else:
                temp = path.parent / ('.snapphonic-rollback-' + uuid.uuid4().hex)
                try:
                    temp.write_bytes(contents)
                    if path == KLIPPER_CFG:
                        os.chmod(temp, path.stat().st_mode & 0o777)
                    os.replace(temp, path)
                finally:
                    temp.unlink(missing_ok=True)
        os.replace(removed, APP)
        serve()
        raise
    try:
        shutil.rmtree(removed)
    except OSError:
        pass
    (BASE / 'server.log').unlink(missing_ok=True)
    report(ok=True, installed=False, running=False, projects_preserved=True,
           restart_required=plugin_status()['version'] is not None)


def restart_klipper():
    if not idle() or plugin_status()['active']:
        raise RuntimeError('Printer is not idle or heaters are active')
    if installed():
        source = APP / 'snapphonic/klipper_shaper.py'
        if (not source.is_file() or PLUGIN.read_bytes() != source.read_bytes()
                or PLUGIN_CFG.read_bytes() != PLUGIN_CFG_DATA
                or PLUGIN_INCLUDE not in KLIPPER_CFG.read_bytes()):
            raise RuntimeError('Snapphonic Klipper module is not installed correctly')
    request = urllib.request.Request('http://127.0.0.1:7125/printer/firmware_restart', data=b'{}',
                                     headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=15):
        pass
    deadline = time.monotonic() + 45
    time.sleep(2)
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen('http://127.0.0.1:7125/printer/objects/query?webhooks', timeout=2) as response:
                state = json.load(response)['result']['status']['webhooks']['state']
            if state == 'ready':
                status = plugin_status()
                if installed() and status['version'] and status['version'] != SHAPER_VERSION:
                    raise RuntimeError('Klipper cached the previous module')
                if installed() and (status['version'] != SHAPER_VERSION or not status['supported']):
                    raise RuntimeError('Klipper restarted but the Snapphonic shaper module is unsupported')
                report(ok=True, restarted=True, restart_required=False)
                return
        except (OSError, ValueError, KeyError, TypeError):
            pass
        time.sleep(1)
    raise RuntimeError('Klipper restart was not confirmed')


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
        if settings['mode'] not in ('standard', 'loud'):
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
        status = plugin_status()
        report(ok=True, installed=False, running=False, version=None, idle=idle(), autostart=False,
               plugin=status, restart_required=status['version'] is not None)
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
        safe = idle()
        if safe:
            recover()
        if action == 'inspect':
            status = plugin_status()
            report(ok=True, installed=installed(), running=owned_server() is not None,
                   version=installation_version(), idle=safe, autostart=False,
                   plugin=status, restart_required=(installed() and status['version'] != SHAPER_VERSION
                                                    or not installed() and status['version'] is not None))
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
        'Unknown files in Snapphonic installation': 'unknownFiles',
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
        'Klipper restart was not confirmed': 'restartFailed',
    }
    report(ok=False, code=codes.get(str(error), 'installFailed'), message=str(error)[:200])
    sys.exit(1)
