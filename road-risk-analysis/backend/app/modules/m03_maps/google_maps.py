"""
Google Maps Platform services that go with the Google map of an account.

An account on the Google map (Users → the account → Map, or the platform
default) gets, besides the tiles (map_tiles.py):

    search    Places API (New): autocomplete, then the position of the chosen place
    names     Geocoding API: road, quarter, town of a position
    routes    Routes API: driving routes with live traffic (travel time, slow stretches)

Each one is a separate API to enable on the key's Cloud project. One that is
not enabled, over its quota or unreachable is remembered for a while
(`available()`), and the caller uses the OpenStreetMap service instead
(Photon / Nominatim / OSRM) — nothing to configure, an account keeps working.

The key never leaves the server for these services: the apps ask this API,
which asks Google. (Tiles are the exception, their addresses carry the key.)

Parsing is kept in pure functions (`parse_address`, `parse_route`), tested on
answers recorded from the real services in Cameroon.
"""
import hashlib
import logging
import math
import re
import time
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

SERVICES = ("search", "names", "routes")

_AUTOCOMPLETE = "https://places.googleapis.com/v1/places:autocomplete"
_PLACE = "https://places.googleapis.com/v1/places/{place_id}"
_GEOCODE = "https://maps.googleapis.com/maps/api/geocode/json"
_ROUTES = "https://routes.googleapis.com/directions/v2:computeRoutes"
_TIMEOUT_S = 8.0

# Cameroon (lat, lon) — where a search looks first when the caller gives no position.
_COUNTRY_LOW = (1.6, 8.3)
_COUNTRY_HIGH = (13.1, 16.2)

SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,36}$")
PLACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,300}$")


class GoogleUnavailable(Exception):
    """A Google service could not answer. `reason`: not_enabled (API not enabled on the key's project,
    or the key is restricted), quota, unreachable, bad_answer."""

    def __init__(self, service: str, reason: str, detail: str = ""):
        super().__init__(f"Google {service}: {reason}{' — ' + detail if detail else ''}")
        self.service, self.reason, self.detail = service, reason, detail


# ── which services answer ────────────────────────────────────────────────────
# (key fingerprint, service) → (monotonic time until which it is left alone, reason)
_down: dict[tuple[str, str], tuple[float, str]] = {}
_PAUSE_S = {"not_enabled": 600.0, "quota": 120.0, "unreachable": 30.0, "bad_answer": 30.0}


def _fp(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def available(key: str, service: str) -> bool:
    """False while the service is known not to answer for this key (asked again after the pause)."""
    hit = _down.get((_fp(key), service))
    if hit is None:
        return True
    if time.monotonic() >= hit[0]:
        _down.pop((_fp(key), service), None)
        return True
    return False


def down_reason(key: str, service: str) -> Optional[str]:
    return None if available(key, service) else _down[(_fp(key), service)][1]


def _mark_down(key: str, exc: GoogleUnavailable) -> None:
    _down[(_fp(key), exc.service)] = (time.monotonic() + _PAUSE_S.get(exc.reason, 30.0), exc.reason)
    logger.warning("%s — the OpenStreetMap service is used meanwhile", exc)


def reset() -> None:
    """Forget what is known (the key or its project changed)."""
    _down.clear()


def _reason(status: int, body: dict) -> tuple[str, str]:
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    message = str(error.get("message") or body.get("error_message") or "")[:200]
    state = str(error.get("status") or body.get("status") or "")
    if status == 429 or state in ("RESOURCE_EXHAUSTED", "OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"):
        return "quota", message
    if status in (401, 403) or state in ("PERMISSION_DENIED", "REQUEST_DENIED", "UNAUTHENTICATED"):
        return "not_enabled", message
    return "bad_answer", message or f"HTTP {status}"


async def _call(service: str, key: str, method: str, url: str, **kw) -> dict:
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_S) as client:
            res = await client.request(method, url, **kw)
    except httpx.HTTPError as exc:
        err = GoogleUnavailable(service, "unreachable", type(exc).__name__)
        _mark_down(key, err)
        raise err from exc
    try:
        body = res.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    # the Geocoding API answers 200 with its own status
    inner = body.get("status") if isinstance(body.get("status"), str) else None
    if res.status_code != 200 or inner not in (None, "OK", "ZERO_RESULTS"):
        reason, detail = _reason(res.status_code, body)
        err = GoogleUnavailable(service, reason, detail)
        if not (res.status_code == 400 or inner == "INVALID_REQUEST"):      # a bad request says nothing of the service
            _mark_down(key, err)
        raise err
    return body


# ── search ───────────────────────────────────────────────────────────────────

async def autocomplete(key: str, q: str, *, lang: str = "fr", region: str = "CM",
                       near: Optional[tuple[float, float]] = None, session: Optional[str] = None,
                       limit: int = 6) -> list[dict]:
    """Places whose name starts like `q`, in the country, nearest first when `near` (lat, lon) is given.
    Each: place_id, label, secondary, distance_m (from `near`). No position: `place()` gives it for
    the one that is chosen."""
    if near:
        bias = {"circle": {"center": {"latitude": near[0], "longitude": near[1]}, "radius": 50000.0}}
    else:
        bias = {"rectangle": {"low": {"latitude": _COUNTRY_LOW[0], "longitude": _COUNTRY_LOW[1]},
                              "high": {"latitude": _COUNTRY_HIGH[0], "longitude": _COUNTRY_HIGH[1]}}}
    body = {"input": q, "languageCode": lang[:2], "locationBias": bias}
    if near:
        body["origin"] = {"latitude": near[0], "longitude": near[1]}       # → distanceMeters of each place
    if region:
        body["includedRegionCodes"] = [region.lower()]
    if session and SESSION_RE.match(session):
        body["sessionToken"] = session
    data = await _call("search", key, "POST", _AUTOCOMPLETE, json=body, headers={"X-Goog-Api-Key": key})
    out: list[dict] = []
    for s in data.get("suggestions") or []:
        p = s.get("placePrediction") or {}
        fmt = p.get("structuredFormat") or {}
        label = (fmt.get("mainText") or {}).get("text") or (p.get("text") or {}).get("text")
        if not p.get("placeId") or not label:
            continue
        distance = p.get("distanceMeters")
        out.append({"place_id": p["placeId"], "label": label,
                    "secondary": (fmt.get("secondaryText") or {}).get("text") or "",
                    "distance_m": int(distance) if isinstance(distance, (int, float)) else None})
    return out[:limit]


async def place(key: str, place_id: str, *, lang: str = "fr", session: Optional[str] = None) -> dict:
    """Position and name of a place found by `autocomplete` (ends the search session: one billed look-up)."""
    params = {"languageCode": lang[:2]}
    if session and SESSION_RE.match(session):
        params["sessionToken"] = session
    data = await _call("search", key, "GET", _PLACE.format(place_id=place_id), params=params,
                       headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": "id,location,displayName,formattedAddress"})
    loc = data.get("location") or {}
    if "latitude" not in loc or "longitude" not in loc:
        raise GoogleUnavailable("search", "bad_answer", "place without a position")
    label = (data.get("displayName") or {}).get("text") or ""
    address = data.get("formattedAddress") or ""
    secondary = address[len(label):].lstrip(", ") if label and address.startswith(label) else address
    return {"place_id": place_id, "label": label or address, "secondary": secondary,
            "lat": float(loc["latitude"]), "lon": float(loc["longitude"])}


# ── names ────────────────────────────────────────────────────────────────────

# Roads Google knows without a name: "Route Sans Nom", and survey codes such as "Rue LT0001DO5".
_UNNAMED = {"unnamed road", "route sans nom", "carretera sin nombre", "route sans nom."}
_ROAD_CODE = re.compile(r"\b(?=[A-Z0-9]*\d{3})[A-Z]{2}[A-Z0-9]{4,}\b")
_REGION_PREFIX = re.compile(r"^(?:Région|Region|Región)\s+(?:de\s+l['’]\s*|du\s+|de\s+la\s+|del\s+|de\s+)", re.IGNORECASE)
_REGION_SUFFIX = re.compile(r"\s+Region$", re.IGNORECASE)


def _named_road(name: Optional[str]) -> Optional[str]:
    if not name or name.strip().lower() in _UNNAMED or _ROAD_CODE.search(name):
        return None
    return name.strip()


def parse_address(results: list[dict]) -> dict:
    """Nominatim-like address (road, neighbourhood, city_district, city, state, country) from the
    results of a reverse geocoding: the first usable value of each kind, nearest result first."""
    first: dict[str, str] = {}
    for res in results or []:
        for comp in res.get("address_components") or []:
            name = comp.get("long_name")
            if not name:
                continue
            for kind in comp.get("types") or []:
                if kind == "route":
                    name_ok = _named_road(name)
                    if name_ok and "route" not in first:
                        first["route"] = name_ok
                elif kind not in first:
                    first[kind] = name
    region = first.get("administrative_area_level_1")
    if region:
        region = _REGION_SUFFIX.sub("", _REGION_PREFIX.sub("", region)).strip() or region
    out = {
        "road": first.get("route"),
        "neighbourhood": first.get("neighborhood") or first.get("sublocality_level_1") or first.get("sublocality"),
        "city_district": first.get("administrative_area_level_3"),
        "city": first.get("locality") or first.get("administrative_area_level_2"),
        "state": region,
        "country": first.get("country"),
    }
    return {k: v for k, v in out.items() if v}


async def reverse(key: str, lat: float, lon: float, *, lang: str = "fr") -> dict:
    """Address parts of a position (see `parse_address`); {} when Google knows nothing there."""
    data = await _call("names", key, "GET", _GEOCODE,
                       params={"latlng": f"{lat:.6f},{lon:.6f}", "key": key, "language": lang[:2]})
    return parse_address(data.get("results") or [])


# ── routes ───────────────────────────────────────────────────────────────────

def decode_polyline(encoded: str) -> list[tuple[float, float]]:
    """Encoded polyline (precision 5) → [(lat, lon), …]."""
    points: list[tuple[float, float]] = []
    index = lat = lon = 0
    n = len(encoded)
    while index < n:
        delta = []
        for _ in range(2):
            shift = result = 0
            while True:
                if index >= n:
                    return points
                b = ord(encoded[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta.append(~(result >> 1) if result & 1 else result >> 1)
        lat += delta[0]
        lon += delta[1]
        points.append((lat / 1e5, lon / 1e5))
    return points


def _bearing(a: tuple[float, float], b: tuple[float, float]) -> float:
    la1, la2 = math.radians(a[0]), math.radians(b[0])
    dlo = math.radians(b[1] - a[1])
    y = math.sin(dlo) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlo)
    return round((math.degrees(math.atan2(y, x)) + 360) % 360, 1)


def _heading_after(path: list[tuple[float, float]]) -> float:
    """Heading once the manoeuvre is made: towards the first point of the stretch at least ~10 m on
    (the very first points are too close to give a direction)."""
    if len(path) < 2:
        return 0.0
    a = path[0]
    for b in path[1:]:
        if abs(b[0] - a[0]) + abs(b[1] - a[1]) * math.cos(math.radians(a[0])) >= 1e-4:
            return _bearing(a, b)
    return _bearing(a, path[-1]) if path[-1] != a else 0.0


# Google manoeuvre → the "type-modifier" the apps already read (OSRM wording).
_MANEUVERS = {
    "DEPART": "depart", "STRAIGHT": "continue-straight", "NAME_CHANGE": "new name-straight",
    "TURN_LEFT": "turn-left", "TURN_RIGHT": "turn-right",
    "TURN_SLIGHT_LEFT": "turn-slight left", "TURN_SLIGHT_RIGHT": "turn-slight right",
    "TURN_SHARP_LEFT": "turn-sharp left", "TURN_SHARP_RIGHT": "turn-sharp right",
    "UTURN_LEFT": "turn-uturn", "UTURN_RIGHT": "turn-uturn",
    "RAMP_LEFT": "on ramp-left", "RAMP_RIGHT": "on ramp-right",
    "FORK_LEFT": "fork-left", "FORK_RIGHT": "fork-right",
    "MERGE": "merge-straight", "FERRY": "continue-straight", "FERRY_TRAIN": "continue-straight",
    "ROUNDABOUT_LEFT": "roundabout-left", "ROUNDABOUT_RIGHT": "roundabout-right",
}
# The instructions are asked in English, whatever the user's language: only the road taken and the
# roundabout exit are read from them, the apps word the manoeuvre themselves.
_ONTO = re.compile(r"\b(?:onto|on)\s+(.+?)(?=,|\s+toward\b|$)")
_EXIT = re.compile(r"\btake the (\d{1,2})(?:st|nd|rd|th) exit\b", re.IGNORECASE)
_ROAD_REF = re.compile(r"^[A-Z]{1,2}\s?\d{1,4}[A-Z]?$")
_ARRIVE_SIDE = re.compile(r"destination will be on the (left|right)", re.IGNORECASE)
_SPEEDS = {"SLOW": "slow", "TRAFFIC_JAM": "jam"}


def _seconds(value) -> float:
    try:
        return float(str(value).rstrip("s"))
    except ValueError:
        return 0.0


def _road_of(instruction: str) -> tuple[Optional[str], Optional[str]]:
    """(name, ref) of the road taken, read from the first line of an English instruction."""
    line = instruction.split("\n", 1)[0].strip().rstrip(".")
    m = _ONTO.search(line)
    if not m:
        return None, None
    road = m.group(1).strip()
    if road.lower().startswith("the "):                   # "on the left", "on the right"
        return None, None
    for part in road.split("/"):
        if _ROAD_REF.match(part.strip()):
            return None, part.strip().replace(" ", "")
    return (_named_road(road), None)


def parse_route(route: dict) -> Optional[dict]:
    """One route of the Routes API in the apps' form: encoded path, metres, seconds with the traffic
    of the moment (`duration_s`) and on a free road (`free_flow_s`), slow stretches, and steps whose
    manoeuvre happens at their `location`, followed by `distance` metres on the road `name` / `ref`."""
    encoded = (route.get("polyline") or {}).get("encodedPolyline") or ""
    path = decode_polyline(encoded)
    if len(path) < 2:
        return None
    steps: list[dict] = []
    arrive_side = None
    for leg in route.get("legs") or []:
        for s in leg.get("steps") or []:
            nav = s.get("navigationInstruction") or {}
            text = str(nav.get("instructions") or "")
            start = ((s.get("startLocation") or {}).get("latLng")) or {}
            if "latitude" not in start:
                continue
            maneuver = _MANEUVERS.get(str(nav.get("maneuver") or ""), "continue-straight")
            name, ref = _road_of(text)
            step_path = decode_polyline((s.get("polyline") or {}).get("encodedPolyline") or "")
            step = {
                "maneuver": maneuver, "name": name or "", "ref": ref,
                "distance": int(s.get("distanceMeters") or 0),
                "bearing": _heading_after(step_path),
                "location": [float(start["longitude"]), float(start["latitude"])],
                "exit": None,
            }
            if maneuver.startswith("roundabout"):
                m = _EXIT.search(text)
                step["exit"] = int(m.group(1)) if m else None
            side = _ARRIVE_SIDE.search(text)
            arrive_side = side.group(1).lower() if side else None
            steps.append(step)
    end = path[-1]
    steps.append({"maneuver": f"arrive-{arrive_side}" if arrive_side else "arrive", "name": "", "ref": None,
                  "distance": 0, "bearing": 0.0, "location": [end[1], end[0]], "exit": None})
    duration = _seconds(route.get("duration"))
    free = _seconds(route.get("staticDuration")) or duration
    traffic = []
    for it in (route.get("travelAdvisory") or {}).get("speedReadingIntervals") or []:
        speed = _SPEEDS.get(str(it.get("speed") or ""))
        if speed:
            traffic.append([int(it.get("startPolylinePointIndex") or 0), int(it.get("endPolylinePointIndex") or 0), speed])
    return {
        "polyline": encoded, "distance_m": int(route.get("distanceMeters") or 0),
        "duration_s": round(duration), "free_flow_s": round(free), "delay_s": max(0, round(duration - free)),
        "label": str(route.get("description") or ""), "steps": steps, "traffic": traffic,
    }


_ROUTE_FIELDS = ",".join("routes." + f for f in (
    "duration", "staticDuration", "distanceMeters", "description", "polyline.encodedPolyline",
    "travelAdvisory.speedReadingIntervals", "legs.steps.distanceMeters", "legs.steps.startLocation",
    "legs.steps.polyline.encodedPolyline", "legs.steps.navigationInstruction"))


async def routes(key: str, origin: tuple[float, float], destination: tuple[float, float], *,
                 heading: Optional[float] = None, alternatives: bool = True, traffic: bool = True) -> list[dict]:
    """Driving routes (lat, lon) → (lat, lon) with the traffic of the moment, fastest first; [] when
    there is none. `heading` (degrees): the way the vehicle is moving, so the route starts that way.
    `traffic` False: the same roads without the traffic, billed by Google at its lowest price."""
    start: dict = {"location": {"latLng": {"latitude": origin[0], "longitude": origin[1]}}}
    if heading is not None and math.isfinite(heading):
        start["location"]["heading"] = int(round(heading)) % 360
    body = {
        "origin": start,
        "destination": {"location": {"latLng": {"latitude": destination[0], "longitude": destination[1]}}},
        "travelMode": "DRIVE", "routingPreference": "TRAFFIC_AWARE" if traffic else "TRAFFIC_UNAWARE",
        "computeAlternativeRoutes": bool(alternatives), "languageCode": "en", "units": "METRIC",
        "polylineQuality": "HIGH_QUALITY", "polylineEncoding": "ENCODED_POLYLINE",
    }
    fields = _ROUTE_FIELDS
    if traffic:
        body["extraComputations"] = ["TRAFFIC_ON_POLYLINE"]
    else:
        fields = ",".join(f for f in fields.split(",") if "travelAdvisory" not in f)
    data = await _call("routes", key, "POST", _ROUTES, json=body,
                       headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": fields})
    out = [r for r in (parse_route(x) for x in data.get("routes") or []) if r]
    return sorted(out, key=lambda r: r["duration_s"])
