import csv
import math
from pathlib import Path


NFFT = 8192
FACTORY_TOP_HZ = 350
TOP_HZ = 1100


def apparent(frequency, rate):
    """Where a tone shows up in a capture sampled at `rate` (LIS2DW ~1606 Hz: 1046.5 Hz appears at 559.5 Hz)."""
    folded = frequency % rate
    return min(folded, rate - folded)


def unfold(found, frequency, rate):
    """The real frequency behind a peak found at `found` while expecting `frequency`."""
    base = round(frequency / rate) * rate
    return base + found if frequency >= base else base - found


def _fft(samples):
    n = len(samples)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            samples[i], samples[j] = samples[j], samples[i]
    size = 2
    while size <= n:
        angle = -2 * math.pi / size
        factor = complex(math.cos(angle), math.sin(angle))
        for start in range(0, n, size):
            multiplier = 1 + 0j
            half = size // 2
            for i in range(start, start + half):
                top = samples[i]
                bottom = samples[i + half] * multiplier
                samples[i] = top + bottom
                samples[i + half] = top - bottom
                multiplier *= factor
        size *= 2
    return samples


def measure(path, frequency):
    if not 40 <= frequency <= TOP_HZ:
        raise ValueError('Tone outside LIS2DW calibration range')
    with Path(path).open(newline='', encoding='ascii') as file:
        rows = [tuple(float(value) for value in row) for row in csv.reader(line for line in file if not line.startswith('#'))]
    if not 200 <= len(rows) <= 20000 or any(len(row) != 4 or not all(math.isfinite(value) for value in row) for row in rows):
        raise ValueError('Invalid LIS2DW sample data')
    if any(b[0] <= a[0] for a, b in zip(rows, rows[1:])):
        raise ValueError('Non-monotonic LIS2DW timestamps')
    sampling_rate = (len(rows) - 1) / (rows[-1][0] - rows[0][0])
    if not 500 <= sampling_rate <= 5000:
        raise ValueError('Unexpected LIS2DW sample rate')
    values = rows[len(rows) // 4:3 * len(rows) // 4]
    if len(values) > NFFT:
        raise ValueError('LIS2DW data exceeds the analysis window')
    window = [.5 - .5 * math.cos(2 * math.pi * i / (len(values) - 1)) for i in range(len(values))]
    window_sum = sum(window)
    spectrum = [0.] * (NFFT // 2 + 1)
    for axis in (1, 2, 3):
        average = sum(value[axis] for value in values) / len(values)
        padded = [(value[axis] - average) * weight for value, weight in zip(values, window)]
        padded.extend([0.] * (NFFT - len(padded)))
        transform = _fft(padded)
        for index in range(len(spectrum)):
            spectrum[index] += abs(transform[index]) ** 2
    step = sampling_rate / NFFT
    # Factory notes are analysed exactly as before. Higher notes are read where they alias in the
    # LIS2DW band, without harmonics (those alias over each other and say nothing reliable).
    high = frequency > FACTORY_TOP_HZ
    target = apparent(frequency, sampling_rate) if high else frequency
    if high and not 20 <= target <= sampling_rate / 2 - 4:
        raise ValueError('Tone aliases onto the edge of the LIS2DW band')
    band = [i for i in range(len(spectrum)) if abs(i * step - target) < 3]
    if not band:
        raise ValueError('Fundamental frequency outside sensor spectrum')
    fundamental = max(band, key=spectrum.__getitem__)
    rms = math.sqrt(2 * spectrum[fundamental]) / window_sum
    peaks = range(max(1, math.ceil(20 / step)), min(len(spectrum), math.ceil(750 / step)))
    dominant = max(peaks, key=spectrum.__getitem__)
    harmonics = []
    for harmonic in range(2, 9):
        if high or harmonic * frequency + 8 >= 750:
            continue
        bins = [i for i in range(len(spectrum)) if abs(i * step - harmonic * frequency) < max(3, harmonic)]
        harmonics.append(math.sqrt(2 * max(spectrum[i] for i in bins)) / window_sum)
    result = {
        'rms': round(rms, 2), 'hz': round(fundamental * step, 3),
        'dominant_hz': round(dominant * step, 3),
        'fundamental_peak_ratio': round(spectrum[fundamental] / max(spectrum[dominant], 1e-9), 4),
        'thd': round(math.sqrt(sum(value * value for value in harmonics)) / max(rms, 1e-9), 4),
        'harmonics_rms': [round(value, 2) for value in harmonics],
        'samples': len(rows),
    }
    if high and abs(target - frequency) > 1e-9:
        result['apparent_hz'] = result['hz']
        result['hz'] = round(unfold(fundamental * step, frequency, sampling_rate), 3)
    return result


def read_capture(path):
    with Path(path).open(newline='', encoding='ascii') as file:
        rows = [tuple(float(value) for value in row) for row in csv.reader(line for line in file if not line.startswith('#'))]
    if not 200 <= len(rows) <= 20000 or any(len(row) != 4 or not all(math.isfinite(value) for value in row) for row in rows):
        raise ValueError('Invalid LIS2DW sample data')
    if any(b[0] <= a[0] for a, b in zip(rows, rows[1:])):
        raise ValueError('Non-monotonic LIS2DW timestamps')
    rate = (len(rows) - 1) / (rows[-1][0] - rows[0][0])
    if not 500 <= rate <= 5000:
        raise ValueError('Unexpected LIS2DW sample rate')
    return rows, rate


def _segment_values(envelope, rate, threshold):
    segments = []
    start = None
    for index, value in enumerate(envelope + [0.]):
        if value > threshold and start is None:
            start = index
        elif value <= threshold and start is not None:
            if (index - start) / rate >= .03:
                segments.append((start, index))
            start = None
    return segments


def _core(begin, end):
    trim = int((end - begin) * .2)
    return (begin + trim, end - trim) if end - trim - begin - trim >= 4 else (begin, end)


def measure_tone(path, frequency):
    # Demodulating at the real frequency equals demodulating at its alias at the sample instants,
    # so the same code measures high notes; tone_hz stays the real frequency.
    if not 40 <= frequency <= TOP_HZ:
        raise ValueError('Tone outside LIS2DW calibration range')
    rows, rate = read_capture(path)
    origin = rows[0][0]
    window = max(3, int(round(rate * max(.02, 2.5 / frequency))))
    half = window // 2
    count = len(rows)
    power = [0.] * count
    prefixes = []
    for axis in (1, 2, 3):
        average = sum(row[axis] for row in rows) / count
        real, imag = [0.] * (count + 1), [0.] * (count + 1)
        for index, row in enumerate(rows):
            phase = 2 * math.pi * frequency * (row[0] - origin)
            value = row[axis] - average
            real[index + 1] = real[index] + value * math.cos(phase)
            imag[index + 1] = imag[index] - value * math.sin(phase)
        prefixes.append((real, imag))
        for index in range(count):
            left, right = max(0, index - half), min(count, index + half + 1)
            size = right - left
            a, b = (real[right] - real[left]) / size, (imag[right] - imag[left]) / size
            power[index] += (a * a + b * b) * 2
    envelope = [math.sqrt(value) for value in power]
    ordered = sorted(envelope)
    peak = ordered[min(count - 1, int(count * .98))]
    floor = max(ordered[int(count * .2)], 1e-6)
    segments = _segment_values(envelope, rate, peak * .5)
    cores, shifts, weights = [], [], []
    for begin, end in segments:
        first, last = _core(begin, end)
        part = envelope[first:last]
        cores.append(math.sqrt(sum(value * value for value in part) / len(part)))
        middle = (first + last) // 2
        turn = complex(0)
        for real, imag in prefixes:
            early = complex(real[middle] - real[first], imag[middle] - imag[first])
            late = complex(real[last] - real[middle], imag[last] - imag[middle])
            turn += late * early.conjugate()
        begin_time = (rows[first][0] + rows[middle - 1][0]) / 2
        end_time = (rows[middle][0] + rows[last - 1][0]) / 2
        if abs(turn) > 0 and end_time > begin_time:
            shifts.append(math.atan2(turn.imag, turn.real) / (2 * math.pi * (end_time - begin_time)))
            weights.append(abs(turn))
    if not cores:
        raise ValueError('LIS2DW capture does not contain a tone burst')
    tone = math.sqrt(sum(value * value for value in cores) / len(cores))
    spread = (max(cores) - min(cores)) / max(sum(cores) / len(cores), 1e-9) if len(cores) > 1 else 0.
    shift = sum(value * weight for value, weight in zip(shifts, weights)) / sum(weights) if weights else 0.
    return {'tone_rms': round(tone, 2), 'tone_floor': round(floor, 3),
            'tone_snr_db': round(20 * math.log10(max(tone, 1e-9) / floor), 2),
            'tone_hz': round(frequency + shift, 3), 'tone_bursts': len(cores), 'tone_burst_spread': round(spread, 4)}
