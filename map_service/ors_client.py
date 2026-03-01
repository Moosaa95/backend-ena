import os 
import requests

ORS_BASE = "https://api.openrouteservice.org"


class ORSClient:
    def __init__(self, api_key: str = None):
        self.api_key = api_key or os.getenv("ORS_API_KEY")
        self.headers = {
            "Authorization": self.api_key,
            "Content-Type": "application/json",
        }

    def geocode(self, place_name: str) -> dict:
        """Convert place name to {lat, lon, display_name}"""
        url = f"{ORS_BASE}/geocode/search"
        params = {
            "api_key": self.api_key,
            "text": place_name,
            "size": 1,
        }
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        data = resp.json()

        if not data["features"]:
            raise ValueError(f"Could not geocode: {place_name}")

        feature = data["features"][0]
        coords = feature["geometry"]["coordinates"]  # [lon, lat]
        return {
            "lon": coords[0],
            "lat": coords[1],
            "display_name": feature["properties"].get("label", place_name),
        }

    def get_route(self, coordinates: list) -> dict:
        """
        Get HGV route between coordinate pairs.
        coordinates: [[lon, lat], [lon, lat], ...]
        Returns: {distance_meters, duration_seconds, geometry (GeoJSON), leg_distances}
        """
        url = f"{ORS_BASE}/v2/directions/driving-hgv/geojson"
        payload = {
            "coordinates": coordinates,
            "instructions": True,
            "geometry": True,
        }
        resp = requests.post(url, json=payload, headers=self.headers, timeout=30)
        resp.raise_for_status()
        data = resp.json()

        feature = data["features"][0]
        props = feature.get("properties", {})
        summary = props.get("summary", {})
        segments = props.get("segments", [])

        # Calculate leg distances from segments
        leg_distances = [s.get("distance", 0) for s in segments] if segments else []

        # If no segments, use total distance split evenly
        if not leg_distances and len(coordinates) > 1:
            total = summary.get("distance", 0)
            n_legs = len(coordinates) - 1
            leg_distances = [total / n_legs] * n_legs

        return {
            "distance_meters": summary.get("distance", 0),
            "duration_seconds": summary.get("duration", 0),
            "geometry": feature.get("geometry", {}),  # GeoJSON LineString
            "leg_distances": leg_distances,
        }
