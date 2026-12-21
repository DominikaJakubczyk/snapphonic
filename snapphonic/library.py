import json
import math
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path


IDENTIFIER = re.compile(r'^[0-9a-f]{32}$')
MAX_PROJECTS = 100
MAX_PROJECT_BYTES = 512 * 1024


ERROR_CODES = {'Nieprawidłowy format projektu': 'api.001', 'Nieprawidłowa nazwa melodii': 'api.002', 'Nieprawidłowa głośność utworu': 'api.003', 'Nieprawidłowe BPM': 'api.004', 'Projekt musi mieć od 1 do 1024 nut': 'api.005', 'Nieprawidłowa długość melodii': 'api.006', 'Nieprawidłowa nuta': 'api.007', 'Nieprawidłowa głośność': 'api.008', 'Nieprawidłowe podciągnięcie': 'api.009', 'Nieprawidłowy punkt podciągnięcia': 'api.010', 'Krzywa nuty musi obejmować cały czas jej trwania': 'api.011', 'Nieprawidłowe vibrato': 'api.012', 'Nieprawidłowa mapa tempa': 'api.013', 'Mapa tempa musi zaczynać się od zera': 'api.014', 'Projekt przekracza limit 512 KB': 'api.015', 'Katalog danych jest dowiązaniem symbolicznym': 'api.016', 'Nieprawidłowy identyfikator': 'api.017', 'Nieprawidłowy plik biblioteki': 'api.018', 'Nie znaleziono melodii': 'api.019', 'Plik melodii jest uszkodzony. Nie został usunięty.': 'api.020', 'Biblioteka jest pełna (100 melodii)': 'api.021', 'Melodia została zmieniona na innym urządzeniu. Otwórz najnowszą wersję lub zapisz kopię.': 'api.022', 'Melodia została zmieniona. Odśwież bibliotekę przed usunięciem.': 'api.023', 'Nieprawidłowa lista melodii': 'api.024', 'Biblioteka ma limit 100 melodii': 'api.025'}

class LibraryError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status
        self.code = ERROR_CODES.get(message, "api.unknown")


def validate_project(project):
    if not isinstance(project, dict) or project.get('format') != 'snapphonic-song' or project.get('version') not in (1, 2):
        raise LibraryError('Nieprawidłowy format projektu')
    title = project.get('title')
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 80 or any(ord(c) < 32 for c in title):
        raise LibraryError('Nieprawidłowa nazwa melodii')
    volume = project.get('volume', 100)
    if type(volume) is not int or not 0 <= volume <= 100:
        raise LibraryError('Nieprawidłowa głośność utworu')
    bpm = project.get('bpm')
    if type(bpm) is not int or not 30 <= bpm <= 240:
        raise LibraryError('Nieprawidłowe BPM')
    notes = project.get('notes')
    if not isinstance(notes, list) or not 1 <= len(notes) <= 1024:
        raise LibraryError('Projekt musi mieć od 1 do 1024 nut')
    end = project.get('endBeat', 0)
    if type(end) not in (int, float) or not math.isfinite(end) or not 0 <= end <= 1024:
        raise LibraryError('Nieprawidłowa długość melodii')
    for note in notes:
        if not isinstance(note, dict):
            raise LibraryError('Nieprawidłowa nuta')
        pitch, start, duration = note.get('pitch'), note.get('startBeat'), note.get('durationBeats')
        if (type(pitch) is not int or not 0 <= pitch <= 127 or type(start) not in (int, float)
                or type(duration) not in (int, float) or not math.isfinite(start)
                or not math.isfinite(duration) or start < 0 or duration <= 0
                or duration > 32 or start + duration > 1024):
            raise LibraryError('Nieprawidłowa nuta')
        velocity = note.get('velocity', 0.8)
        if type(velocity) not in (int, float) or not math.isfinite(velocity) or not 0.1 <= velocity <= 1:
            raise LibraryError('Nieprawidłowa głośność')
        bend = note.get('bend', [[0, 0], [1, 0]])
        if not isinstance(bend, list) or not 2 <= len(bend) <= 32:
            raise LibraryError('Nieprawidłowe podciągnięcie')
        prev = -1
        for point in bend:
            if (not isinstance(point, list) or len(point) != 2
                    or any(type(v) not in (int, float) or not math.isfinite(v) for v in point)
                    or not 0 <= point[0] <= 1 or point[0] <= prev or abs(point[1]) > 2):
                raise LibraryError('Nieprawidłowy punkt podciągnięcia')
            prev = point[0]
        if bend[0][0] != 0 or bend[-1][0] != 1:
            raise LibraryError('Krzywa nuty musi obejmować cały czas jej trwania')
        cents = note.get('vibratoCents', 0)
        hz = note.get('vibratoHz', 5)
        if (type(cents) not in (int, float) or not math.isfinite(cents) or not 0 <= cents <= 50
                or type(hz) not in (int, float) or not math.isfinite(hz) or not 3 <= hz <= 8):
            raise LibraryError('Nieprawidłowe vibrato')
    tempo = project.get('tempoMap', [{'beat': 0, 'bpm': bpm}])
    if not isinstance(tempo, list) or not 1 <= len(tempo) <= 2000:
        raise LibraryError('Nieprawidłowa mapa tempa')
    prev = -1
    for point in tempo:
        if not isinstance(point, dict):
            raise LibraryError('Nieprawidłowa mapa tempa')
        beat, value = point.get('beat'), point.get('bpm')
        if (type(beat) not in (int, float) or type(value) not in (int, float)
                or not math.isfinite(beat) or not math.isfinite(value)
                or not 0 <= beat <= 1024 or not 1 <= value <= 1000 or beat <= prev):
            raise LibraryError('Nieprawidłowa mapa tempa')
        prev = beat
    if tempo[0]['beat'] != 0:
        raise LibraryError('Mapa tempa musi zaczynać się od zera')
    data = json.dumps(project, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    if len(data) > MAX_PROJECT_BYTES:
        raise LibraryError('Projekt przekracza limit 512 KB', 413)
    return data


class Library:
    def __init__(self, directory):
        self.directory = Path(directory).expanduser()
        self.lock = threading.RLock()
        self.cache = {}
        if self.directory.exists():
            self._cleanup()

    def _cleanup(self):
        if self.directory.is_symlink():
            raise LibraryError('Katalog danych jest dowiązaniem symbolicznym', 403)
        for tmp in self.directory.glob('.*.tmp'):
            if IDENTIFIER.fullmatch(tmp.name[1:-4]) and tmp.is_file() and not tmp.is_symlink():
                tmp.unlink()

    def _setup(self):
        if self.directory.is_symlink():
            raise LibraryError('Katalog danych jest dowiązaniem symbolicznym', 403)
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.directory.chmod(0o700)

    def _path(self, identifier):
        if not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier):
            raise LibraryError('Nieprawidłowy identyfikator')
        return self.directory / (identifier + '.json')

    def _read(self, path):
        if path.is_symlink():
            raise LibraryError('Nieprawidłowy plik biblioteki', 403)
        try:
            return json.loads(path.read_bytes())
        except FileNotFoundError:
            raise LibraryError('Nie znaleziono melodii', 404)
        except (ValueError, UnicodeDecodeError):
            raise LibraryError('Plik melodii jest uszkodzony. Nie został usunięty.', 500)

    def list(self, include_projects=False):
        with self.lock:
            if not self.directory.exists():
                return []
            entries = []
            for path in self.directory.glob('*.json'):
                if not IDENTIFIER.fullmatch(path.stem):
                    continue
                stat = path.stat()
                signature = (stat.st_mtime_ns, stat.st_size)
                cached = self.cache.get(path.name)
                if cached and cached[0] == signature:
                    entry = cached[1]
                else:
                    entry = self._read(path)
                    self.cache[path.name] = (signature, entry)
                song = entry['project']
                notes = sorted(song['notes'], key=lambda n: n['startBeat'])
                maximum = 0
                conflict = False
                for note in notes:
                    if note['startBeat'] < maximum - 1e-7:
                        conflict = True
                    maximum = max(maximum, note['startBeat'] + note['durationBeats'])
                beat_end = max(maximum, song.get('endBeat', 0))
                tempo = song.get('tempoMap') or [{'beat': 0, 'bpm': song['bpm']}]
                seconds = 0
                previous = 0
                bpm = tempo[0]['bpm']
                for point in tempo[1:]:
                    if point['beat'] >= beat_end:
                        break
                    seconds += (point['beat'] - previous) * 60 / bpm
                    previous, bpm = point['beat'], point['bpm']
                seconds += (beat_end - previous) * 60 / bpm
                entries.append({'id': entry['id'], 'revision': entry['revision'],
                                'updated': entry['updated'], 'title': song['title'],
                                'bpm': song['bpm'], 'volume': song.get('volume', 100), 'notesCount': len(notes),
                                'duration': round(seconds, 6), 'conflicts': conflict,
                                **({'project': song} if include_projects else {})})
            self.cache = {key: value for key, value in self.cache.items() if self.directory.joinpath(key).exists()}
            entries.sort(key=lambda item: item['updated'], reverse=True)
            return entries

    def get(self, identifier):
        with self.lock:
            return self._read(self._path(identifier))

    def _write(self, entry):
        self._setup()
        identifier = entry['id']
        path = self._path(identifier)
        tmp = self.directory / ('.' + identifier + '.tmp')
        data = json.dumps(entry, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
            self.cache.pop(path.name, None)
            directory_fd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if tmp.exists():
                tmp.unlink()

    def save(self, project, identifier=None, revision=None):
        validate_project(project)
        with self.lock:
            if identifier is None:
                if len(self.list()) >= MAX_PROJECTS:
                    raise LibraryError('Biblioteka jest pełna (100 melodii)', 409)
                identifier = uuid.uuid4().hex
                current_revision = 0
            else:
                current = self.get(identifier)
                current_revision = current['revision']
                if type(revision) is not int or revision != current_revision:
                    raise LibraryError('Melodia została zmieniona na innym urządzeniu. Otwórz najnowszą wersję lub zapisz kopię.', 409)
            entry = {'id': identifier, 'revision': current_revision + 1,
                     'updated': datetime.now(timezone.utc).isoformat(), 'project': project}
            self._write(entry)
            return entry

    def delete(self, identifier, revision):
        with self.lock:
            current = self.get(identifier)
            if type(revision) is not int or revision != current['revision']:
                raise LibraryError('Melodia została zmieniona. Odśwież bibliotekę przed usunięciem.', 409)
            self._path(identifier).unlink()
            self.cache.pop(identifier+'.json', None)
            directory_fd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            return True

    def import_projects(self, projects):
        if not isinstance(projects, list) or len(projects) > MAX_PROJECTS:
            raise LibraryError('Nieprawidłowa lista melodii')
        for project in projects:
            validate_project(project)
        with self.lock:
            existing = self.list(include_projects=True)
            hashes = {json.dumps(e['project'], sort_keys=True, ensure_ascii=False) for e in existing}
            unique = []
            for project in projects:
                key = json.dumps(project, sort_keys=True, ensure_ascii=False)
                if key not in hashes:
                    unique.append(project)
                    hashes.add(key)
            if len(existing) + len(unique) > MAX_PROJECTS:
                raise LibraryError('Biblioteka ma limit 100 melodii', 409)
            for project in unique:
                self._write({'id': uuid.uuid4().hex, 'revision': 1,
                             'updated': datetime.now(timezone.utc).isoformat(), 'project': project})
            return {'imported': len(unique), 'total': len(existing) + len(unique)}
