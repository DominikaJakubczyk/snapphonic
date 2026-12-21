import hashlib
import json
import math
from pathlib import Path


REFERENCE_FILE = Path(__file__).with_name('loudness_reference.json')


class LoudnessReference:
    def __init__(self, data, digest):
        if (not isinstance(data, dict) or data.get('format') != 'snapphonic-ear-loudness-reference'
                or data.get('version') != 1 or not isinstance(data.get('name'), str)
                or not isinstance(data.get('notes'), dict) or set(data['notes']) != {str(n) for n in range(28, 91)}):
            raise ValueError('Invalid built-in loudness reference')
        self.name = data['name']
        self.version = data['version']
        self.digest = digest
        self.notes = {}
        for note, record in data['notes'].items():
            if (not isinstance(record, dict) or not record or len(record) > 3
                    or any(motor not in ('A', 'B', 'Z') or motor == 'Z' and int(note) > 65
                           for motor in record)):
                raise ValueError('Invalid motor selection in loudness reference')
            ratios = []
            for motor, levels in record.items():
                if (not isinstance(levels, list) or len(levels) != 2
                        or any(type(value) not in (int, float) or not math.isfinite(value) for value in levels)):
                    raise ValueError('Invalid loudness reference level')
                low, high = levels
                if motor == 'Z':
                    if not .001 <= low <= high <= 1:
                        raise ValueError('Invalid Z loudness reference level')
                elif (type(low) is not int or type(high) is not int or not 1 <= low <= high <= 18):
                    raise ValueError('Invalid XY loudness reference level')
                ratios.append(low / high)
            self.notes[int(note)] = ratios

    @classmethod
    def load(cls, path=REFERENCE_FILE):
        path = Path(path)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 30000:
            raise ValueError('Built-in loudness reference is missing')
        raw = path.read_bytes()
        return cls(json.loads(raw), hashlib.sha256(raw).hexdigest())

    def ratio(self, note, volume):
        if not 0 <= volume <= 100:
            raise ValueError('Invalid volume')
        ratios = self.notes.get(note)
        if ratios is None:
            return volume / 100
        factor = volume / 100
        return math.prod(low + (1 - low) * factor for low in ratios) ** (1 / len(ratios))

    def shift_db(self, note, volume):
        return 20 * math.log10(max(self.ratio(note, volume), 1e-8))

    def identity(self):
        return {'name': self.name, 'version': self.version, 'sha256': self.digest,
                'measured_db': False, 'method': 'ear-tuned per-motor MIN/MAX amplitude ratios'}
