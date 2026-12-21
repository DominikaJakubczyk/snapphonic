import json
import os
import re
import sys
import tomllib
from pathlib import Path


root = Path(__file__).resolve().parents[1]
tag = os.environ.get('GITHUB_REF_NAME', '')
if not re.fullmatch(r'v1\.(0|[1-9]\d*)\.(0|[1-9]\d*)', tag):
    sys.exit('Only stable V1 tags v1.x.y are permitted')
version = tag[1:]
tauri = json.loads((root / 'native/src-tauri/tauri.conf.json').read_text(encoding='utf-8'))
cargo = tomllib.loads((root / 'native/src-tauri/Cargo.toml').read_text(encoding='utf-8'))
npm = json.loads((root / 'native/package.json').read_text(encoding='utf-8'))
npm_lock = json.loads((root / 'native/package-lock.json').read_text(encoding='utf-8'))
printer = json.loads((root / 'printer/version.json').read_text(encoding='utf-8'))
if any(item != version for item in (tauri['version'], cargo['package']['version'], npm['version'], npm_lock['version'], npm_lock['packages']['']['version'])):
    sys.exit('App versions must match the release tag')
major, minor, patch = map(int, version.split('.'))
if minor >= 1000 or patch >= 1000 or major >= 2000:
    sys.exit('Android versionCode range exceeded')
code = major * 1_000_000 + minor * 1000 + patch
if tauri['bundle']['android']['versionCode'] != code:
    sys.exit('Android versionCode does not match semantic version')
if not re.fullmatch(r'1\.(0|[1-9]\d*)\.(0|[1-9]\d*)', printer['version']):
    sys.exit('Invalid printer version')
if printer['api_version'] != 1 or tauri['identifier'] != 'app.snapphonic.studio':
    sys.exit('Unexpected package identity or printer API')
print('Preflight OK:', tag, 'printer:', printer['version'])
