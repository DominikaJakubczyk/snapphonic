import math

CENTER = (135., 160., 250.)
MUSIC_CENTER = (135., 160., 135.)

def waveform(p,duration,gap,center=CENTER,bend=None,vibrato_cents=0,vibrato_hz=5,attack=True,release=True):
    commands=[]
    gap=min(gap,duration*.15);base=p['hz'];level=p['level'];motor=p['motor'];zlevel=p['zlevel'];phase=p['phase'];last=None
    assert motor in ('A','B','Z','AB') and phase in (-1,1) and 0<level<=1 and 0<=zlevel<=1
    assert motor != 'AB' or zlevel==0
    assert 40<=base<=350 and duration>0 and 0<=vibrato_cents<=50 and 3<=vibrato_hz<=8
    bend=bend or ((0,0),(1,0))
    total=duration-gap;t=0.;cycles=0;point=0
    modulated=vibrato_cents>0 or any(abs(value)>1e-9 for _,value in bend)
    fixed=max(1,round(total*base)) if not modulated else None
    while cycles<fixed if fixed is not None else t<total:
        f=base
        if modulated:
            u=min(1.,t/total)
            while point+1<len(bend)-1 and bend[point+1][0]<u:point+=1
            x0,y0=bend[point];x1,y1=bend[point+1]
            curve=(u-x0)/(x1-x0)
            curve=curve*curve*(3-2*curve)
            semitones=y0+(y1-y0)*curve
            semitones+=vibrato_cents/100*math.sin(2*math.pi*vibrato_hz*t)
            f=base*2**(semitones/12)
            if not 40<=f<=350:raise ValueError('Modulated pitch outside validated motor frequency range')
            if cycles and t+.5/f>total:break
        edge=float('inf')
        if attack:edge=min(edge,t+1/f if modulated else (cycles+1)/f)
        if release:edge=min(edge,total-t if modulated else (fixed-cycles)/f)
        gain=.55 if edge<.012 else .82 if edge<.022 else 1.
        xy=(0 if motor=='Z' else min(75*f,18500)*level)*gain;z=500*(level if motor=='Z' else zlevel)*gain
        a=math.hypot(xy,z);dxy=xy/(32*f*f);dz=z/(32*f*f);speed=a/(4*f)
        if modulated and math.hypot(dxy,dz)>=.049:
            scale=.049/math.hypot(dxy,dz);a*=scale;dxy*=scale;dz*=scale;speed*=scale
        assert 0<a<=18500 and z<=500 and math.hypot(dxy,dz)<.05 and speed<30
        if a!=last:commands.append(f'SET_VELOCITY_LIMIT ACCEL={a:.7f} MINIMUM_CRUISE_RATIO=0');last=a
        for sign in (1,-1):
            if motor=='AB':
                x=sign*dxy if phase==1 else 0.
                y=sign*dxy if phase==-1 else 0.
                zz=0.
            else:
                x=sign*dxy/math.sqrt(2);y=x if motor=='A' else -x;zz=sign*phase*dz
            commands.extend((f'G1 X{center[0]+x:.8f} Y{center[1]+y:.8f} Z{center[2]+zz:.8f} F{speed*60:.7f}',f'G1 X{center[0]:g} Y{center[1]:g} Z{center[2]} F{speed*60:.7f}'))
        cycles+=1;t+=1/f
    return commands,(t if modulated else cycles/base),gap


SD = 40 / (200 * 64)
HIGH_FIRST = 66
HIGH_LAST = 95
HIGH_STEPS = {**dict.fromkeys(range(66, 72), 8), 72: 7, 73: 7, 74: 6, 75: 5, **dict.fromkeys(range(76, 85), 4), **dict.fromkeys(range(85, 96), 1)}
HIGH_MIN_STEPS = 2
HIGH_MAX_ACCEL = 320000.
HIGH_ACCEL_TOLERANCE = .01
MANUAL_MAX_STEPS = 18


def manual_step_cap(frequency):
    step = SD / math.sqrt(2)
    return max(1, min(MANUAL_MAX_STEPS, int(HIGH_MAX_ACCEL / (32 * frequency * frequency * step)),
                      int(78 / (8 * frequency * step))))


def note_hz(note):
    return 440 * 2 ** ((note - 69) / 12)


def high_cap(frequency):
    note = math.ceil(69 + 12 * math.log2(frequency / 440) - 1e-6)
    return HIGH_STEPS[min(max(note, HIGH_FIRST), HIGH_LAST)]


def high_waveform(p, duration, gap, center=CENTER, bend=None, vibrato_cents=0, vibrato_hz=5,
                  attack=True, release=True):
    """High register (notes 66-95, up to 2000 Hz for manual audition): fixed whole-microstep swings.

    The factory waveform caps acceleration at 18.5 m/s2, so above ~300 Hz its swing drops under one
    microstep and Klipper's step compression removes it. Here the swing is set in microsteps and the
    acceleration follows from it (a = 32 f^2 L). Two G1 per cycle, each from one reversal to the next,
    so the stream may be split between any two lines. HIGH_STEPS keeps the MCU serial load below
    ~60 kB/s (measured on the U1 at 921600 baud).
    """
    commands = []
    gap = min(gap, duration * .15)
    base, motor, phase, steps = p['hz'], p['motor'], p['phase'], p['steps']
    assert motor in ('A', 'B') and phase in (-1, 1) and p.get('zlevel', 0) == 0
    manual = p.get('manual_steps') is True
    assert isinstance(steps, int) and (1 <= steps <= manual_step_cap(base) if manual else
                                       (1 if base > note_hz(84) else HIGH_MIN_STEPS) <= steps <= max(HIGH_STEPS.values()))
    top = 2000 * (1 + 1e-9)
    assert (note_hz(28) if manual else note_hz(HIGH_FIRST)) * (1 - 1e-9) <= base <= top and duration > 0
    assert 0 <= vibrato_cents <= 50 and 3 <= vibrato_hz <= 8
    bend = bend or ((0, 0), (1, 0))
    total = duration - gap
    modulated = vibrato_cents > 0 or any(abs(value) > 1e-9 for _, value in bend)
    peaks = 2 * max(1, round(total * base)) if not modulated else None
    t = 0.
    point = 0
    done = 0
    last = None
    position = 0.
    while True:
        f = base
        if modulated:
            u = min(1., t / total)
            while point + 1 < len(bend) - 1 and bend[point + 1][0] < u:
                point += 1
            x0, y0 = bend[point]
            x1, y1 = bend[point + 1]
            curve = (u - x0) / (x1 - x0)
            curve = curve * curve * (3 - 2 * curve)
            semitones = y0 + (y1 - y0) * curve
            semitones += vibrato_cents / 100 * math.sin(2 * math.pi * vibrato_hz * t)
            f = base * 2 ** (semitones / 12)
            if not (note_hz(28) if manual else 300) <= f <= top:
                raise ValueError('Modulated pitch outside the motor register')
        if peaks is not None:
            finish = done >= peaks
        else:
            finish = done >= 2 and t + .25 / f + .3536 / f > total
        if finish:
            distance = abs(position)
            target = 0.
            wanted = 32 * f * f * distance
        else:
            edge = float('inf')
            if attack:
                edge = min(edge, t + .5 / f)
            if release:
                edge = min(edge, total - t)
            gain = .55 if edge < .012 else .82 if edge < .022 else 1.
            amplitude = min(steps * gain, manual_step_cap(f) if manual else high_cap(f)) * SD / math.sqrt(2)
            target = -amplitude if position > 0 else amplitude
            distance = abs(position) + amplitude
            wanted = 32 * f * f * amplitude if position == 0 else 16 * f * f * distance
        if last is None or abs(wanted / last - 1) > HIGH_ACCEL_TOLERANCE:
            assert 0 < wanted <= HIGH_MAX_ACCEL
            commands.append(f'SET_VELOCITY_LIMIT ACCEL={wanted:.3f} MINIMUM_CRUISE_RATIO=0')
            last = wanted
        peak = math.sqrt(last * distance)
        assert peak < 80 and abs(target) <= (MANUAL_MAX_STEPS if manual else max(HIGH_STEPS.values())) * SD / math.sqrt(2) + 1e-9
        speed = peak * 60 * 1.01
        if finish:
            commands.append(f'G1 X{center[0]:g} Y{center[1]:g} Z{center[2]} F{speed:.6f}')
        else:
            x = target / math.sqrt(2)
            y = x if motor == 'A' else -x
            commands.append(f'G1 X{center[0] + x:.8f} Y{center[1] + y:.8f} F{speed:.6f}')
        t += 2 * math.sqrt(distance / last)
        position = target
        if finish:
            break
        done += 1
    return commands, t, gap


def note_waveform(p, duration, gap, **options):
    if p.get('motors'):
        return mixed_waveform(p, duration, gap, **options)
    if p.get('register') == 'high':
        return high_waveform(p, duration, gap, **options)
    return waveform(p, duration, gap, **options)


def neutral_batches(commands, limit=96, center=MUSIC_CENTER):
    neutral = f'G1 X{center[0]:g} Y{center[1]:g} Z{center[2]} F'
    batch = []
    for command in commands:
        batch.append(command)
        if len(batch) >= limit and command.startswith(neutral):
            yield batch
            batch = []
    if batch:
        if not batch[-1].startswith(neutral):
            raise ValueError('Motor waveform did not return to neutral position')
        yield batch


def mixed_waveform(p, duration, gap, center=MUSIC_CENTER, bend=None, vibrato_cents=0,
                   vibrato_hz=5, attack=True, release=True):
    motors = p['motors']
    assert motors and set(motors).issubset({'A', 'B', 'Z'}) and duration > 0
    assert 0 <= vibrato_cents <= 50 and 3 <= vibrato_hz <= 8
    high = p.get('register') == 'high'
    base = p['hz']
    manual = p.get('manual_steps') is True
    assert not high or 'Z' not in motors or manual and base <= note_hz(65)
    gap = min(gap, duration * .15)
    total = duration - gap
    bend = bend or ((0, 0), (1, 0))
    modulated = vibrato_cents > 0 or any(abs(value) > 1e-9 for _, value in bend)
    fixed = (2 if high else 1) * max(1, round(total * base)) if not modulated else None
    commands = []
    last = None
    cycles = 0
    t = 0.
    bend_point = 0
    position = 0.
    while True:
        f = base
        if modulated:
            u = min(1., t / total)
            while bend_point + 1 < len(bend) - 1 and bend[bend_point + 1][0] < u:
                bend_point += 1
            x0, y0 = bend[bend_point]
            x1, y1 = bend[bend_point + 1]
            ratio = (u - x0) / (x1 - x0)
            ratio = ratio * ratio * (3 - 2 * ratio)
            pitch = y0 + (y1 - y0) * ratio + vibrato_cents / 100 * math.sin(2 * math.pi * vibrato_hz * t)
            f *= 2 ** (pitch / 12)
        if high:
            assert (note_hz(28) if manual else 300) <= f <= 2000 * (1 + 1e-9)
            finish = cycles >= fixed if fixed is not None else cycles >= 2 and t + .6036 / f > total
            if finish:
                target = 0.
                distance = abs(position)
                wanted = 32 * f * f * distance
                left = right = zshift = 0.
            else:
                edge = float('inf')
                if attack:
                    edge = min(edge, t + .5 / f)
                if release:
                    edge = min(edge, total - t)
                gain = .55 if edge < .012 else .82 if edge < .022 else 1.
                cap = manual_step_cap(f) if manual else high_cap(f)
                left = min(motors.get('A', 0) * gain, cap) * SD / math.sqrt(2)
                right = min(motors.get('B', 0) * gain, cap) * SD / math.sqrt(2)
                zshift = 500 * motors.get('Z', 0) * gain / (32 * f * f)
                amplitude = math.sqrt(left * left + right * right + zshift * zshift)
                allowed = min(HIGH_MAX_ACCEL / ((32 if cycles == 0 else 16) * f * f) - (abs(position) if cycles else 0.),
                              78 / (8 * f))
                allowed = max(0., allowed)
                if amplitude > allowed:
                    scale = allowed / amplitude
                    left *= scale
                    right *= scale
                    zshift *= scale
                    amplitude = allowed
                target = -amplitude if position > 0 else amplitude
                distance = abs(position) + amplitude
                wanted = 32 * f * f * amplitude if cycles == 0 else 16 * f * f * distance
            assert 0 < wanted <= HIGH_MAX_ACCEL
            if last is None or abs(wanted / last - 1) > HIGH_ACCEL_TOLERANCE:
                commands.append(f'SET_VELOCITY_LIMIT ACCEL={wanted:.3f} MINIMUM_CRUISE_RATIO=0')
                last = wanted
            peak = math.sqrt(last * distance)
            assert peak < 80
            speed = peak * 60 * 1.01
            sign = 1 if position <= 0 else -1
            x = sign * (left + right) / math.sqrt(2)
            y = sign * (left - right) / math.sqrt(2)
            if finish:
                commands.append(f'G1 X{center[0]:g} Y{center[1]:g} Z{center[2]} F{speed:.6f}')
            else:
                commands.append(f'G1 X{center[0] + x:.8f} Y{center[1] + y:.8f} Z{center[2] + sign * zshift:.8f} F{speed:.6f}')
            t += 2 * math.sqrt(distance / last)
            position = target
            if finish:
                break
        else:
            assert 40 <= f <= 350
            if fixed is not None and cycles >= fixed:
                break
            if modulated and cycles and t + .5 / f > total:
                break
            edge = float('inf')
            if attack:
                edge = min(edge, t + 1 / f if modulated else (cycles + 1) / f)
            if release:
                edge = min(edge, total - t if modulated else (fixed - cycles) / f)
            gain = .55 if edge < .012 else .82 if edge < .022 else 1.
            xy = min(75 * f, 18500)
            aa = xy * motors.get('A', 0) * gain
            bb = xy * motors.get('B', 0) * gain
            zz = 500 * motors.get('Z', 0) * gain
            accel = math.sqrt(aa * aa + bb * bb + zz * zz)
            if accel > 18500:
                scale = 18500 / accel
                aa *= scale
                bb *= scale
                zz *= scale
                accel = 18500
            da, db, dz = aa / (32 * f * f), bb / (32 * f * f), zz / (32 * f * f)
            distance = math.sqrt(da * da + db * db + dz * dz)
            if distance > .049:
                scale = .049 / distance
                da *= scale
                db *= scale
                dz *= scale
                accel *= scale
            speed = accel / (4 * f)
            assert 0 < accel <= 18500 and 0 <= zz <= 500 and speed < 30
            if last != accel:
                commands.append(f'SET_VELOCITY_LIMIT ACCEL={accel:.7f} MINIMUM_CRUISE_RATIO=0')
                last = accel
            for sign in (1, -1):
                x = sign * (da + db) / math.sqrt(2)
                y = sign * (da - db) / math.sqrt(2)
                z = sign * dz
                commands.append(f'G1 X{center[0] + x:.8f} Y{center[1] + y:.8f} Z{center[2] + z:.8f} F{speed * 60:.7f}')
                commands.append(f'G1 X{center[0]:g} Y{center[1]:g} Z{center[2]} F{speed * 60:.7f}')
            t += 1 / f
        cycles += 1
    return commands, t, gap
