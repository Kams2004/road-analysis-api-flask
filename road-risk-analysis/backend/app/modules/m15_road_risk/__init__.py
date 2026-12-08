"""
Road risk assessment (ARR) — the detailed road-risk analysis of the TOTAL Cameroun specification
"Cahier des charges ARR" (2022, docs/Cahier De Charges ARR  2022.pdf), applied to routes
(itinéraires) with the platform's own data:

  criteria.py      annex 1 / 3: the data sheet (criteria, options, demerit scores) and the coverage
                   status of every criterion (measured / after pothole v2 / to build / field survey)
  geometry.py      bends (radius, direction, deflection) and series of bends from the route line
  osm_extract.py   OpenStreetMap extract (.pbf) → compact SQLite: roads + tags, bridges, junctions,
                   places, schools, markets, crossings, building density
  osm_index.py     the route matched on that SQLite, every 25 m (road tags, nearby features)
  analysis.py      per 500 m unit attributes → homogeneous sections (§5.1.4) → criteria filled
                   automatically → section score (§5.1.5, annex 3) → route score (§5.1.6, annex 4);
                   black spots (points noirs) by rule, as in the annex 2 road-book
  preliminary.py   §4: preliminary analysis (12 data, 1 / 2 / 4, % of 48 → A / B / C)
  service.py       database + OSRM + hazards / exceptions / community reports → analysis
  roadbook.py      deliverables (§6): road-book PDF (annex 2 layout + annex 3 grids + annex 4) and
                   the editable Excel workbook
"""
