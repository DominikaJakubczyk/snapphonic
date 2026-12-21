import argparse
import os
import re
from pathlib import Path


parser = argparse.ArgumentParser(description='Remove Snapphonic projects without touching printer files')
parser.add_argument('--data-dir', type=Path, default=Path(os.environ.get('SNAPPHONIC_DATA_DIR',
                    Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'snapphonic' / 'projects')))
parser.add_argument('--remove-projects', action='store_true')
parser.add_argument('--yes', action='store_true')
args = parser.parse_args()
root = args.data_dir.expanduser()
if not root.exists():
    print('No Snapphonic project data to remove')
    raise SystemExit(0)
if root.is_symlink() or not root.is_dir():
    parser.error('Project path is not a regular directory')
items = list(root.iterdir())
if any(p.is_symlink() or not p.is_file() or not re.fullmatch(r'(?:[0-9a-f]{32}\.json|\.[0-9a-f]{32}\.tmp)', p.name) for p in items):
    parser.error('Unknown files present - refusing to remove anything')
print('Snapphonic projects:', len([p for p in items if p.suffix == '.json']))
print('Data directory:', root)
if args.remove_projects:
    if not args.yes:
        parser.error('Explicit --yes is required to erase projects')
    for path in items:
        path.unlink()
    root.rmdir()
    if root.parent.name == 'snapphonic' and not list(root.parent.iterdir()):
        root.parent.rmdir()
    print('Snapphonic project data removed')
