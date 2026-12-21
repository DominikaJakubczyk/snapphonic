import math

COMBINATIONS_ENABLED = False
PAIRS = (('A', 'Z'), ('B', 'Z'), ('A', 'B'))
NOTE = ('Sums of separately recorded motors are mathematical bounds only. Phase, room and mechanical coupling were not '
        'measured. Physical combined motion requires a separately validated planner, dedicated measurements and user approval.')


def power(level):
    return 10 ** (level / 10)


def amplitude(level):
    return 10 ** (level / 20)


def incoherent_sum(levels):
    levels = [level for level in levels if level is not None]
    return 10 * math.log10(sum(power(level) for level in levels)) if levels else None


def coherent_bounds(levels):
    amplitudes = [amplitude(level) for level in levels if level is not None]
    if not amplitudes:
        return None, None
    upper = sum(amplitudes)
    lower = max(0., 2 * max(amplitudes) - upper)
    return (20 * math.log10(lower) if lower > 1e-6 else None, 20 * math.log10(upper))


def estimate(model, pair, note):
    entries = []
    for motor in pair:
        if not model.playable(motor, note):
            return {'available': False, 'reason': 'Both motors must be calibrated for this note'}
        entries.append(model.predict(motor, note, model.entries[motor, note]['max_level']))
    weighted = [entry['weighted'] for entry in entries]
    lower, upper = coherent_bounds(weighted)
    return {'available': True, 'enabled': COMBINATIONS_ENABLED, 'independent_db': incoherent_sum(weighted),
            'in_phase_bound_db': upper, 'opposite_phase_bound_db': lower,
            'note': 'estimate only, assuming separate recordings'}


def describe(model=None, notes=()):
    result = {'enabled': COMBINATIONS_ENABLED, 'statement': NOTE,
              'reference': {'equal_independent_db': round(incoherent_sum([0., 0.]), 2),
                            'equal_coherent_db': round(coherent_bounds([0., 0.])[1], 2)}}
    if model is not None:
        result['pairs'] = {'+'.join(pair): {str(note): estimate(model, pair, note) for note in notes} for pair in PAIRS}
    return result
