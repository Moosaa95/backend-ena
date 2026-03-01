import os
# CONSTANTS
MAX_DRIVING_PER_SHIFT = float(os.getenv("MAX_DRIVING_PER_SHIFT", 11.0))        # §395.3(a)(3)
DRIVING_WINDOW = float(os.getenv("DRIVING_WINDOW", 14.0))               # §395.3(a)(2) - from first on-duty
MIN_REST_BETWEEN_SHIFTS = float(os.getenv("MIN_REST_BETWEEN_SHIFTS", 10.0))      # §395.3(a)(1)
BREAK_AFTER_CUMULATIVE_DRIVING = float(os.getenv("BREAK_AFTER_CUMULATIVE_DRIVING", 8.0))  # §395.3(a)(3)(ii)
BREAK_DURATION = float(os.getenv("BREAK_DURATION", 0.5))                # 30-minute break minimum
MAX_CYCLE_HOURS = float(os.getenv("MAX_CYCLE_HOURS", 70.0))              # §395.3(b) - 70hr/8-day
CYCLE_RESTART_REST = float(os.getenv("CYCLE_RESTART_REST", 34.0))           # §395.3(c)(1)
FUEL_INTERVAL_MILES = float(os.getenv("FUEL_INTERVAL_MILES", 1000.0))        # Assessment assumption
PICKUP_DROPOFF_DURATION = float(os.getenv("PICKUP_DROPOFF_DURATION", 1.0))       # Assessment assumption
FUEL_STOP_DURATION = float(os.getenv("FUEL_STOP_DURATION", 0.5))      


class HOSState:
    def __init__(self, cycle_hours_used:float = 0.0):
        self.clock = 0.0               # Absolute hours from trip start
        self.shift_start = None        # When current shift started (for 14-hr window)
        self.shift_driving = 0.0       # Driving hours in current shift (resets after 10hr rest)
        self.cumulative_driving = 0.0  # Driving since last 30-min break (resets at break)
        self.cycle_hours = cycle_hours_used  # Rolling 70hr cycle total
        self.miles_since_fuel = 0.0    # Miles since last fuel stop

    @property
    def window_remaining(self):
        """Hours left in the 14-hour driving window"""
        if self.shift_start is None:
            return DRIVING_WINDOW
        return max(0, DRIVING_WINDOW - (self.clock - self.shift_start))
    
    @property
    def driving_remaining(self):
        """Hours of driving left before 11-hour limit"""
        return max(0, MAX_DRIVING_PER_SHIFT - self.shift_driving)

    @property
    def cycle_remaining(self):
        """Hours left in 70-hour cycle"""
        return max(0, MAX_CYCLE_HOURS - self.cycle_hours)

    @property
    def break_needed(self):
        """True if 30-min break is required before more driving"""
        return self.cumulative_driving >= BREAK_AFTER_CUMULATIVE_DRIVING

    @property
    def can_drive(self):
        return (
            self.driving_remaining > 0 and
            self.window_remaining > 0 and
            self.cycle_remaining > 0 and
            not self.break_needed
        )


class HOSScheduler:
    def __init__(self, cycle_hours_used: float = 0.0):
        self.state = HOSState(cycle_hours_used)
        self.segments = []  # Final schedule segments

    def add_segment(self, status: str, duration: float, location: str,
                    miles: float = 0, description: str = ""):
        """Add a time segment to the schedule"""
        start = self.state.clock
        end = start + duration

        self.segments.append({
            "status": status,       # 'driving', 'on_duty', 'off_duty', 'sleeper'
            "start_hour": start,    # Absolute hours from trip start
            "end_hour": end,
            "location": location,
            "miles": miles,
            "description": description,
        })

        self.state.clock = end

        # Update state counters
        if status == "driving":
            self.state.shift_driving += duration
            self.state.cumulative_driving += duration
            self.state.cycle_hours += duration
            self.state.miles_since_fuel += miles
        elif status in ("on_duty", "on_duty_not_driving"):
            self.state.cycle_hours += duration
            # A consecutive ≥30-min on-duty break resets cumulative driving
            if duration >= BREAK_DURATION:
                self.state.cumulative_driving = 0.0
        elif status in ("off_duty", "sleeper"):
            if duration >= MIN_REST_BETWEEN_SHIFTS:
                # Full rest resets shift counters
                self.state.shift_start = None
                self.state.shift_driving = 0.0
                self.state.cumulative_driving = 0.0

    def _start_shift(self, location: str):
        """Mark shift start if not already started"""
        if self.state.shift_start is None:
            self.state.shift_start = self.state.clock

    def _take_mandatory_rest(self, location: str):
        """Insert 10-hour rest break"""
        self.add_segment("sleeper", MIN_REST_BETWEEN_SHIFTS, location,
                         description="Mandatory 10hr rest")

    def _take_break(self, location: str):
        """Insert 30-minute break (satisfies 8hr cumulative driving rule)"""
        self.add_segment("off_duty", BREAK_DURATION, location,
                         description="30-min required break")

    def schedule_trip(self, segments_in: list) -> list:
        """
        Main scheduling loop.
        segments_in: list of dicts with {type, location, miles, duration_override}
          type: 'pickup', 'dropoff', 'fuel', 'drive'
        """
        for seg in segments_in:
            seg_type = seg["type"]
            location = seg["location"]
            miles = seg.get("miles", 0)

            if seg_type in ("pickup", "dropoff"):
                self._handle_stop(location, PICKUP_DROPOFF_DURATION, seg_type)

            elif seg_type == "fuel":
                self._handle_stop(location, FUEL_STOP_DURATION, "fuel")
                self.state.miles_since_fuel = 0.0

            elif seg_type == "drive":
                self._handle_drive_segment(miles, location, seg.get("next_location", location))

        return self.segments

    def _handle_stop(self, location: str, duration: float, stop_type: str):
        """Handle a non-driving stop (pickup, dropoff, fuel)"""
        # Check cycle before going on duty
        if self.state.cycle_remaining < duration:
            self._take_mandatory_rest(location)

        self._start_shift(location)

        # Check 14-hr window
        if self.state.window_remaining < duration:
            self._take_mandatory_rest(location)
            self._start_shift(location)

        self.add_segment("on_duty", duration, location,
                         description=f"{stop_type.capitalize()} stop")

    def _handle_drive_segment(self, total_miles: float, from_loc: str, to_loc: str):
        """
        Handle a driving segment, splitting as needed for HOS limits.
        Speed assumption: 55 mph average for trucking
        """
        SPEED_MPH = 55.0
        remaining_miles = total_miles
        current_loc = from_loc

        while remaining_miles > 0:
            # Check if we need a rest before we can drive at all
            if not self.state.can_drive:
                if self.state.break_needed and not (
                    self.state.driving_remaining <= 0 or self.state.window_remaining <= 0
                ):
                    self._take_break(current_loc)
                else:
                    self._take_mandatory_rest(current_loc)
                    self._start_shift(current_loc)

            # Check cycle hours
            if self.state.cycle_remaining <= 0:
                self._take_mandatory_rest(current_loc)
                self._start_shift(current_loc)

            # Start shift if needed
            self._start_shift(current_loc)

            # How far can we drive before needing to stop?
            # Limit by: driving hours, window, cumulative break, cycle, fuel
            max_drive_hours = min(
                self.state.driving_remaining,
                self.state.window_remaining,
                (BREAK_AFTER_CUMULATIVE_DRIVING - self.state.cumulative_driving)
                    if not self.state.break_needed else 0,
                self.state.cycle_remaining,
            )

            if max_drive_hours <= 0:
                self._take_mandatory_rest(current_loc)
                self._start_shift(current_loc)
                continue

            # Miles we can cover before next HOS event
            max_drive_miles = max_drive_hours * SPEED_MPH

            # Also check fuel interval
            fuel_remaining = FUEL_INTERVAL_MILES - self.state.miles_since_fuel
            drive_miles = min(remaining_miles, max_drive_miles, fuel_remaining)
            drive_hours = drive_miles / SPEED_MPH

            # Determine next location description
            progress = 1.0 - (remaining_miles - drive_miles) / total_miles
            next_loc = to_loc if drive_miles >= remaining_miles else f"En route ({current_loc} → {to_loc})"

            self.add_segment("driving", drive_hours, current_loc,
                             miles=drive_miles,
                             description=f"Driving to {to_loc}")

            remaining_miles -= drive_miles
            current_loc = next_loc

            # Insert fuel stop if needed
            if self.state.miles_since_fuel >= FUEL_INTERVAL_MILES and remaining_miles > 0:
                self._handle_stop(current_loc, FUEL_STOP_DURATION, "fuel")
                self.state.miles_since_fuel = 0.0

        return self.segments