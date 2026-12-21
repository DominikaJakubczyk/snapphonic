from pathlib import Path
import json

root = Path(__file__).resolve().parents[1] / 'studio' / 'locales'
catalogs = {lang: json.loads((root / f'{lang}.json').read_text(encoding='utf-8')) for lang in ('pl', 'en')}
if catalogs['pl'].keys() != catalogs['en'].keys():
    raise SystemExit('Locale dictionaries have different keys')
(root / 'bundle.js').write_text('window.SNAPPHONIC_STRINGS=' + json.dumps(catalogs, ensure_ascii=False, separators=(',', ':')) + ';\n', encoding='utf-8')
