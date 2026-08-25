import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from pyproj import Transformer

USER_AGENT = "MamadBaderech/1.0 (shelter-routing-app)"
GOVMAP_API_BASE = os.environ.get("GOVMAP_API_BASE", "https://www.govmap.gov.il/api").rstrip("/")
GOVMAP_API_TOKEN = os.environ.get("GOVMAP_API_TOKEN", "").strip()
GOVMAP_ORIGIN = os.environ.get("GOVMAP_ORIGIN", "https://www.govmap.gov.il").rstrip("/")
GOVMAP_SHELTER_LAYER = os.environ.get("GOVMAP_SHELTER_LAYER", "BOMBSHELTERS").strip()
OVERPASS_URL = os.environ.get("OVERPASS_URL", "https://overpass-api.de/api/interpreter")

# GovMap's spatial-analysis API accepts the same ITM coordinates used by the
# portal/classic spatial API examples. OSRM/Leaflet use WGS84.
_WGS84_TO_ITM = Transformer.from_crs("EPSG:4326", "EPSG:2039", always_xy=True)
_ITM_TO_WGS84 = Transformer.from_crs("EPSG:2039", "EPSG:4326", always_xy=True)

# Cache only successful, non-empty shelter results. An API failure must never be
# turned into a cached "there are no shelters here" result.
_cache = {}
_cache_lock = threading.Lock()
CACHE_TTL = 900


def _cache_get(key):
    with _cache_lock:
        entry = _cache.get(key)
        if entry and time.time() - entry[1] < CACHE_TTL:
            return entry[0]
        if entry:
            _cache.pop(key, None)
    return None


def _cache_set(key, value):
    with _cache_lock:
        _cache[key] = (value, time.time())


def _haversine(lon1, lat1, lon2, lat2):
    lon1, lat1, lon2, lat2 = map(math.radians, (lon1, lat1, lon2, lat2))
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6_371_000 * 2 * math.asin(math.sqrt(a))


def _sample_route(coords, interval_m):
    if not coords:
        return []
    result = [coords[0]]
    accumulated = 0.0
    previous = coords[0]
    for point in coords[1:]:
        accumulated += _haversine(previous[0], previous[1], point[0], point[1])
        if accumulated >= interval_m:
            result.append(point)
            accumulated = 0.0
        previous = point
    if coords[-1] != result[-1]:
        result.append(coords[-1])
    return result


def _route_query_points(routes_raw, interval_m=4000):
    """Deduplicated WGS84 route samples used by GovMap and Overpass."""
    seen = set()
    points = []
    for route in routes_raw:
        coords = route.get("geometry", {}).get("coordinates", [])
        for lon, lat in _sample_route(coords, interval_m):
            # Roughly 1 km cells. We still query a 5 km radius around each point.
            cell = (round(lat, 2), round(lon, 2))
            if cell not in seen:
                seen.add(cell)
                points.append((lon, lat))
    return points


def _from_web_mercator(x, y):
    lon = x * 180 / 20037508.34
    lat = math.atan(math.exp(y * math.pi / 20037508.34)) * 360 / math.pi - 90
    return lon, lat


def _normalise_xy(x, y):
    """Convert a GovMap coordinate pair (WGS84/ITM/3857) to WGS84."""
    try:
        x = float(x)
        y = float(y)
    except (TypeError, ValueError):
        return None

    if 33.0 <= x <= 36.5 and 28.5 <= y <= 34.0:
        return x, y
    if 80_000 <= x <= 350_000 and 300_000 <= y <= 850_000:
        lon, lat = _ITM_TO_WGS84.transform(x, y)
        return lon, lat
    if 3_000_000 <= x <= 4_500_000 and 3_000_000 <= y <= 4_500_000:
        return _from_web_mercator(x, y)
    return None


_WKT_POINT = re.compile(r"POINT\s*(?:Z\s*)?\(\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)", re.I)


def _point_from_feature(feature):
    if not isinstance(feature, dict):
        return None

    # GeoJSON feature or geometry object.
    geometry = feature.get("geometry")
    if isinstance(geometry, dict):
        coords = geometry.get("coordinates")
        if geometry.get("type") == "Point" and isinstance(coords, (list, tuple)) and len(coords) >= 2:
            point = _normalise_xy(coords[0], coords[1])
            if point:
                return point

    # Common GovMap response shapes.
    for key in ("centroid", "coordinates", "coordinate", "point"):
        value = feature.get(key)
        if isinstance(value, (list, tuple)) and len(value) >= 2:
            point = _normalise_xy(value[0], value[1])
            if point:
                return point

    x = feature.get("x", feature.get("X"))
    y = feature.get("y", feature.get("Y"))
    if x is not None and y is not None:
        point = _normalise_xy(x, y)
        if point:
            return point

    lon = feature.get("lon", feature.get("lng", feature.get("longitude")))
    lat = feature.get("lat", feature.get("latitude"))
    if lon is not None and lat is not None:
        point = _normalise_xy(lon, lat)
        if point:
            return point

    for key in ("geom", "wkt", "shape", "geometry"):
        value = feature.get(key)
        if isinstance(value, str):
            match = _WKT_POINT.search(value)
            if match:
                point = _normalise_xy(match.group(1), match.group(2))
                if point:
                    return point
    return None


def _feature_candidates(payload):
    """Yield likely feature dicts without assuming one GovMap response version."""
    if isinstance(payload, list):
        for item in payload:
            yield from _feature_candidates(item)
        return
    if not isinstance(payload, dict):
        return

    point = _point_from_feature(payload)
    if point:
        yield payload
        return

    # Restrict recursion to response-container keys. This avoids accidentally
    # parsing the request geometry if a future API response echoes it.
    for key in ("data", "features", "entities", "results", "items", "layers", "value"):
        if key in payload:
            yield from _feature_candidates(payload[key])


def _parse_govmap_shelters(payload):
    shelters = []
    seen = set()
    for feature in _feature_candidates(payload):
        point = _point_from_feature(feature)
        if not point:
            continue
        lon, lat = point
        if not (29.0 <= lat <= 34.0 and 34.0 <= lon <= 36.5):
            continue
        object_id = feature.get("objectId", feature.get("id", feature.get("OBJECTID")))
        key = (str(object_id),) if object_id is not None else (round(lat, 6), round(lon, 6))
        if key in seen:
            continue
        seen.add(key)
        shelters.append({"lat": lat, "lon": lon, "source": "govmap"})
    return shelters


def _govmap_request(lon, lat, radius_m=5000):
    x, y = _WGS84_TO_ITM.transform(lon, lat)
    payload = {
        "data": {
            "geometry": f"POINT({x:.3f} {y:.3f})",
            "radius": radius_m,
            "layers": [{"name": GOVMAP_SHELTER_LAYER, "fields": []}],
        },
        "apiToken": GOVMAP_API_TOKEN,
    }
    response = requests.post(
        f"{GOVMAP_API_BASE}/spatial-analysis/layer-features-by-location",
        json=payload,
        headers={
            "Content-Type": "application/json",
            "Origin": GOVMAP_ORIGIN,
            "Referer": f"{GOVMAP_ORIGIN}/",
            "User-Agent": USER_AGENT,
        },
        timeout=20,
    )
    response.raise_for_status()
    return response.json()


def _fetch_from_govmap(routes_raw, logger=None):
    if not GOVMAP_API_TOKEN:
        return [], "not_configured"

    points = _route_query_points(routes_raw, 4000)
    if not points:
        return [], "no_route_points"

    cache_key = "govmap:" + GOVMAP_SHELTER_LAYER + ":" + ";".join(
        f"{round(lat, 3)},{round(lon, 3)}" for lon, lat in points
    )
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached, "ok_cached"

    shelters = []
    seen = set()
    errors = []

    # GovMap production clients throttle catalog calls. Keep concurrency below
    # five and space submissions so we do not hammer the service.
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = []
        for lon, lat in points:
            futures.append(pool.submit(_govmap_request, lon, lat))
            time.sleep(0.21)

        for future in as_completed(futures):
            try:
                parsed = _parse_govmap_shelters(future.result())
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else "?"
                body = exc.response.text[:400] if exc.response is not None else str(exc)
                errors.append(f"HTTP {status}: {body}")
                continue
            except (requests.RequestException, ValueError, TypeError) as exc:
                errors.append(str(exc))
                continue

            for shelter in parsed:
                key = (round(shelter["lat"], 6), round(shelter["lon"], 6))
                if key not in seen:
                    seen.add(key)
                    shelters.append(shelter)

    if errors and logger:
        logger.warning("GovMap shelter query errors: %s", " | ".join(errors[:3]))

    if shelters:
        _cache_set(cache_key, shelters)
        return shelters, "ok"
    return [], "error" if errors else "empty"


def _overpass_query(points, radius_m=5000):
    clauses = []
    # Current OSM Israel guidance uses amenity=shelter +
    # shelter_type=bomb_shelter. Also include explicitly tagged bomb bunkers.
    for lon, lat in points:
        around = f"(around:{radius_m},{lat:.6f},{lon:.6f})"
        clauses.append(f'nwr["amenity"="shelter"]["shelter_type"="bomb_shelter"]{around};')
        clauses.append(f'nwr["bunker_type"="bomb_shelter"]{around};')
    return "[out:json][timeout:30];(" + "".join(clauses) + ");out center tags;"


def _fetch_from_overpass(routes_raw, logger=None):
    # Fewer points are sufficient because each query circle is 5 km.
    points = _route_query_points(routes_raw, 7000)
    if not points:
        return [], "no_route_points"

    cache_key = "osm:" + ";".join(f"{round(lat, 3)},{round(lon, 3)}" for lon, lat in points)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached, "ok_cached"

    try:
        response = requests.post(
            OVERPASS_URL,
            data={"data": _overpass_query(points)},
            headers={"User-Agent": USER_AGENT},
            timeout=40,
        )
        response.raise_for_status()
        elements = response.json().get("elements", [])
    except (requests.RequestException, ValueError, TypeError) as exc:
        if logger:
            logger.warning("OpenStreetMap Overpass shelter query failed: %s", exc)
        return [], "error"

    shelters = []
    seen = set()
    for element in elements:
        tags = element.get("tags") or {}
        # Never use entries explicitly marked non-public as a safety fallback.
        if tags.get("access") in {"private", "no"}:
            continue
        if tags.get("shelter_type") != "bomb_shelter" and tags.get("bunker_type") != "bomb_shelter":
            continue

        lat = element.get("lat")
        lon = element.get("lon")
        if lat is None or lon is None:
            center = element.get("center") or {}
            lat = center.get("lat")
            lon = center.get("lon")
        if lat is None or lon is None:
            continue

        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            continue
        if not (29.0 <= lat <= 34.0 and 34.0 <= lon <= 36.5):
            continue

        key = (element.get("type"), element.get("id"))
        if key in seen:
            continue
        seen.add(key)
        shelters.append({
            "lat": lat,
            "lon": lon,
            "source": "openstreetmap",
            "name": tags.get("name:he") or tags.get("name") or "מקלט",
        })

    if shelters:
        _cache_set(cache_key, shelters)
        return shelters, "ok"
    return [], "empty"


def fetch_shelters_along(routes_raw, logger=None):
    """Return shelters plus source/status metadata.

    GovMap is the authoritative primary source, but its BOMBSHELTERS portal
    layer is not queryable through the token-free layers-catalog endpoint.
    Access to arbitrary layer features is provided by the domain-bound
    spatial-analysis API, so a GOVMAP_API_TOKEN is required.

    Without a token (or if GovMap is temporarily unavailable), the application
    falls back to explicitly-tagged civil-defense shelters in OpenStreetMap.
    The fallback is surfaced to the frontend and is never presented as GovMap.
    """
    govmap_shelters, govmap_status = _fetch_from_govmap(routes_raw, logger)
    if govmap_shelters:
        return {
            "shelters": govmap_shelters,
            "source": "govmap",
            "warning": None,
            "govmap_status": govmap_status,
        }

    osm_shelters, osm_status = _fetch_from_overpass(routes_raw, logger)
    if osm_shelters:
        if govmap_status == "not_configured":
            warning = "נתוני המקלטים מוצגים כרגע מ-OpenStreetMap. כדי להשתמש בנתוני GovMap הרשמיים יש להגדיר GOVMAP_API_TOKEN."
        else:
            warning = "GovMap לא החזיר נתוני מקלטים כרגע; מוצגים נתוני OpenStreetMap כגיבוי."
        return {
            "shelters": osm_shelters,
            "source": "openstreetmap",
            "warning": warning,
            "govmap_status": govmap_status,
            "fallback_status": osm_status,
        }

    warning = (
        "לא נמצאו נתוני מקלטים ממקור זמין. "
        "אין להסתמך על ציון הבטיחות במסלול זה."
    )
    return {
        "shelters": [],
        "source": "none",
        "warning": warning,
        "govmap_status": govmap_status,
        "fallback_status": osm_status,
    }
