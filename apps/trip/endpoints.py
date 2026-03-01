import math
from datetime import datetime, timedelta
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import AllowAny
from apps.trip.serializers import TripInputSerializer
from map_service.ors_client import ORSClient
from hos_engine.hos_scheduler import HOSScheduler, FUEL_INTERVAL_MILES


METERS_TO_MILES = 0.000621371
SPEED_MPH = 55.0


class PlanTripEndpoint(APIView):
    permission_classes = [AllowAny]
    """
    POST /api/trip/plan/
    Takes current_location, pickup_location, dropoff_location, current_cycle_used
    Returns route, schedule, stops, and daily log data.
    """

    def post(self, request):
        serializer = TripInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        ors = ORSClient()

        # 1. Geocode all locations
        try:
            current = ors.geocode(data["current_location"])
            pickup = ors.geocode(data["pickup_location"])
            dropoff = ors.geocode(data["dropoff_location"])
        except Exception as e:
            return Response(
                {"status": False, "message": f"Geocoding error: {str(e)}", "data": None},
                status=status.HTTP_400_BAD_REQUEST,
            )

        locations = [current, pickup, dropoff]
        print(locations)
        coords = [[loc["lon"], loc["lat"]] for loc in locations]

        # 2. Get route
        try:
            route = ors.get_route(coords)
        except Exception as e:
            return Response(
                {"status": False, "message": f"Routing error: {str(e)}", "data": None},
                status=status.HTTP_400_BAD_REQUEST,
            )

        total_distance_miles = route["distance_meters"] * METERS_TO_MILES

        # 3. Build raw segment list for HOS scheduler
        # Leg 1: current → pickup, Leg 2: pickup → dropoff
        leg_distances = route.get("leg_distances", [])
        if len(leg_distances) >= 2:
            leg1_miles = leg_distances[0] * METERS_TO_MILES
            leg2_miles = leg_distances[1] * METERS_TO_MILES
        else:
            leg1_miles = total_distance_miles * 0.3
            leg2_miles = total_distance_miles * 0.7

        raw_segments = []

        # Drive: current → pickup
        raw_segments.append({
            "type": "drive",
            "location": current["display_name"],
            "miles": leg1_miles,
            "next_location": pickup["display_name"],
        })

        # Pickup stop
        raw_segments.append({
            "type": "pickup",
            "location": pickup["display_name"],
        })

        # Drive: pickup → dropoff (split by fuel stops)
        remaining_miles = leg2_miles
        current_drive_loc = pickup["display_name"]

        while remaining_miles > 0:
            drive_chunk = min(remaining_miles, FUEL_INTERVAL_MILES)
            is_last = (remaining_miles - drive_chunk) <= 0

            raw_segments.append({
                "type": "drive",
                "location": current_drive_loc,
                "miles": drive_chunk,
                "next_location": dropoff["display_name"],
            })

            remaining_miles -= drive_chunk

            if not is_last and remaining_miles > 0:
                raw_segments.append({
                    "type": "fuel",
                    "location": f"Fuel stop en route to {dropoff['display_name']}",
                })

        # Dropoff stop
        raw_segments.append({
            "type": "dropoff",
            "location": dropoff["display_name"],
        })

        # 4. Run HOS scheduler
        scheduler = HOSScheduler(cycle_hours_used=data["current_cycle_used"])
        schedule = scheduler.schedule_trip(raw_segments)

        # 5. Build daily logs from schedule
        daily_logs = self._build_daily_logs(schedule)

        # 6. Build stop markers for map
        stops = self._build_stops(schedule, locations)

        return Response({
            "status": True,
            "message": "Trip planned successfully",
            "data": {
                "route": {
                    "geometry": route["geometry"],
                    "total_distance_miles": round(total_distance_miles, 1),
                    "total_duration_hours": round(route["duration_seconds"] / 3600, 1),
                },
                "locations": {
                    "current": current,
                    "pickup": pickup,
                    "dropoff": dropoff,
                },
                "schedule": schedule,
                "daily_logs": daily_logs,
                "stops": stops,
            },
        })

    def _build_daily_logs(self, schedule):
        """
        Group schedule segments into 24-hour day logs.
        Each day gets a list of status changes with start/end hours (0-24).
        """
        if not schedule:
            return []

        total_trip_hours = schedule[-1]["end_hour"]
        num_days = math.ceil(total_trip_hours / 24) or 1

        daily_logs = []
        for day_idx in range(num_days):
            day_start = day_idx * 24
            day_end = day_start + 24

            day_segments = []
            total_miles = 0

            for seg in schedule:
                seg_start = seg["start_hour"]
                seg_end = seg["end_hour"]

                # Skip segments fully outside this day
                if seg_end <= day_start or seg_start >= day_end:
                    continue

                # Clip segment to this day
                clipped_start = max(seg_start - day_start, 0)
                clipped_end = min(seg_end - day_start, 24)

                day_segments.append({
                    "status": seg["status"],
                    "start_hour": round(clipped_start, 2),
                    "end_hour": round(clipped_end, 2),
                    "location": seg["location"],
                    "description": seg["description"],
                })

                if seg["status"] == "driving":
                    # Proportional miles for clipped segment
                    full_duration = seg_end - seg_start
                    clipped_duration = clipped_end - clipped_start
                    if full_duration > 0:
                        proportion = clipped_duration / full_duration
                        total_miles += seg.get("miles", 0) * proportion

            # Build remarks (duty status changes)
            remarks = []
            for s in day_segments:
                remarks.append(f"{self._hour_to_time(s['start_hour'])}: "
                             f"{s['status'].replace('_', ' ').title()} - {s['location']}")

            # Calculate total hours by status
            status_totals = {"off_duty": 0, "sleeper": 0, "driving": 0, "on_duty": 0}
            covered = 0
            for s in day_segments:
                duration = s["end_hour"] - s["start_hour"]
                key = s["status"] if s["status"] in status_totals else "on_duty"
                status_totals[key] += duration
                covered += duration

            # Fill remaining time as off-duty
            status_totals["off_duty"] += (24 - covered)

            daily_logs.append({
                "day": day_idx + 1,
                "segments": day_segments,
                "total_miles": round(total_miles, 1),
                "remarks": remarks,
                "totals": {k: round(v, 2) for k, v in status_totals.items()},
            })

        return daily_logs

    def _build_stops(self, schedule, locations):
        """Build map-ready stop markers from schedule."""
        stops = []
        seen_types = set()

        for seg in schedule:
            desc = seg.get("description", "").lower()
            if "pickup" in desc:
                stop_type = "pickup"
            elif "dropoff" in desc:
                stop_type = "dropoff"
            elif "fuel" in desc:
                stop_type = "fuel"
            elif "rest" in desc or "10hr" in desc:
                stop_type = "rest"
            elif "break" in desc:
                stop_type = "break"
            else:
                continue

            stops.append({
                "type": stop_type,
                "location": seg["location"],
                "start_hour": seg["start_hour"],
                "end_hour": seg["end_hour"],
                "description": seg["description"],
            })

        return stops

    @staticmethod
    def _hour_to_time(hour):
        """Convert fractional hour to HH:MM format."""
        h = int(hour)
        m = int((hour - h) * 60)
        period = "AM" if h < 12 else "PM"
        display_h = h % 12 or 12
        return f"{display_h}:{m:02d} {period}"
