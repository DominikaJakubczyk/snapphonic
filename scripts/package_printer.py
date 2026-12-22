import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
VERSION = json.loads((ROOT / 'printer/version.json').read_text(encoding='utf-8'))['version']
SOURCE = (ROOT / 'native/src-tauri/src/ssh_install.rs').read_text(encoding='utf-8')
FILES = re.findall(r'\("([^"]+)",\s*include_bytes!\("../../../([^"]+)"\)\)', SOURCE)
REQUIRED = {
    'snapphonic/__init__.py', 'snapphonic/serve.py', 'snapphonic/library.py',
    'snapphonic/calibration_status.py', 'snapphonic/session.py', 'snapphonic/engine.py', 'snapphonic/profile_builder.py', 'snapphonic/spectrum.py', 'snapphonic/acoustic_probe.py', 'snapphonic/acoustic.py', 'snapphonic/combination.py', 'snapphonic/acoustic_reference.json', 'snapphonic/loudness_reference.json', 'snapphonic/loudness.py', 'snapphonic/manual_map.py', 'snapphonic/tuner.py', 'snapphonic/playback.py', 'snapphonic/klipper_loader.py', 'snapphonic/klipper_shaper.py', 'snapphonic/version.json',
    'prototype/__init__.py', 'prototype/waveform.py', 'tools/manual_keyboard.py', 'tools/manual_keyboard.html',
    'studio/index.html', 'studio/app.js', 'studio/locales/bundle.js',
    'studio/acoustic-reference.js', 'studio/acoustic-strings.js', 'studio/acoustic-model.js', 'studio/acoustic-ui.js', 'studio/acoustic.css',
    'studio/assets/app-icon.png',
}
if (not FILES or len(FILES) > 180 or len(FILES) != len(set(name for name, _ in FILES))
        or not REQUIRED <= {name for name, _ in FILES}
        or any(name.startswith('measurements/') for name, _ in FILES)):
    sys.exit('Invalid printer package file list or bundled historical calibration')
output = ROOT / 'dist' / f'snapphonic-u1-{VERSION}.zip'
output.parent.mkdir(exist_ok=True)
total_size = 0
with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
    for name, source in FILES:
        path = ROOT / source
        if path.is_symlink() or not path.is_file() or '..' in Path(name).parts:
            sys.exit(f'Unsafe printer package file: {name}')
        payload = path.read_bytes()
        total_size += len(payload)
        if len(payload) > 2_000_000 or total_size > 8_000_000:
            sys.exit('Printer package exceeds unpacked size limits')
        if not name.isascii() or '\\' in name or not (name.startswith('studio/') or name.startswith('snapphonic/') or name.startswith('prototype/') or name.startswith('tools/')):
            sys.exit('Invalid printer package path')
        entry = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
        entry.compress_type = zipfile.ZIP_DEFLATED
        entry.external_attr = 0o100644 << 16
        archive.writestr(entry, payload, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
if output.stat().st_size > 8_000_000:
    output.unlink()
    sys.exit('Printer package exceeds installer limit')
print(f'{output.name} {hashlib.sha256(output.read_bytes()).hexdigest()}')
