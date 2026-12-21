from collections import defaultdict, deque
from itertools import groupby

import mido


def read_midi(path, track=None, monophony='reject', sustain='ignore'):
    file = mido.MidiFile(path)
    if file.type not in (0, 1) or file.ticks_per_beat <= 0:
        raise ValueError('Unsupported MIDI file type')
    beats_per_tick = 1 / file.ticks_per_beat
    tempos = {0: 500000}
    available = []
    for i, chunk in enumerate(file.tracks):
        tick = 0
        count = 0
        for message in chunk:
            tick += message.time
            if message.type == 'set_tempo' and message.tempo > 0:
                tempos[tick] = message.tempo
            if message.type == 'note_on' and message.velocity and message.channel != 9:
                count += 1
        if count:
            available.append((i, count))
    if not available:
        raise ValueError('MIDI file has no pitched notes')
    if track is None:
        if len(available) > 1:
            raise ValueError('Choose MIDI track: ' + ', '.join('%d (%d notes)' % p for p in available))
        track = available[0][0]
    if track not in dict(available):
        raise ValueError('Selected MIDI track has no pitched notes')
    if sustain not in ('apply', 'ignore'):
        raise ValueError('Invalid sustain handling')
    active = defaultdict(deque)
    held = defaultdict(list)
    pedal = [False] * 16
    notes = []
    tick = 0
    name = 'Zaimportowana melodia'
    volume = 100

    def record(pitch, begin, velocity, end):
        if end > begin:
            notes.append({'pitch': pitch, 'startBeat': begin * beats_per_tick,
                          'durationBeats': (end-begin) * beats_per_tick,
                          'velocity': max(.1, velocity / 127)})

    for message in file.tracks[track]:
        tick += message.time
        if message.type == 'track_name':
            name = message.name or name
        if not hasattr(message, 'channel') or message.channel == 9:
            continue
        if message.type == 'pitchwheel' and message.pitch:
            raise ValueError('MIDI uses Pitch Bend. Physical playback is not yet validated')
        if message.type == 'control_change' and message.control == 7 and message.channel == 0:
            volume = round(message.value / 127 * 100)
        if message.type == 'control_change' and message.control == 64 and sustain == 'apply':
            enabled = message.value >= 64
            if pedal[message.channel] and not enabled:
                for pitch, begin, velocity in held[message.channel]:
                    record(pitch, begin, velocity, tick)
                held[message.channel].clear()
            pedal[message.channel] = enabled
        if message.type == 'note_on' and message.velocity:
            active[(message.channel, message.note)].append((tick, message.velocity))
        elif message.type == 'note_off' or message.type == 'note_on' and not message.velocity:
            key = (message.channel, message.note)
            if active[key]:
                begin, velocity = active[key].popleft()
                if pedal[message.channel]:
                    held[message.channel].append((message.note, begin, velocity))
                else:
                    record(message.note, begin, velocity, tick)
    for (channel, pitch), events in active.items():
        for begin, velocity in events:
            record(pitch, begin, velocity, tick)
    for channel, events in held.items():
        for pitch, begin, velocity in events:
            record(pitch, begin, velocity, tick)
    notes.sort(key=lambda n: (n['startBeat'], n['pitch']))
    if not notes or len(notes) > 1024:
        raise ValueError('MIDI needs between 1 and 1024 pitched notes')
    if monophony not in ('reject', 'highest', 'lowest'):
        raise ValueError('Unknown monophony rule')
    if monophony != 'reject':
        events = []
        for i, note in enumerate(notes):
            events.extend(((note['startBeat'], 1, i),
                           (note['startBeat'] + note['durationBeats'], 0, i)))
        events.sort()
        sounding = set()
        segments = []
        previous = events[0][0]
        current = None
        for time, group in groupby(events, key=lambda item: item[0]):
            if current is not None and time > previous:
                original = notes[current]
                if (segments and segments[-1]['source'] == current
                        and abs(segments[-1]['startBeat']+segments[-1]['durationBeats']-previous) < 1e-6):
                    segments[-1]['durationBeats'] += time-previous
                else:
                    segments.append({'source': current, 'pitch': original['pitch'],
                                     'startBeat': previous, 'durationBeats': time-previous,
                                     'velocity': original['velocity']})
            for _, kind, i in group:
                if kind:
                    sounding.add(i)
                else:
                    sounding.discard(i)
            current = (max(sounding, key=lambda i: (notes[i]['pitch'], -notes[i]['startBeat'], -i)) if monophony == 'highest'
                       else min(sounding, key=lambda i: (notes[i]['pitch'], notes[i]['startBeat'], i))) if sounding else None
            previous = time
        if len(segments) > 1024:
            raise ValueError('Monophonic conversion exceeds 1024 notes')
        notes = [{k:v for k,v in s.items() if k != 'source'} for s in segments]
    tempo_map = [{'beat': tick * beats_per_tick, 'bpm': 60000000 / micros}
                 for tick, micros in sorted(tempos.items())]
    return {'format': 'snapphonic-song', 'version': 2,
            'title': name[:80], 'volume': volume, 'bpm': max(30, min(240, round(tempo_map[0]['bpm']))),
            'tempoMap': tempo_map, 'endBeat': max(tick * beats_per_tick, *(n['startBeat']+n['durationBeats'] for n in notes)),
            'notes': notes}
