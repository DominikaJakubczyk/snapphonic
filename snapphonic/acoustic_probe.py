import argparse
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


PILOT_NOTES = (28, 31, 34, 37, 40, 43, 46, 49)
PILOT_MOTORS = ('A', 'Z')


def inputs():
    result = []
    path = Path('/proc/asound/pcm')
    if not path.is_file():
        return result
    for line in path.read_text(errors='replace').splitlines():
        match = re.match(r'\s*(\d{2})-(\d{2}):\s*(.*?)\s*:\s*.*capture\s+(\d+)', line)
        if match:
            card, device, label, count = match.groups()
            result.append({'device': f'plughw:{int(card)},{int(device)}',
                           'name': label.strip()[:120], 'channels': int(count)})
    return result


def availability():
    devices = inputs()
    return {'available': bool(devices) and bool(shutil.which('arecord')),
            'capture_tool': shutil.which('arecord') is not None, 'devices': devices}


def capture(device, path, seconds=2):
    if device not in {item['device'] for item in inputs()}:
        raise ValueError('Selected microphone is not a detected ALSA capture device')
    if not shutil.which('arecord') or type(seconds) is not int or not 1 <= seconds <= 8:
        raise ValueError('Audio capture is unavailable or the duration is invalid')
    path = Path(path)
    if path.exists() or path.is_symlink():
        raise ValueError('Audio capture output already exists')
    try:
        process = subprocess.run(
            ['arecord', '-q', '-D', device, '-f', 'S16_LE', '-r', '48000', '-c', '1',
             '-t', 'wav', '-d', str(seconds), str(path)],
            capture_output=True, timeout=seconds + 6, check=False)
    except subprocess.TimeoutExpired as error:
        path.unlink(missing_ok=True)
        raise RuntimeError('Microphone capture timed out') from error
    if process.returncode or not path.is_file() or path.stat().st_size < 16000:
        path.unlink(missing_ok=True)
        raise RuntimeError(('Cannot capture microphone: ' + process.stderr.decode(errors='replace'))[:300])
    return path


def _samples(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4_000_000:
        raise ValueError('Invalid or excessively large audio sample')
    with wave.open(str(path), 'rb') as wav:
        if (wav.getcomptype() != 'NONE' or wav.getsampwidth() != 2 or wav.getnchannels() not in (1, 2)
                or not 16000 <= wav.getframerate() <= 96000 or
                not 16000 <= wav.getnframes() <= 96000 * 8):
            raise ValueError('Expected 16-bit mono/stereo PCM WAV, up to 8 seconds')
        rate, channels = wav.getframerate(), wav.getnchannels()
        samples = array.array('h', wav.readframes(wav.getnframes()))
    if sys.byteorder != 'little':
        samples.byteswap()
    if channels == 2:
        left = samples[::2]
        right = samples[1::2]
        samples = left if sum(value * value for value in left) >= sum(value * value for value in right) else right
    return rate, samples


def _dbfs(value):
    return round(20 * math.log10(max(value, 1e-12)), 2)


def _tone_rms(samples, rate, frequency):
    length = len(samples)
    if length < 2000:
        raise ValueError('Audio segment is too short')
    real = imag = total = 0.
    step = 2 * math.pi * frequency / rate
    for index, value in enumerate(samples):
        weight = .5 - .5 * math.cos(2 * math.pi * index / (length - 1))
        phase = step * index
        real += value * weight * math.cos(phase)
        imag += value * weight * math.sin(phase)
        total += weight
    return math.hypot(real, imag) * math.sqrt(2) / (32768 * total)


def analyze(path, frequency=None, background=None, vibration=None):
    rate, samples = _samples(path)
    peak = max(abs(value) for value in samples)
    rms = math.sqrt(sum(value * value for value in samples) / len(samples)) / 32768
    result = {'sample_rate': rate, 'seconds': round(len(samples) / rate, 3),
              'level_dbfs': _dbfs(rms), 'peak_dbfs': _dbfs(peak / 32768),
              'clipped': peak >= 32760, 'units': 'dBFS, not dB SPL'}
    if frequency is None:
        return result
    if not math.isfinite(frequency) or not 40 <= frequency <= 350:
        raise ValueError('Frequency must be between 40 and 350 Hz')
    span = min(int(rate * .55), len(samples))
    step = max(1, int(rate * .12))
    levels = [_tone_rms(samples[i:i+span], rate, frequency)
              for i in range(0, len(samples) - span + 1, step)]
    if not levels:
        raise ValueError('No complete tonal analysis window')
    signal = max(levels)
    result.update(frequency_hz=round(frequency, 2), tone_dbfs=_dbfs(signal))
    if background is not None:
        bg_rate, noise = _samples(background)
        if bg_rate != rate:
            raise ValueError('Background and tone must have the same sample rate')
        noise_span = min(span, len(noise))
        noise_level = max(_tone_rms(noise[i:i+noise_span], rate, frequency)
                          for i in range(0, len(noise) - noise_span + 1, step))
        result['background_dbfs'] = _dbfs(noise_level)
        result['margin_db'] = round(20 * math.log10(max(signal, 1e-12) / max(noise_level, 1e-12)), 2)
        result['reliable'] = not result['clipped'] and result['margin_db'] >= 10
    if vibration is not None:
        value = float(vibration)
        if not math.isfinite(value) or value <= 0:
            raise ValueError('Vibration RMS must be positive')
        result['vibration_rms_mm_s2'] = value
        result['relative_transfer_db'] = round(result['tone_dbfs'] - 20 * math.log10(value), 2)
    return result


def main():
    parser = argparse.ArgumentParser(description='Read-only ALSA probe and acoustic WAV analysis')
    parser.add_argument('action', choices=('detect', 'record-silence', 'analyze', 'plan'))
    parser.add_argument('--device')
    parser.add_argument('--file')
    parser.add_argument('--background')
    parser.add_argument('--frequency', type=float)
    parser.add_argument('--vibration', type=float)
    args = parser.parse_args()
    if args.action == 'detect':
        result = availability()
    elif args.action == 'plan':
        result = {'motors': PILOT_MOTORS, 'notes': PILOT_NOTES,
                  'frequencies_hz': [round(440 * 2 ** ((note - 69) / 12), 2) for note in PILOT_NOTES],
                  'planned_comparisons': len(PILOT_MOTORS) * len(PILOT_NOTES),
                  'motion_enabled': False}
    elif args.action == 'record-silence':
        if not args.device or not args.file:
            parser.error('Recording requires --device and --file')
        capture(args.device, args.file)
        result = analyze(args.file)
    else:
        if not args.file:
            parser.error('Analysis requires --file')
        result = analyze(args.file, args.frequency, args.background, args.vibration)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
