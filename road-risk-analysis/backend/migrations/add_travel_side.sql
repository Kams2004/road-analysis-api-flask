-- Direction of traffic a hazard concerns (app.modules.m06_hazards.travel_side).
-- Applied automatically at start-up (app/core/db/upgrade.py, TRAVEL_SIDE_STATEMENTS); kept here for review.
ALTER TABLE detections ADD COLUMN IF NOT EXISTS travel_heading DOUBLE PRECISION;    -- course of the recording vehicle at the frame, degrees
ALTER TABLE detections ADD COLUMN IF NOT EXISTS lateral_offset_m DOUBLE PRECISION;  -- object right (+) / left (-) of the camera axis, metres
ALTER TABLE detections ADD COLUMN IF NOT EXISTS road_divided BOOLEAN;               -- opposite direction on a separate carriageway (NULL: not known)
-- Existing rows: python -m app.modules.m06_hazards.travel_side --apply
