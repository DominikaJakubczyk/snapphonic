import array
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path


def sources():
    cards = {}
    text = Path('/proc/asound/cards')
    if text.is_file():
        for row in text.read_text(errors='replace').splitlines():
            match = re.match(r'\s*(\d+)\s+\[([^\]]+)\]:\s*(.+)', row)
            if match:
                cards[int(match[1])] = match[2].strip() + ' - ' + match[3].strip()
    pcm = Path('/proc/asound/pcm')
    found = []
    if pcm.is_file():
        for row in pcm.read_text(errors='replace').splitlines():
            match = re.match(r'\s*(\d+)-(\d+):.*:\s*.*capture\s+\d+\s*$', row)
            if not match:
                continue
            card, device = map(int, match.groups())
            name = cards.get(card, '')
            if re.search(r'\bC920\b', name, re.I):
                found.append({'name': name, 'device': f'plughw:{card},{device}'})
    return found


def analyze(filename):
    with wave.open(str(filename), 'rb') as capture:
        channels = capture.getnchannels()
        if capture.getsampwidth() != 2 or channels not in (1, 2):
            raise ValueError('Unsupported microphone PCM format')
        frames = capture.getnframes()
        rate = capture.getframerate()
        data = array.array('h', capture.readframes(frames))
    if sys.byteorder != 'little':
        data.byteswap()
    if channels == 2:
        left, right = data[::2], data[1::2]
        data = left if sum(value * value for value in left) >= sum(value * value for value in right) else right
    if not data:
        raise ValueError('Empty microphone capture')
    rms = math.sqrt(sum(value * value for value in data) / len(data)) / 32768
    peak = max(abs(value) for value in data) / 32768
    return {'level_dbfs': round(20 * math.log10(max(rms, 1e-12)), 2),
            'peak_dbfs': round(20 * math.log10(max(peak, 1e-12)), 2),
            'sample_rate': rate, 'seconds': round(len(data) / rate, 3),
            'clipped': sum(abs(value) >= 32760 for value in data) > 0,
            'units': 'dBFS'}


def main():
    device_list = sources()
    result = {'devices': device_list, 'capture_tool': shutil.which('arecord') is not None,
              'location': 'local'}
    if len(sys.argv) > 1 and sys.argv[1] == 'record':
        if len(device_list) != 1 or not result['capture_tool']:
            raise RuntimeError('Exactly one connected C920 microphone and arecord are required')
        with tempfile.TemporaryDirectory(prefix='snapphonic-local-mic-') as directory:
            path = Path(directory) / 'sample.wav'
            command = ['arecord', '-q', '-D', device_list[0]['device'], '-f', 'S16_LE',
                       '-r', '32000', '-c', '2', '-t', 'wav', '-d', '2', str(path)]
            try:
                capture = subprocess.run(command, capture_output=True, timeout=9, check=False)
            except subprocess.TimeoutExpired as error:
                raise RuntimeError('C920 audio capture timed out') from error
            if capture.returncode or not path.is_file() or path.stat().st_size < 16000:
                raise RuntimeError(('C920 capture failed: ' + capture.stderr.decode(errors='replace'))[:350])
            result['sample'] = analyze(path)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
