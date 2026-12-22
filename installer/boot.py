#!/usr/bin/python3 -I
# snapphonic-managed-boot-v1
"""Snapphonic add-on on the Snapmaker U1: runs on every power-on before Klipper starts.

Klipper reads the add-on only through an optional include of ADDON/*.cfg. ADDON links to /run, which is
empty after every power-on, and this script fills it only when all add-on files match their checksums.
Without this script, with damaged files or after a firmware update Klipper starts without the add-on.

rcS lists the init scripts before S01aoverlayfs mounts the layer that holds this file, so rcS alone would
never start it. S49chrony reads HOOK, a file that the factory system leaves out, and starts it from there.

The U1 also resets its root file system on every boot unless /oem/.debug exists. Snapphonic Studio creates
that factory marker only after the owner agrees, and removes it again unless something else relies on it.
"""
import filecmp
import hashlib
import json
import os
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import syslog
import uuid


OWNER = 'snapphonic-managed-v1'
SCRIPT = '/etc/init.d/S59snapphonic'
SCRIPT_MARK = b'#!/usr/bin/python3 -I\n# snapphonic-managed-boot-'
HOOK = '/etc/default/chrony'
HOOK_READER = '/etc/init.d/S49chrony'
HOOK_BLOCK = b"""# snapphonic-managed-boot begin
# Prepares the Snapphonic add-on before Klipper starts. S49chrony reads this file on every power-on.
[ "$1" = start ] && [ ! -e /run/klipper.pid ] && [ -x /etc/init.d/S59snapphonic ] && /etc/init.d/S59snapphonic start
# snapphonic-managed-boot end
"""
HOOK_LINES = re.compile(rb'# snapphonic-managed-boot begin\n.*?# snapphonic-managed-boot end\n', re.DOTALL)
BASE = '/home/lava/printer_data/snapphonic'
EXTRAS = '/home/lava/klipper/klippy/extras'
ADDON = EXTRAS + '/snapphonic_addon'
RUN = '/run/snapphonic'
PACKAGE = RUN + '/klipper'
FILES = (('snapphonic/klipper_loader.py', '__init__.py'), ('snapphonic/klipper_shaper.py', 'shaper.py'),
         ('prototype/waveform.py', 'waveform.py'))
SECTION = b'# snapphonic-managed-v2\n[snapphonic_addon]\n'

RESET = '/etc/init.d/S01aoverlayfs'
UPPER = '/oem/overlay/upper'
MARKER = '/oem/.debug'
MARKER_TEXT = b'Created by Snapphonic Studio to keep the add-on after a restart.\n'
ADVANCED = ('/oem/printer_data/.fluidd', '/oem/.factory')
# With the marker the U1 screen keeps Wi-Fi networks in /etc, without it in printer_data/gui.
WIFI = '/etc/wpa_supplicant.conf'
WIFI_SAVED = ('/oem/printer_data/gui', 'wpa_supplicant.conf')
WIFI_CARRY = '/etc/.snapphonic-wifi'
SESSION = '/run/snapphonic.persistent'
# What a U1 without add-ons writes to its root file system by itself. Anything else, such as another
# add-on, a changed password or an SSH key, relies on the marker.
FACTORY = '/overlay'
FACTORY_CHANGES = re.compile(r'(?:var|tmp|run|etc/mosquitto|etc/dropbear)/|(?:.*/)?__pycache__/|root/\.\w*history$'
                             r'|etc/(?:wpa_supplicant\.conf|resolv\.conf|localtime|timezone|adjtime|\.snapphonic-wifi)$'
                             r'|home/lava/off$|crond\.reboot$')


class Refused(Exception):
    pass


def read_file(path, limit=2_000_000, folder=None):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
    with os.fdopen(descriptor, 'rb') as file:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('Not a regular file: ' + path)
        return file.read(limit), info


def write_file(path, data, mode, owner=None, folder=None):
    parent = os.path.dirname(path)
    temp = os.path.join(parent, '.snapphonic-' + uuid.uuid4().hex)
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                         dir_fd=folder)
    try:
        with os.fdopen(descriptor, 'wb') as file:
            file.write(data)
            if owner is not None:
                os.fchown(descriptor, *owner)
            os.fchmod(descriptor, mode)
            file.flush()
            os.fsync(descriptor)
        os.replace(temp, path, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        os.unlink(temp, dir_fd=folder)
        raise
    if folder is None:
        sync_folder(parent)
    else:
        os.fsync(folder)


def sync_folder(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def persistent():
    return os.path.isfile(MARKER)


def own_marker():
    try:
        return read_file(MARKER)[0] == MARKER_TEXT
    except (OSError, ValueError):
        return False


# --- Wi-Fi networks ----------------------------------------------------------------------------

def wifi_folder():
    return os.open(WIFI_SAVED[0], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)


def carry_networks():
    folder = wifi_folder()
    try:
        saved = read_file(WIFI_SAVED[1], folder=folder)[0]
    finally:
        os.close(folder)
    if b'network=' in saved:
        write_file(WIFI, saved, 0o600, (0, 0))


def save_networks():
    # Only an existing copy is refreshed: a factory reset deletes it and old networks must not come back.
    current = read_file(WIFI)[0]
    if b'network=' not in current:
        return
    folder = wifi_folder()
    try:
        saved, info = read_file(WIFI_SAVED[1], folder=folder)
        if saved != current:
            write_file(WIFI_SAVED[1], current, stat.S_IMODE(info.st_mode), (info.st_uid, info.st_gid), folder)
    finally:
        os.close(folder)


def keep_networks():
    if os.path.lexists(WIFI_CARRY):
        try:
            carry_networks()
        except FileNotFoundError:
            pass
        os.unlink(WIFI_CARRY)
    else:
        try:
            save_networks()
        except FileNotFoundError:
            pass
    write_file(SESSION, b'', 0o644)


# --- Klipper add-on ----------------------------------------------------------------------------

def installed_files():
    # An interrupted update leaves the previous version complete in its backup directory.
    folders = [BASE + '/app']
    try:
        folders += sorted(BASE + '/' + name for name in os.listdir(BASE) if re.fullmatch(r'\.backup-[0-9a-f]{32}', name))
    except OSError:
        pass
    reason = 'missing'
    for folder in folders:
        try:
            info = json.loads(read_file(folder + '/installation.json')[0])
            if info['owner'] != OWNER or info.get('state', 'ready') != 'ready':
                continue
            if info.get('blocked'):
                raise Refused('blocked')
            files = {}
            for name, target in FILES:
                data = read_file(folder + '/' + name)[0]
                if hashlib.sha256(data).hexdigest() != info['sha256'][name]:
                    raise ValueError('Changed file: ' + name)
                compile(data, name, 'exec')
                files[target] = data
            return files, info.get('version')
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError, SyntaxError) as error:
            reason = 'damaged'
            syslog.syslog('Snapphonic files in %s are not used: %s' % (folder, error))
    raise Refused(reason)


def withdraw():
    if os.path.lexists(PACKAGE):
        old = RUN + '/.old-' + uuid.uuid4().hex
        os.rename(PACKAGE, old)
    for name in os.listdir(RUN):
        if name.startswith(('.old-', '.new-')):
            shutil.rmtree(RUN + '/' + name, ignore_errors=True)


def publish():
    withdraw()
    files, version = installed_files()
    if os.path.islink(ADDON):
        if os.readlink(ADDON) != PACKAGE:
            raise Refused('conflict')
    elif os.path.lexists(ADDON):
        raise Refused('conflict')
    else:
        os.symlink(PACKAGE, ADDON)
    new = RUN + '/.new-' + uuid.uuid4().hex
    os.mkdir(new, 0o755)
    for name, data in (*files.items(), ('addon.cfg', SECTION)):
        with open(new + '/' + name, 'xb') as file:
            file.write(data)
    os.rename(new, PACKAGE)
    return version


def start():
    signal.alarm(20)
    if os.geteuid() == 0:
        if persistent() and not os.path.exists('/run/klipper.pid'):
            try:
                keep_networks()
            except (OSError, ValueError) as error:
                syslog.syslog('Snapphonic could not keep the Wi-Fi networks: %s' % error)
        user = pwd.getpwnam('lava')
        os.makedirs(RUN, 0o755, exist_ok=True)
        os.chown(RUN, user.pw_uid, user.pw_gid)
        os.initgroups(user.pw_name, user.pw_gid)
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)
    result = {'active': False, 'version': None, 'reason': None}
    try:
        result['version'] = publish()
        result['active'] = True
    except Refused as error:
        result['reason'] = str(error)
    except (OSError, ValueError) as error:
        result['reason'] = 'failed'
        syslog.syslog('Snapphonic add-on is not used: %s' % error)
    temp = RUN + '/.status-' + uuid.uuid4().hex
    with open(temp, 'x', encoding='ascii') as file:
        json.dump(result, file)
    os.replace(temp, RUN + '/status.json')
    syslog.syslog('Snapphonic add-on: %s' % (result['version'] if result['active'] else result['reason']))
    return result


def stop():
    # A firmware update has already removed the marker here, but the networks are still in /etc.
    signal.alarm(10)
    if os.geteuid() == 0 and os.path.exists(SESSION):
        try:
            save_networks()
        except (OSError, ValueError) as error:
            syslog.syslog('Snapphonic could not save the Wi-Fi networks: %s' % error)


# --- Installation over SSH as root -------------------------------------------------------------

def check_system():
    try:
        reset, reader = read_file(RESET)[0], read_file(HOOK_READER)[0]
        with open('/proc/self/mountinfo', encoding='utf-8') as mounts:
            root = [line for line in mounts if line.split()[4] == '/'][-1]
    except (OSError, ValueError, IndexError):
        raise Refused('system') from None
    if (b'if [ ! -f /oem/.debug ]; then' not in reset or b'rm -rf /oem/overlay/*' not in reset
            or b'. ' + HOOK.encode() not in reader or ' - overlay ' not in root
            or 'upperdir=' + UPPER + ',' not in root):
        raise Refused('system')


def own_script():
    try:
        data = read_file(SCRIPT)[0]
        return not data or data.startswith(SCRIPT_MARK)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False


def set_hook(block):
    try:
        data = read_file(HOOK)[0]
    except FileNotFoundError:
        data = b''
    except (OSError, ValueError):
        raise Refused('conflict') from None
    wanted = HOOK_LINES.sub(b'', data)
    if block and wanted and not wanted.endswith(b'\n'):
        wanted += b'\n'
    wanted += block
    if wanted == data:
        return
    if wanted:
        write_file(HOOK, wanted, 0o644, (0, 0))
    else:
        os.unlink(HOOK)
        sync_folder(os.path.dirname(HOOK))


def foreign_changes():
    for folder, folders, names in os.walk(UPPER):
        relative = os.path.relpath(folder, UPPER)
        for name in names + [name for name in folders if os.path.islink(folder + '/' + name)]:
            path = name if relative == '.' else relative + '/' + name
            if '/' + path in (SCRIPT, ADDON) or FACTORY_CHANGES.match(path):
                continue
            try:
                if os.path.isfile('/' + path) and filecmp.cmp('/' + path, FACTORY + '/' + path, shallow=False):
                    continue
            except OSError:
                pass
            return True
    return False


def clean_folders():
    # An interrupted write leaves its temporary file behind.
    for folder in ('/etc', os.path.dirname(SCRIPT), os.path.dirname(HOOK), WIFI_SAVED[0]):
        for name in os.listdir(folder) if os.path.isdir(folder) else ():
            if re.fullmatch(r'\.snapphonic-[0-9a-f]{32}', name):
                os.unlink(folder + '/' + name)


def keep_after_restart():
    if persistent():
        return
    if not any(os.path.isfile(path) for path in ADVANCED):
        raise Refused('advanced')
    try:
        carry_networks()
    except FileNotFoundError:
        pass
    # Networks changed before the next boot are still written to printer_data/gui, so carry them once more.
    write_file(WIFI_CARRY, b'', 0o600)
    descriptor = os.open(MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    with os.fdopen(descriptor, 'wb') as file:
        file.write(MARKER_TEXT)
        file.flush()
        os.fsync(descriptor)
    sync_folder('/oem')


def install(source, persist):
    if not isinstance(source, bytes) or not source.startswith(SCRIPT_MARK):
        raise Refused('system')
    check_system()
    if not own_script():
        raise Refused('conflict')
    if persist and not persistent() and not any(os.path.isfile(path) for path in ADVANCED):
        raise Refused('advanced')
    clean_folders()
    write_file(SCRIPT, source, 0o755, (0, 0))
    set_hook(HOOK_BLOCK)
    if persist:
        keep_after_restart()
    subprocess.run([SCRIPT, 'start'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=40, check=False)
    return json.loads(read_file(RUN + '/status.json')[0])


def remove():
    if not own_script():
        raise Refused('conflict')
    clean_folders()
    set_hook(b'')
    shared = False
    if own_marker():
        shared = foreign_changes()
        if not shared:
            if os.path.exists(SESSION):
                try:
                    save_networks()
                except FileNotFoundError:
                    pass
            os.unlink(MARKER)
            sync_folder('/oem')
    if os.path.lexists(SCRIPT):
        os.unlink(SCRIPT)
        sync_folder(os.path.dirname(SCRIPT))
    for path in (WIFI_CARRY, SESSION):
        if os.path.lexists(path):
            os.unlink(path)
    if os.path.islink(ADDON) and os.readlink(ADDON) == PACKAGE:
        os.unlink(ADDON)
    shutil.rmtree(RUN, ignore_errors=True)
    return {'shared': shared}


def main():
    os.umask(0o022)
    syslog.openlog('snapphonic')
    action = sys.argv[1] if len(sys.argv) > 1 else ''
    if action in ('start', 'restart'):
        start()
        return
    if action == 'stop':
        stop()
        return
    if action not in ('check', 'install', 'remove'):
        print('Usage: S59snapphonic start|stop', file=sys.stderr)
        sys.exit(1)
    result = {'ok': True}
    try:
        if os.geteuid() != 0:
            raise Refused('root')
        if action == 'check':
            check_system()
            if not own_script():
                raise Refused('conflict')
        elif action == 'install':
            result['addon'] = install(globals().get('SOURCE'), sys.argv[2:] == ['persistent'])
        else:
            result.update(remove())
        result.update(persistent=persistent(), advanced=any(os.path.isfile(path) for path in ADVANCED))
    except Refused as error:
        result = {'ok': False, 'code': 'boot.' + str(error)}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result = {'ok': False, 'code': 'boot.failed', 'message': str(error)[:200]}
    print(json.dumps(result), flush=True)
    sys.exit(0 if result['ok'] else 1)


if __name__ == '__main__':
    main()
