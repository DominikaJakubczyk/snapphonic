from pathlib import Path
import re

path = Path('native/src-tauri/gen/android/app/src/main/AndroidManifest.xml')
source = path.read_text()
manifest = re.search(r'<manifest\b[^>]*>', source)
application = re.search(r'<application\b[^>]*>', source)
if not manifest or not application:
    raise SystemExit('Unexpected Android manifest layout')
if 'android.permission.INTERNET' not in source:
    source = source[:manifest.end()] + '\n    <uses-permission android:name="android.permission.INTERNET"/>' + source[manifest.end():]
application = re.search(r'<application\b[^>]*>', source)
attribute = re.search(r'android:usesCleartextTraffic\s*=\s*(["\']).*?\1', application.group())
if attribute:
    source = source[:application.start() + attribute.start()] + 'android:usesCleartextTraffic="true"' + source[application.start() + attribute.end():]
else:
    source = source[:application.end()-1] + ' android:usesCleartextTraffic="true"' + source[application.end()-1:]
path.write_text(source, encoding='utf-8')
