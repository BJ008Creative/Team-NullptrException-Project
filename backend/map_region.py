import json
from pathlib import Path


def polygons(feature):
    geometry = feature["geometry"]
    if geometry["type"] == "Polygon":
        return [geometry["coordinates"]]
    return geometry["coordinates"]


def bounds(points):
    longitudes, latitudes = zip(*points)
    return min(latitudes), min(longitudes), max(latitudes), max(longitudes)


boundaries = json.loads((Path(__file__).parent / "data/south-india-states.json").read_text())
POLYGONS = tuple((bounds(rings[0]), rings) for feature in boundaries["features"] for rings in polygons(feature))
SOUTH_INDIA_BOUNDS = (
    min(box[0] for box, _ in POLYGONS), min(box[1] for box, _ in POLYGONS),
    max(box[2] for box, _ in POLYGONS), max(box[3] for box, _ in POLYGONS),
)


def inside_ring(lat, lng, ring):
    inside = False
    prev_lng, prev_lat = ring[-1]
    for next_lng, next_lat in ring:
        if (prev_lat > lat) != (next_lat > lat):
            crossing = prev_lng + (next_lng - prev_lng) * (lat - prev_lat) / (next_lat - prev_lat)
            if lng < crossing:
                inside = not inside
        prev_lng, prev_lat = next_lng, next_lat
    return inside


def in_south_india(lat, lng):
    for (south, west, north, east), rings in POLYGONS:
        if south <= lat <= north and west <= lng <= east and inside_ring(lat, lng, rings[0]):
            if not any(inside_ring(lat, lng, hole) for hole in rings[1:]):
                return True
    return False
