# Road risk assessment (ARR)

The detailed road-risk analysis of the TOTAL Cameroun specification *Cahier des charges ARR* (2022,
`docs/Cahier De Charges ARR  2022.pdf`), built on the platform's own data. Console: **Road Risk
Assessment** (`/road-risk`, permission module `road_risk`). Backend: `backend/app/modules/m15_road_risk/`,
API `/road-risk`.

## What it does

| Specification | Module |
|---|---|
| §5.1.2 routes | The 19 routes are added on first use (stops = OpenStreetMap town centres; depots / ENEO sites to move to their gate). The team can add, edit and delete routes. |
| §5.1.3 data sheet (annex 1) | 51 criteria. Each criterion is filled automatically when the platform can measure it, otherwise by the analyst (field survey). |
| §5.1.4 sections | Homogeneous sections: road type, then surface, then winding, then built-up area; at least 6 km. The analyst can set their own cut points. |
| §5.1.5 section score (annex 3) | Demerit scoring: worst option = highest score. % = Σ scores ÷ Σ maxima of the criteria filled. Levels: < 25 % = 1, < 50 % = 2, < 75 % = 3, otherwise 4. |
| §5.1.6 route score (annex 4) | Σ(level × km) ÷ (4 × route km), using the same grid. |
| Road-book (annex 2) | Black spots (PK, observation, data types, closest dashcam photo). PDF in the annex 2 layout + annex 3 grids + annex 4 table; editable Excel workbook. |
| §4 preliminary analysis | 12 data rated 1 / 2 / 4, total ÷ 48 → A / B / C. |

## Routes tab: map and segments

- **New itinerary / change one**: a builder with a map — click the start, the stops between and the end (or
  search a place); points lettered A, B, C … (start green, end dark), draggable, renamable, reordered,
  removed, inserted between two others; the road through them routed as they go (`POST /road-risk/routes/preview`,
  nothing saved) with each leg's distance and time; name proposed from the stops; classification = a group
  of the route list (existing or new); *Validate the itinerary*.

- The map beside the route list shows **every route** (thin, in its level colour, grey when not computed;
  `GET /road-risk/routes/geometry`, the road through the stops cached until they change). A click selects one:
  its sections by level, its stops lettered A, B, C … in the order travelled, its black spots.
- **Segments** (the analyst's own stretches, A′ → B′): *New segment*, then two clicks on the route. Each end
  is placed on the route's line (km), named from the stops (A on a stop; A′, A″ … between A and B), editable.
  Saved per route and direction (`PATCH …/analysis` `segments`, the whole list), placed again on the line
  when the route is recomputed. A segment does not change the sections: it shows what lies inside it —
  - its **risk index**: the annex 4 formula on the km of the sections it covers, Σ(level × km) ÷ (4 × km),
    level by the same grid (provisional when a covered section is);
  - the sections covered (km covered, level), the black spots;
  - validated hazards (potholes, signs, parked vehicles, speed bumps), accident reports, fleet black spots,
    fleet exceptions by type (a fleet stretch partly inside counts for its share);
  - bends, series and bridges of the map; bends, series and bridges after a bend seen on the videos.

A level stays **provisional** until 60 % of the reference grid (the 26 criteria of the annex 3 example) is
filled. The platform measures mostly risk factors (junctions, villages, bridges) on its own; the favourable
criteria come from the field survey.

## Sources

- **OpenStreetMap**. This is the same `.osm.pbf` that OSRM routes on, mounted read-only in the API at `/osm`. It is
  extracted once into `/tmp/road_analysis/arr/arr_osm.sqlite` (uploads volume). The extraction starts
  automatically at API start when the file is missing, and again on demand with *What we measure → Update from
  the map file*. It takes about 4 minutes and about 1.2 GB of RAM for Cameroon. Provides:
  - road class, surface, lanes, width, lighting, speed limits, pavements;
  - bridges, tunnels, roundabouts, level crossings, junctions (T / Y / four-way);
  - villages, schools, markets, bus stops, crossings, building density.
- **Route geometry**: bend radius, deflection and direction; series of alternating bends. Turns at junctions
  (OSRM manoeuvres) are excluded.
- **Dashcam AI** (validated hazards within 40 m):
  - potholes give the surface condition;
  - traffic signs give vertical signage;
  - parked vehicles give shoulder use.
- **Fleet exceptions**: `m08_historical.path_risk` and its black spots of 150 m cells.
- **Community accident reports.**
- **Stretches filmed**: job track points.

## Black-spot rules (wording of the annex 2 road-book)

- *Virage dangereux et très aigu*: radius < 60 m, or turning more than 50° with a radius < 150 m.
- *Succession de virages de gauche à droite* (+ *traversant une agglomération*): ≥ 3 alternating bends of
  radius < 250 m, each ≤ 200 m after the previous one.
- *Pont immédiatement à la sortie d'un virage*: a bridge ≤ 100 m after a bend of radius < 200 m, in the
  direction of travel. Each direction is analysed on its own.
- *Pont à voie unique*: one lane, or narrower than 6 m.
- *Passage à niveau sans barrière*.
- *Nids de poule et chaussée fortement dégradée*: ≥ 3 validated potholes within 300 m.
- *Point d'accident*: accident reports.
- *Zone accidentogène*: fleet black spot.

Spots closer than 150 m are merged. The analyst can hide a spot, annotate it, or add their own (e.g.
*Sommet de côte sans visibilité*, until terrain heights are measured).

## Road analysis of the journey videos

Code: `road_events.py` (detection), `road_service.py` (storage, places), `workers/road_tasks.py` (runs again).

**When it runs**
- On every processed video, at the end of processing, while the file is still there.
- The upload page has a switch for it. Its default comes from settings `road_analysis.enabled_by_default` (on); cloud imports and streams use that default.
- *Jobs → job → Road analysis* shows whether it ran, how, what it found, and a **Run again** button.
- *Road Risk Assessment → Observed on videos → Analyse all past videos* runs it on every video not analysed yet.
- A run on a past video downloads the video again from its cloud source when possible, so pictures can be taken
  (shared OneDrive folders included). Otherwise it uses the stored positions and speeds only, and keeps the
  previous run's pictures of the events found again.
- *Re-measure all videos* runs the current detection again on every video from its stored positions, without
  downloading anything (minutes instead of hours); pictures of the places found again are kept, places found for
  the first time get pictures at the next analysis with the video.

**What a run does**
1. **Clean the positions** read from the overlay (one per second): drop misread jumps and spikes, merge the
   positions of a truck standing still (closer than 3 m, ≤ 3 km/h: their jitter is not a road), and cut the
   journey where the reading stops (a stop is not a gap).
2. **Snap them onto the road** (OSRM `/match`, 90 positions per request) and stitch the result into one continuous line. Junction turns are kept apart from bends.
   Positions the matching could not place are **routed** (OSRM `/route` from the matched position before to the
   one after, through them) instead of joined by straight lines: those lines zigzag between the road and
   positions read 10–20 m off it, and the zigzags measured as bends on straight roads (34 % of the bends of the
   first run). A routed gap longer than 1.5 × the positions' own path is another road and is not used.
3. **Find the events:**
   - bends of radius < 250 m: start, apex and end positions and video times; radius, angle, left/right; entry speed, lowest speed, sideways acceleration;
   - series of ≥ 3 alternating bends;
   - a bridge ≤ 100 m after a bend of radius < 200 m;
   - one view every km.
   - Discarded as reading or snapping errors: a bend turning more than 150°, or needing more than 0.6 g at the measured speed.
   - A bend taken at ≥ 0.3 g is flagged *abordé à vitesse élevée*.
4. **Check every bend on the mapped road** (OSRM `/route` from 100 m before to 50 m after it, through its
   apex): a bend the road does not have there is a reading error and is left out; a bend the road has is
   measured on the road (angle, radius, start / apex / end), its speeds still read on the video. A track not on
   any mapped road (new road, poor positions) keeps its measures and is flagged *Not on the map*. Series and
   bridges after a bend are built from the checked bends only.
5. **Take pictures**: approach, middle and exit for each event, one picture per view. They are stored under
   `detections/<job>/road/`, with where each was taken. Each event also keeps its road from 90 m before to
   40 m after it: the review map draws it (the place thick, the road before and after lighter) with the
   pictures numbered on it.
6. **Merge into places**: same kind, same direction (± 45°), within 50 m for bends, 100 m for bridges and 120 m for series. Each place keeps its passes, median speeds, highest acceleration and latest pictures.

**Review and use in the ARR**
- A person confirms or rejects each place in *Observed on videos*, from the list or from **View on map**: the
  place's road and pictures on the map, its measurements and passes, Confirm / Reject (undo in the message),
  Previous / Next or ← →. Pictures open in the in-app viewer (zoom, previous / next), never a new tab.
- The same video file processed twice (two jobs) is one pass of that video.
- The ARR analysis turns places that are not rejected into black spots, with their start/end interval, number of passes, measurements and approach picture.
- A rejected place removes the map-only black spot of the same kind at that spot.
- Each section gets the video picture closest to its middle, shown in the console and in the road-book.

## Still to build

- Turning rate measured from the images (phase B) to confirm bends where the positions are poor.
- Terrain heights and visibility distance from the images (phase C): gradients, crests without visibility, roadside drops, high banks.
- Detectors for guard rails, bridge parapets and chevron signs (phase D).
- Pothole model v2 (`degraded_road`): degraded sections with start, end, length and severity, and the
  damaged share per section.
- Pothole size categories.
- Dashcam traffic counts (density, slow / large vehicles, two-wheelers).
- Mobile road-book and field-survey form.

## Live map: the followed network

By default the live map shows the detections on the **followed network**: the national triangle
(Douala – Yaoundé – Bafoussam – Douala, N3 / N4 / N5, routed through Édéa, Bafia and Nkongsamba) and every
itinerary defined in the ARR (their segments lie on them), within 150 m. The network is drawn faintly under
the clusters. The other detections appear along a route searched (start → end) or a section chosen;
"All detections" shows everything. Users without the road-risk module get the triangle only. The ARR
segments are a layer of their own (card "ARR segments": list, levels, plotting a new one on a computed route).
