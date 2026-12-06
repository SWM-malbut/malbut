"""
Turn saved-map Zones into a Nav2 keepout filter mask.

Ported from malbut_gazebo's zone_filter_mask (SWM25-81) to the robot's saved
maps. The Zone GeoJSON format and costs are the same; the simulation User Map,
wall-clearance costs and preferred goals are not used. Wall clearance stays
with the robot's inflation layer.

The file is the one Zone store of a saved map (SWM25-237): the web map editor
writes whole Feature Collections (with virtual walls, preferred goals, colors),
the developer screen edits corners by ``zone_id``, and both keep every other
property. Virtual walls are thin restricted Polygons, so the mask needs nothing more.
"""

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

import yaml


ZONE_FORMAT = 'malbut-semantic-zones-v1'
# Raw mask values: Nav2 scales 0..100 to costmap cost, 100 is lethal.
# Values > 100 become OCC_GRID_UNKNOWN (-1) in map_server raw mode, which
# KeepoutFilter skips (NO_INFORMATION) instead of overwriting master_grid
# unknown space (255) with FREE_SPACE (0).
COSTS = {'allow': 0, 'avoid': 70, 'restricted': 100}
NO_FILTER_COST = 255
# Around a no-entry Zone, about half the robot's padded footprint (0.185 m). Only
# the Zone is lethal: the margin costs like an avoid Zone, so paths keep the body
# clear where there is room, and a robot standing in the margin can still drive out.
# The footprint checks of the controller, behaviors and manual driving keep the
# body out of the Zone itself (2026-10-08: a lethal margin froze the robot).
RESTRICTED_MARGIN_M = 0.20
MAX_ZONES = 64
MAX_POINTS = 64
MIN_AREA_M2 = 0.01
_ZONE_ID_CHARS = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-')


class ZoneError(ValueError):
    """Zones cannot be read, validated or applied to this map."""


def zones_path(map_yaml):
    """Keep a map's Zones beside it: home.yaml -> home.zones.geojson."""
    return Path(map_yaml).with_suffix('.zones.geojson')


def map_identity(map_yaml):
    """Hash map metadata and image so a replaced map drops its old Zones."""
    path = Path(map_yaml).expanduser().resolve()
    content = path.read_bytes()
    metadata = yaml.safe_load(content)
    image = Path(metadata['image']).expanduser()
    if not image.is_absolute():
        image = path.parent / image
    digest = hashlib.sha256(content)
    with image.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def validate_zone(feature):
    """Check one Zone Feature and return its behavior and outer ring."""
    if not isinstance(feature, dict) or feature.get('type') != 'Feature':
        raise ZoneError('every Zone must be a GeoJSON Feature')
    properties = feature.get('properties')
    if not isinstance(properties, dict) or properties.get('role') != 'semantic_zone':
        raise ZoneError('every Zone needs semantic_zone properties')
    behavior = properties.get('behavior')
    if behavior not in COSTS:
        raise ZoneError(f'unsupported Zone behavior: {behavior}')
    geometry = feature.get('geometry')
    if not isinstance(geometry, dict) or geometry.get('type') != 'Polygon':
        raise ZoneError('Zone geometry must be a Polygon')
    rings = geometry.get('coordinates')
    if not isinstance(rings, list) or not rings:
        raise ZoneError('Zone Polygon must contain an outer ring')
    for ring in rings:
        if (not isinstance(ring, list) or not 4 <= len(ring) <= MAX_POINTS + 1
                or ring[0] != ring[-1]):
            raise ZoneError('Zone rings must be closed with 3 to 64 corners')
        for point in ring:
            if (not isinstance(point, list) or len(point) < 2
                    or not all(type(value) in (int, float) and math.isfinite(value)
                               for value in point[:2])):
                raise ZoneError('Zone coordinates must be finite [x, y] values')
    if _area(rings[0]) < MIN_AREA_M2:
        raise ZoneError(f'Zone area must be at least {MIN_AREA_M2} m²')
    return behavior, rings


def _area(ring):
    return abs(sum(x0 * y1 - x1 * y0 for (x0, y0, *_), (x1, y1, *_)
                   in zip(ring, ring[1:]))) / 2.0


def read_zones(map_yaml):
    """Return this map's Zone Features; a missing file means no Zones."""
    path = zones_path(map_yaml)
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise ZoneError(f'cannot read {path.name}: {error}') from error
    if (not isinstance(value, dict) or value.get('type') != 'FeatureCollection'
            or value.get('format') != ZONE_FORMAT or value.get('frame_id', 'map') != 'map'):
        raise ZoneError(f'{path.name} is not a {ZONE_FORMAT} FeatureCollection')
    if value.get('map_id') != map_identity(map_yaml):
        raise ZoneError(f'{path.name} was drawn for a different version of this map')
    features = value.get('features')
    if not isinstance(features, list) or len(features) > MAX_ZONES:
        raise ZoneError(f'{path.name} must list at most {MAX_ZONES} Zones')
    for feature in features:
        validate_zone(feature)
    return features


def write_zones(map_yaml, features):
    """Atomically replace this map's Zones after validating every Feature."""
    if not isinstance(features, list) or len(features) > MAX_ZONES:
        raise ZoneError(f'at most {MAX_ZONES} Zones are allowed')
    for feature in features:
        validate_zone(feature)
    document = {
        'type': 'FeatureCollection', 'format': ZONE_FORMAT, 'frame_id': 'map',
        'map_id': map_identity(map_yaml),
        'saved_at': datetime.now(timezone.utc).isoformat(), 'features': features,
    }
    _atomic_write(zones_path(map_yaml),
                  json.dumps(document, ensure_ascii=False, indent=1).encode('utf-8'))


def with_zone_ids(features):
    """Give every Zone a stable ``zone_id``; a file written before ids gets them by position."""
    result = []
    for index, feature in enumerate(features):
        properties = dict(feature.get('properties') or {})
        if not valid_zone_id(properties.get('zone_id')):
            digest = hashlib.sha256(json.dumps(
                [index, feature.get('geometry')], sort_keys=True).encode()).hexdigest()
            properties['zone_id'] = f'zone-{digest[:10]}'
        result.append({**feature, 'properties': properties})
    return result


def valid_zone_id(value):
    return (isinstance(value, str) and 1 <= len(value) <= 64
            and value[0].isalnum() and set(value) <= _ZONE_ID_CHARS)


def apply_zone_collection(map_yaml, payload, map_id, map_revision):
    """Replace the Zones with the web map editor's Feature Collection for this map."""
    if not isinstance(payload, dict) or payload.get('type') != 'FeatureCollection':
        raise ZoneError('Expected a Zone FeatureCollection')
    if payload.get('format') != ZONE_FORMAT or payload.get('frame_id', 'map') != 'map':
        raise ZoneError(f'Zones must be a {ZONE_FORMAT} FeatureCollection in the map frame')
    if payload.get('map_id') != map_id or payload.get('map_revision') != map_revision:
        raise ZoneError('The saved map changed; reload the zones')
    features = payload.get('features')
    if not isinstance(features, list):
        raise ZoneError('Zones must be a list of Features')
    seen = set()
    for feature in features:
        validate_zone(feature)
        identity = feature['properties'].get('zone_id')
        if not valid_zone_id(identity) or identity in seen:
            raise ZoneError('Every Zone needs a unique zone_id')
        seen.add(identity)
    write_zones(map_yaml, features)
    return len(features)


def zone_feature(behavior, points, name=''):
    """Build a Zone Feature from an open list of [x, y] corners."""
    ring = [[float(x), float(y)] for x, y in points]
    feature = {
        'type': 'Feature',
        'properties': {'role': 'semantic_zone', 'behavior': behavior, 'name': str(name)},
        'geometry': {'type': 'Polygon', 'coordinates': [ring + [ring[0]]]},
    }
    validate_zone(feature)
    return feature


def _unknown_map_cells(grid, metadata):
    """Identify unknown static-map cells matching Nav2 map_server's map_io rules."""
    import numpy as np

    mode = str(metadata.get('mode', 'trinary')).lower()
    if mode == 'raw':
        return (grid > 100) if grid.ndim == 2 else np.zeros(grid.shape[:2], dtype=bool)
    if grid.ndim == 3:
        channels = grid[..., :3].astype(np.float32)
        if mode == 'trinary' and grid.shape[2] == 4:
            alpha = 255.0 - grid[..., 3].astype(np.float32)
            shade = (channels.sum(axis=2) + alpha) / (4 * 255.0)
        else:
            shade = channels.mean(axis=2) / 255.0
        if mode == 'scale':
            return (grid[..., 3] < 255) if grid.shape[2] == 4 else np.zeros(grid.shape[:2], bool)
    else:
        shade = grid.astype(np.float32) / 255.0
        if mode == 'scale':
            return np.zeros(grid.shape[:2], dtype=bool)
    negate = bool(metadata.get('negate', 0))
    occ = shade if negate else (1.0 - shade)
    free_thresh = float(metadata.get('free_thresh', 0.196))
    occupied_thresh = float(metadata.get('occupied_thresh', 0.65))
    return (occ >= free_thresh) & (occ <= occupied_thresh)


def _dilate_ellipse(zone, radius):
    """Exact elliptical binary dilation matching OpenCV MORPH_ELLIPSE without cv2."""
    import numpy as np

    if radius <= 0 or not np.any(zone):
        return zone.copy()
    ys, xs = np.nonzero(zone)
    height, width = zone.shape
    y0 = max(0, int(ys.min()) - radius)
    y1 = min(height, int(ys.max()) + radius + 1)
    x0 = max(0, int(xs.min()) - radius)
    x1 = min(width, int(xs.max()) + radius + 1)
    src = zone[y0:y1, x0:x1] > 0
    sh, sw = src.shape
    padded = np.pad(src, radius, mode='constant', constant_values=False)
    out = np.zeros((sh, sw), dtype=bool)
    for dy in range(-radius, radius + 1):
        # Matches OpenCV getStructuringElement(MORPH_ELLIPSE, (2*r+1, 2*r+1)).
        dx_max = int(round(radius * math.sqrt(max(0.0, 1.0 - (dy / radius) ** 2))))
        row_y = radius + dy
        for dx in range(-dx_max, dx_max + 1):
            col_x = radius + dx
            out |= padded[row_y:row_y + sh, col_x:col_x + sw]
    result = np.zeros_like(zone)
    result[y0:y1, x0:x1] = np.where(out, 255, 0).astype(np.uint8)
    return result


def build_mask(map_yaml, features, restricted_buffer_m=RESTRICTED_MARGIN_M):
    """Rasterize Zones on the saved map's grid; the highest cost wins."""
    import numpy as np
    from PIL import Image, ImageDraw, UnidentifiedImageError

    map_yaml = Path(map_yaml)
    metadata = yaml.safe_load(map_yaml.read_text(encoding='utf-8'))
    resolution = float(metadata['resolution'])
    origin = [float(value) for value in metadata['origin']]
    if abs(origin[2]) > 1e-9:
        raise ZoneError('Nav2 costmap filter masks require a zero map origin yaw')
    image = Path(metadata['image'])
    if not image.is_absolute():
        image = map_yaml.parent / image
    try:
        with Image.open(image) as img:
            grid = np.asarray(img)
    except (OSError, UnidentifiedImageError, ValueError) as error:
        raise ZoneError(f'cannot read map image {image}') from error
    if grid.size == 0:
        raise ZoneError(f'cannot read map image {image}')
    height, width = grid.shape[:2]
    mask = np.zeros((height, width), dtype=np.uint8)
    buffer_cells = max(0, int(math.ceil(restricted_buffer_m / resolution)))

    def pixels(ring):
        # Image row 0 is the top (largest y) of the map.
        return [(int(round((x - origin[0]) / resolution - 0.5)),
                 int(round(height - (y - origin[1]) / resolution - 0.5)))
                for x, y, *_ in ring]

    for feature in features:
        behavior, rings = validate_zone(feature)
        if COSTS[behavior] == 0:
            continue
        zone_img = Image.new('L', (width, height), 0)
        draw = ImageDraw.Draw(zone_img)
        draw.polygon(pixels(rings[0]), fill=255)
        for hole in rings[1:]:
            draw.polygon(pixels(hole), fill=0)
        zone = np.asarray(zone_img, dtype=np.uint8)
        if behavior == 'restricted' and buffer_cells:
            margin = _dilate_ellipse(zone, buffer_cells)
            ring = (margin > 0) & (zone == 0)
            mask[ring] = np.maximum(mask[ring], COSTS['avoid'])
        mask[zone > 0] = np.maximum(mask[zone > 0], COSTS[behavior])
    # Preserve unknown static-map cells in KeepoutFilter: non-zone cells and
    # soft avoid/margin cells spilling into unknown space stay NO_FILTER_COST,
    # while restricted (100) still blocks unknown cells for allow_unknown planners.
    unknown = _unknown_map_cells(grid, metadata)
    mask[(mask == 0) | ((mask < COSTS['restricted']) & unknown)] = NO_FILTER_COST
    return mask, {'resolution': resolution, 'origin': [origin[0], origin[1], 0.0]}


def write_mask(output_yaml, mask, geometry):
    """Write a raw-mode Nav2 mask whose image values are the Zone costs."""
    import numpy as np

    output_yaml = Path(output_yaml)
    image = output_yaml.with_suffix('.pgm')
    arr = np.ascontiguousarray(mask, dtype=np.uint8)
    if arr.ndim != 2 or arr.shape[0] <= 0 or arr.shape[1] <= 0:
        raise OSError(f'cannot encode filter mask {image}')
    height, width = arr.shape
    header = f'P5\n{width} {height}\n255\n'.encode('ascii')
    _atomic_write(image, header + arr.tobytes())
    metadata = {'image': image.name, 'mode': 'raw', **geometry, 'negate': 0,
                'occupied_thresh': 1.0, 'free_thresh': 0.0}
    _atomic_write(output_yaml, yaml.safe_dump(metadata, sort_keys=False).encode('utf-8'))
    return output_yaml


def empty_mask(output_yaml):
    """Write a one-cell pass-through mask: loaded when no saved map is selected."""
    import numpy as np

    return write_mask(output_yaml, np.full((1, 1), NO_FILTER_COST, dtype=np.uint8),
                      {'resolution': 0.05, 'origin': [0.0, 0.0, 0.0]})


def _atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
                mode='wb', dir=path.parent, prefix=f'.{path.name}-', delete=False) as stream:
            temporary = stream.name
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)
