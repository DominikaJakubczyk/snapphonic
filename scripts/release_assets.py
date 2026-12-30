import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / 'dist/release'
TARGETS = {
    'windows-x64': ('nsis/*.exe',),
    'linux-x64': ('appimage/*.AppImage', 'deb/*.deb'),
    'macos-arm64': ('dmg/*.dmg',),
    'macos-x64': ('dmg/*.dmg',),
}
NAMES = {
    'windows-x64': ('snapphonic-windows-x64.exe',),
    'linux-x64': ('snapphonic-linux-x64.AppImage', 'snapphonic-linux-x64.deb'),
    'macos-arm64': ('snapphonic-macos-arm64.dmg',),
    'macos-x64': ('snapphonic-macos-x64.dmg',),
    'android-arm64': ('snapphonic-android-arm64.apk',),
}


def verify_dmg(image, target):
    arch = 'arm64' if target == 'macos-arm64' else 'x86_64'
    subprocess.run(['hdiutil', 'verify', image], check=True)
    with tempfile.TemporaryDirectory() as mount:
        subprocess.run(['hdiutil', 'attach', '-readonly', '-nobrowse', '-mountpoint', mount, image], check=True)
        try:
            app = Path(mount) / 'Snapphonic Studio.app'
            subprocess.run(['codesign', '--verify', '--deep', '--strict', app], check=True)
            binary = app / 'Contents/MacOS/snapphonic-native'
            actual = subprocess.check_output(['lipo', '-archs', binary], text=True).strip()
            if actual != arch:
                sys.exit(f'Expected {arch} in {image.name}, got {actual}')
        finally:
            subprocess.run(['hdiutil', 'detach', mount], check=True)


def verify_installer(folder):
    names = [folder / name for name in ('snapphonic-native', 'snapphonic-native.exe') if (folder / name).is_file()]
    if len(names) != 1:
        sys.exit(f'Expected one program in {folder}; got {len(names)}')
    program = names[0].read_bytes()
    for name in ('boot.py', 'remote.py'):
        script = (ROOT / 'installer' / name).read_bytes()
        if b'\r' in script or script not in program:
            sys.exit(f'Damaged installer/{name} in {names[0].name}')


def collect(target):
    if target == 'android-arm64':
        root = ROOT / 'native/src-tauri/gen/android/app/build/outputs/apk'
        matches = [file for file in root.rglob('*.apk')
                   if 'release' in file.parts and 'unsigned' not in file.name.lower()]
        if len(matches) != 1:
            sys.exit('Exactly one signed Android release APK is required')
        sources = matches
    else:
        if target not in TARGETS:
            sys.exit('Unknown target')
        rust = {
            'windows-x64': 'x86_64-pc-windows-msvc',
            'linux-x64': 'x86_64-unknown-linux-gnu',
            'macos-arm64': 'aarch64-apple-darwin',
            'macos-x64': 'x86_64-apple-darwin',
        }[target]
        root = ROOT / 'native/src-tauri/target' / rust / 'release/bundle'
        verify_installer(root.parent)
        sources = []
        for pattern in TARGETS[target]:
            matches = list(root.glob(pattern))
            if len(matches) != 1:
                sys.exit(f'Expected one {pattern}; got {len(matches)}')
            sources.append(matches[0])
    STAGING.mkdir(parents=True, exist_ok=True)
    for source, name in zip(sources, NAMES[target]):
        if not source.is_file() or not source.stat().st_size:
            sys.exit(f'Empty release asset: {name}')
        output = STAGING / name
        shutil.copyfile(source, output)
        if output.suffix == '.dmg':
            verify_dmg(output, target)


def upload():
    files = sorted(path for path in STAGING.iterdir() if path.is_file())
    if not files:
        sys.exit('No assets to upload')
    tag = os.environ.get('SNAPPHONIC_RELEASE_TAG') or os.environ['GITHUB_REF_NAME']
    draft = subprocess.check_output(['gh', 'release', 'view', tag, '--json', 'isDraft', '--jq', '.isDraft'], text=True)
    if draft.strip() != 'true':
        sys.exit(f'{tag} is already published')
    subprocess.run(['gh', 'release', 'upload', tag, '--clobber', *map(str, files)], check=True)


def verify():
    printer = json.loads((ROOT / 'printer/version.json').read_text(encoding='utf-8'))
    version = printer['version']
    archive_name = f'snapphonic-u1-{version}.zip'
    required = {name for names in NAMES.values() for name in names} | {archive_name}
    actual = {path.name for path in STAGING.iterdir() if path.is_file()} - {'SHA256SUMS'}
    if actual != required:
        sys.exit(f'Missing: {sorted(required - actual)}; unexpected: {sorted(actual - required)}')
    with zipfile.ZipFile(STAGING / archive_name) as archive:
        package = json.loads(archive.read('snapphonic/version.json'))
        if package != printer or package.get('api_version') != 1:
            sys.exit('U1 package version mismatch')
        if any(name.startswith('measurements/') for name in archive.namelist()):
            sys.exit('U1 release contains a historical calibration profile')
    checksums = []
    for name in sorted(required):
        path = STAGING / name
        if not path.stat().st_size:
            sys.exit(f'Empty release asset: {name}')
        digest = hashlib.sha256()
        with path.open('rb') as file:
            for block in iter(lambda: file.read(1024 * 1024), b''):
                digest.update(block)
        checksums.append(f'{digest.hexdigest()}  {name}')
    (STAGING / 'SHA256SUMS').write_text('\n'.join(checksums) + '\n', encoding='ascii')


if __name__ == '__main__':
    action = sys.argv[1:]
    if len(action) == 2 and action[0] == 'collect':
        collect(action[1])
    elif action == ['upload']:
        upload()
    elif action == ['verify']:
        verify()
    else:
        sys.exit('Usage: release_assets.py collect <target> | upload | verify')
