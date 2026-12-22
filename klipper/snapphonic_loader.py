"""Snapphonic add-on loader for Klipper on the Snapmaker U1.

Klipper has to start even when the add-on cannot, so nothing here may raise: the add-on then only
reports itself as inactive. Every (re)start of Klipper runs the current files again, because Klipper
keeps imported modules in memory.
"""
import logging
import os


HERE = os.path.dirname(os.path.abspath(__file__))


class Inactive:
    def get_status(self, eventtime):
        return {'version': None, 'supported': False, 'active': False, 'last_moment': None, 'remaining': 0.,
                'reason': 'The Snapphonic add-on could not start. Install it again in Snapphonic Studio.'}


class Section:
    pass


def _run(name):
    path = os.path.join(HERE, name)
    with open(path, 'rb') as file:
        source = file.read()
    scope = {'__name__': 'snapphonic_' + name[:-3], '__file__': path}
    exec(compile(source, path, 'exec'), scope)
    return scope


def load_config(config):
    try:
        addon = _run('shaper.py')['load_config'](config, _run('waveform.py')['note_waveform'])
    except Exception:
        logging.exception('Snapphonic add-on stays inactive')
        addon = Inactive()
    try:
        config.get_printer().add_object('snapphonic_shaper', addon)
    except Exception:
        logging.exception('Snapphonic add-on is not available')
    return Section()
