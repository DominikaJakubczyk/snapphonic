import re
import sys
from pathlib import Path

if sys.argv[1:] not in ([], ['--debug'], ['--release']):
    sys.exit('Usage: android_signing.py [--debug|--release]')
release = sys.argv[1:] == ['--release']

path = Path('native/src-tauri/gen/android/app/build.gradle.kts')
source = path.read_text(encoding='utf-8')
if 'signingConfigs.getByName("release")' in source or 'create("release")' in source:
    sys.exit('Release signing already configured; manual review required')
marker = re.search(r'(?m)^\s*buildTypes\s*\{', source)
if not marker or 'android {' not in source:
    sys.exit('Unsupported generated Gradle layout')
block = re.search(r'(?:getByName\("release"\)|release)\s*\{', source[marker.end():])
if not block:
    sys.exit('Could not locate release build configuration')
start = marker.end() + block.end()
depth = 1
end = start
while end < len(source) and depth:
    if source[end] == '{':
        depth += 1
    elif source[end] == '}':
        depth -= 1
    end += 1
if depth:
    sys.exit('Unterminated release build configuration')
body = source[start:end-1]
body = re.sub(r'(?m)^\s*signingConfig\s*=\s*[^\n]*', '', body)
signing = 'release' if release else 'debug'
source = source[:start] + body + '\n            signingConfig = signingConfigs.getByName("' + signing + '")\n        ' + source[end-1:]
if release:
    marker = re.search(r'(?m)^\s*buildTypes\s*\{', source)
    source = source[:marker.start()] + """
        signingConfigs {
            create("release") {
                keyAlias = System.getenv("SNAPPHONIC_ANDROID_KEY_ALIAS")
                keyPassword = System.getenv("SNAPPHONIC_ANDROID_KEY_PASSWORD")
                storeFile = file(System.getenv("SNAPPHONIC_ANDROID_KEYSTORE_PATH"))
                storePassword = System.getenv("SNAPPHONIC_ANDROID_STORE_PASSWORD")
            }
        }

""" + source[marker.start():]
path.write_text(source, encoding='utf-8')
