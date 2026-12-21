import hashlib
import json
import os
import shutil
import sys
import urllib.request
from pathlib import Path

root = Path('/userdata')
shaper = Path('/home/lava/klipper/klippy/extras/input_shaper.py')
config = Path('/home/lava/printer_data/config/printer.cfg')
os_release = Path('/etc/os-release')
checks = {
    'python': '.'.join(map(str, sys.version_info[:3])),
    'os': next((line.split('=', 1)[1].strip('"') for line in os_release.read_text().splitlines() if line.startswith('ID=')), None) if os_release.exists() else None,
    'userdata_present': root.is_dir(),
    'userdata_writable': root.is_dir() and os.access(root, os.W_OK),
    'userdata_free_bytes': shutil.disk_usage(root).free if root.is_dir() else 0,
    'klipper_config_present': config.is_file(),
    'input_shaper_module_present': shaper.is_file(),
    'input_shaper_sha256': hashlib.sha256(shaper.read_bytes()).hexdigest() if shaper.is_file() else None,
    'moonraker_available': False,
    'printer_state': None,
    'xyz_homed': False,
    'job_state': None,
    'klipper_ready': False,
    'can_install_motion_adapter': False,
}
try:
    address = 'http://127.0.0.1:7125/printer/objects/query?webhooks&toolhead&print_stats&virtual_sdcard&pause_resume'
    with urllib.request.urlopen(address, timeout=3) as response:
        status = json.load(response)['result']['status']
    checks['moonraker_available'] = True
    checks['printer_state'] = status['webhooks']['state']
    checks['xyz_homed'] = status['toolhead']['homed_axes'] == 'xyz'
    checks['job_state'] = status['print_stats']['state']
    checks['klipper_ready'] = status['webhooks']['state'] == 'ready'
except (OSError, ValueError, KeyError) as error:
    checks['moonraker_error'] = str(error)
checks['can_install_ui'] = checks['userdata_present'] and checks['userdata_free_bytes'] > 20_000_000 and sys.version_info >= (3, 11)
checks['adapter_reason'] = 'Adapter ruchu nie jest jeszcze wydany ani zweryfikowany dla tego wariantu Klippera'
checks['read_only'] = True
print(json.dumps(checks, ensure_ascii=False, indent=2))
