"""Remember one successfully loaded map, shared by CLI and web Bringup."""

import os
from pathlib import Path
import tempfile


BLANK_MAP_ID = '@blank'


def blank_map_path():
    """Return the one installed map that opts in to local-only operation."""
    from ament_index_python.packages import get_package_share_directory

    return (Path(get_package_share_directory('malbut_bringup'))
            / 'config' / 'blank_map.yaml').resolve()


def resolve_map_selection(catalog, map_id):
    """Keep the built-in selection separate from saved-map CRUD."""
    if map_id != BLANK_MAP_ID:
        return catalog.resolve(map_id)
    path = blank_map_path()
    if not path.is_file():
        raise ValueError('Built-in blank map is not installed')
    return path


def remembered_map(selection_file):
    """Return an existing saved YAML, or let Bringup use its default map."""
    if not selection_file:
        return ''
    try:
        value = Path(selection_file).expanduser().read_text(encoding='utf-8').strip()
        if not value:
            return ''
        path = Path(value).expanduser()
        if path.is_absolute() and path.suffix in ('.yaml', '.yml') and path.is_file():
            return str(path.resolve())
    except (OSError, ValueError):
        pass
    return ''


def remember_map(selection_file, map_path):
    """Atomically replace a tiny preference file after a successful map load."""
    if not selection_file:
        return
    target = Path(selection_file).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', dir=target.parent,
                prefix=target.name + '.', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(str(Path(map_path).expanduser().resolve()) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
