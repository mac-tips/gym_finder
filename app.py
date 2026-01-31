import math
import re
from dataclasses import dataclass
from typing import List, Dict, Any, Tuple, Optional

import requests
from flask import Flask, render_template, request

app = Flask(__name__)

# --- Simple safety: identify your app to public OSM services (recommended) ---
DEFAULT_HEADERS = {
    "User-Agent": "GymFinderFlask/1.0 (contact: macrosoftplayz@gmail.com)"
}

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"


@dataclass
class GymResult:
    name: str
    lat: float
    lon: float
    address: str
    website: str
    phone: str
    tags: Dict[str, Any]
    score: int
    matched: List[str]


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    # Earth radius in miles
    R = 3958.7613
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def normalize(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def split_keywords(raw: str) -> List[str]:
    # Allow comma-separated or newline-separated input
    if not raw:
        return []
    parts = re.split(r"[,\n]+", raw)
    return [normalize(p) for p in parts if normalize(p)]


def geocode_location(query: str) -> Tuple[float, float, str]:
    params = {"q": query, "format": "json", "limit": 1}
    r = requests.get(NOMINATIM_URL, params=params, headers=DEFAULT_HEADERS, timeout=20)
    r.raise_for_status()
    data = r.json()
    if not data:
        raise ValueError("Could not geocode that location. Try a more specific address or city + state.")
    lat = float(data[0]["lat"])
    lon = float(data[0]["lon"])
    display_name = data[0].get("display_name", query)
    return lat, lon, display_name


def build_overpass_query(lat: float, lon: float, radius_m: int) -> str:
    # Find gyms / fitness centers nearby
    # Includes: leisure=fitness_centre, amenity=gym, sport=fitness
    # We request nodes, ways, relations; Overpass returns center coords for ways/relations when out center is used.
    return f"""
    [out:json][timeout:25];
    (
      node(around:{radius_m},{lat},{lon})["amenity"="gym"];
      way(around:{radius_m},{lat},{lon})["amenity"="gym"];
      relation(around:{radius_m},{lat},{lon})["amenity"="gym"];

      node(around:{radius_m},{lat},{lon})["leisure"="fitness_centre"];
      way(around:{radius_m},{lat},{lon})["leisure"="fitness_centre"];
      relation(around:{radius_m},{lat},{lon})["leisure"="fitness_centre"];

      node(around:{radius_m},{lat},{lon})["sport"="fitness"];
      way(around:{radius_m},{lat},{lon})["sport"="fitness"];
      relation(around:{radius_m},{lat},{lon})["sport"="fitness"];
    );
    out center tags;
    """


def fetch_gyms(lat: float, lon: float, radius_m: int) -> List[Dict[str, Any]]:
    query = build_overpass_query(lat, lon, radius_m)
    r = requests.post(OVERPASS_URL, data=query.encode("utf-8"), headers=DEFAULT_HEADERS, timeout=40)
    r.raise_for_status()
    data = r.json()
    return data.get("elements", [])


def element_coords(el: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    if el.get("type") == "node":
        return el.get("lat"), el.get("lon")
    # ways/relations use 'center'
    center = el.get("center")
    if center:
        return center.get("lat"), center.get("lon")
    return None


def format_address(tags: Dict[str, Any]) -> str:
    # Build a best-effort address from OSM tags
    parts = []
    for k in ["addr:housenumber", "addr:street"]:
        if tags.get(k):
            parts.append(tags[k])
    line1 = " ".join(parts).strip()
    city = tags.get("addr:city") or ""
    state = tags.get("addr:state") or ""
    postcode = tags.get("addr:postcode") or ""
    line2 = " ".join([p for p in [city, state, postcode] if p]).strip()
    if line1 and line2:
        return f"{line1}, {line2}"
    return line1 or line2 or tags.get("address", "") or ""


def score_gym(tags: Dict[str, Any], name: str, must_have: List[str], nice_to_have: List[str]) -> Tuple[int, List[str], bool]:
    # Score by keyword matches in name + description-like tags
    haystack_parts = [
        name,
        tags.get("description", ""),
        tags.get("brand", ""),
        tags.get("operator", ""),
        tags.get("name", ""),
        tags.get("note", ""),
        tags.get("website", ""),
    ]
    haystack = normalize(" ".join(haystack_parts))

    matched = []
    score = 0

    # Must-have keywords: all must appear somewhere
    for kw in must_have:
        if kw and kw not in haystack:
            return 0, [], False

    # If we get here, must-have satisfied
    for kw in must_have:
        if kw:
            matched.append(kw)
            score += 5  # weight must-haves higher

    for kw in nice_to_have:
        if kw and kw in haystack:
            matched.append(kw)
            score += 2

    # Small bonus if has website/phone
    if tags.get("website"):
        score += 1
    if tags.get("phone") or tags.get("contact:phone"):
        score += 1

    return score, matched, True


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/search", methods=["POST"])
def search():
    location = request.form.get("location", "").strip()
    radius_miles = float(request.form.get("radius_miles", "5") or "5")
    must_have_raw = request.form.get("must_have", "")
    nice_to_have_raw = request.form.get("nice_to_have", "")
    min_score = int(request.form.get("min_score", "0") or "0")
    max_results = int(request.form.get("max_results", "25") or "25")

    if not location:
        return render_template("index.html", error="Please enter a location for looking for a gym (city/state or an address).")

    must_have = split_keywords(must_have_raw)
    nice_to_have = split_keywords(nice_to_have_raw)

    try:
        lat, lon, display_loc = geocode_location(location)
        radius_m = int(radius_miles * 1609.344)
        elements = fetch_gyms(lat, lon, radius_m)

        results: List[GymResult] = []
        seen = set()

        for el in elements:
            tags = el.get("tags", {}) or {}
            name = tags.get("name") or tags.get("brand") or "Unnamed gym"
            coords = element_coords(el)
            if not coords:
                continue

            glat, glon = coords
            dist = haversine_miles(lat, lon, glat, glon)

            # Prevent duplicates by name+rounded coords
            key = (normalize(name), round(glat, 5), round(glon, 5))
            if key in seen:
                continue
            seen.add(key)

            score, matched, ok = score_gym(tags, name, must_have, nice_to_have)
            if not ok:
                continue
            if score < min_score:
                continue

            address = format_address(tags)
            website = tags.get("website") or tags.get("contact:website") or ""
            phone = tags.get("phone") or tags.get("contact:phone") or ""

            # Add distance into tags for display
            tags_for_display = dict(tags)
            tags_for_display["_distance_miles"] = round(dist, 2)

            results.append(
                GymResult(
                    name=name,
                    lat=glat,
                    lon=glon,
                    address=address,
                    website=website,
                    phone=phone,
                    tags=tags_for_display,
                    score=score,
                    matched=matched,
                )
            )

        # Sort by score desc, then distance asc
        results.sort(key=lambda r: (-r.score, r.tags.get("_distance_miles", 9999)))

        results = results[:max_results]

        return render_template(
            "results.html",
            location=display_loc,
            center_lat=lat,
            center_lon=lon,
            radius_miles=radius_miles,
            must_have=must_have,
            nice_to_have=nice_to_have,
            min_score=min_score,
            results=results,
        )

    except Exception as e:
        return render_template("index.html", error=str(e))


if __name__ == "__main__":
    app.run(debug=True)