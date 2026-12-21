import argparse
import json
from pathlib import Path

from .engine import plan
from .midi import read_midi


parser = argparse.ArgumentParser(description='Prepare a Snapphonic plan without moving a printer')
parser.add_argument('song', type=Path)
parser.add_argument('--transpose', default='auto')
parser.add_argument('--track', type=int)
parser.add_argument('--polyphony', choices=('reject','highest','lowest'), default='reject')
parser.add_argument('--sustain', choices=('apply','ignore'), default='ignore')
parser.add_argument('--max-notes', type=int, default=0)
parser.add_argument('--sound', choices=('equal','strong'), default='equal')
parser.add_argument('--volume', type=int)
args = parser.parse_args()

try:
    melody = (read_midi(args.song, args.track, args.polyphony, args.sustain) if args.song.suffix.lower() in ('.mid','.midi')
              else json.loads(args.song.read_text()))
    if args.max_notes:
        if args.max_notes < 1:
            raise ValueError('max-notes must be positive')
        original_count = len(melody['notes'])
        melody['notes'] = melody['notes'][:args.max_notes]
        if len(melody['notes']) < original_count:
            melody['endBeat'] = max(n['startBeat'] + n['durationBeats'] for n in melody['notes'])
    if args.volume is not None:
        melody['volume'] = args.volume
    result = plan(melody, args.transpose, args.sound)
except (ValueError, OSError, KeyError, IndexError) as error:
    parser.error(str(error))
print(json.dumps({
    'transpose': result['transpose'],
    'mode': result['mode'],
    'volume': result['volume'],
    'target': result['target'],
    'duration_s': round(result['seconds'], 3),
    'events': [({'rest_s': round(item['rest'], 4)} if 'rest' in item else {
        'note': item['note'], 'motor': item['profile']['motor'],
        'level': item['profile']['level'], 'zlevel': item['profile']['zlevel'],
        'phase': item['profile']['phase'], 'duration_s': round(item['seconds'], 4),
        'register': item['profile'].get('register', 'factory'), 'steps': item['profile'].get('steps'),
        'predicted_level_db': item['predicted_level_db'],
        'achieved_volume': item['achieved_volume']}) for item in result['events']],
}, ensure_ascii=False, indent=2))
