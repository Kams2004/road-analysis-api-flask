"""
Deliverables (§6 of the specification): the road-book of a route in one direction.

PDF   1. header (axe, itinéraire, length, appreciation, summary: sections / black spots / bridges)
         and the general observation — as the annex 2 example;
      2. the road-book table (annex 2): per section its %, level and appreciation, then each black
         spot: order number, PK (km), data types concerned (infrastructure, users, surroundings,
         traffic, accidents), observation, photo (closest dashcam picture);
      3. one scoring grid per section (annex 3): criterion, value kept, score / maximum, source;
         total, %, level;
      4. the route rating (annex 4): level × km per section, Σ, %, route level;
      5. the §4 preliminary analysis when filled in; the method and data sources.
XLSX  the same content in editable sheets (Synthèse, Tronçons, Grilles, Points noirs, Critères).
"""
from __future__ import annotations

import io
from datetime import datetime
from typing import Dict, Optional

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.modules.m14_reports.pdf import (BRAND, GRID, INK, MUTED, SOFT, S_BODY, S_CELL, S_H2, S_HEAD, S_SMALL,
                                         S_SUB, S_TITLE, LinkedImage, para_text, preview_jpeg)
from app.modules.m15_road_risk import criteria as K
from app.modules.m15_road_risk import segments as SEG
from app.modules.m15_road_risk import preliminary as PR

LEVEL_COLOURS = {1: "#16a34a", 2: "#f59e0b", 3: "#f97316", 4: "#dc2626"}
LEVEL_TINTS = {1: "#dcfce7", 2: "#fef3c7", 3: "#ffedd5", 4: "#fee2e2"}
CAT_SHORT = [("infrastructure", "Infra."), ("users", "Usagers"), ("environment", "Env."), ("traffic", "Trafic"),
             ("accidents", "Accid./PN")]
MARGIN = 12 * mm
W = A4[0] - 2 * MARGIN


SPAN_ROWS = 6                     # road-book table: a section's merged cells cover at most this many rows


def _p(text, style=S_CELL):
    return Paragraph(para_text(text), style)


def _lv(level: Optional[int]) -> str:
    return K.LEVEL_LABELS[level]["fr"] if level else "—"


def _pct(x: Optional[float]) -> str:
    return f"{x * 100:.2f} %".replace(".", ",") if x is not None else "—"


def _table(rows, widths, head_rows=1, style_extra=()):
    t = Table(rows, colWidths=[w * W for w in widths], repeatRows=head_rows)
    t.setStyle(TableStyle(([("BACKGROUND", (0, 0), (-1, head_rows - 1), BRAND)] if head_rows else []) + [
        ("GRID", (0, 0), (-1, -1), 0.4, GRID),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        *style_extra]))
    return t


def _itinerary(route, direction: str) -> str:
    stops = [s.get("label") or f"{s['lat']:.4f}, {s['lon']:.4f}" for s in (route.stops or [])]
    if direction == "reverse":
        stops = stops[::-1]
    return " – ".join(stops)


def pdf(route, analysis, pre=None, images: Optional[Dict[str, bytes]] = None, web_base: str = "") -> bytes:
    res = analysis.result
    images = images or {}
    direction = analysis.direction
    rs = res["route_score"]
    spots = [s for s in res["black_spots"] if not s.get("hidden")]
    by_id = {s["id"]: s for s in spots}
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN, topMargin=MARGIN,
                            bottomMargin=14 * mm, title=f"ARR – {route.name}", author="CAMTRACK VIASafe")
    story: list = []

    # 1. header
    story.append(_p("ANALYSE DÉTAILLÉE DU RISQUE ROUTIER", S_TITLE))
    story.append(_p(f"Road-book · sens {'retour' if direction == 'reverse' else 'aller'} · calculé le "
                    f"{(analysis.computed_at or datetime.utcnow()):%d/%m/%Y %H:%M} UTC", S_SUB))
    story.append(Spacer(1, 4 * mm))
    head = [
        [_p(f"<b>Axe :</b> {route.name}"), _p("<b>Récapitulatifs</b>")],
        [_p(f"<b>Itinéraire :</b> {_itinerary(route, direction)}"), _p(f"Tronçons : {len(res['sections'])}")],
        [_p(f"<b>Longueur :</b> {res['length_km']:.0f} km"), _p(f"Points noirs : {len(spots)}")],
        [_p(f"<b>Appréciation :</b> {_lv(rs.get('level'))} ({_pct(rs.get('pct'))})"
            + (" — provisoire" if rs.get("provisional") else "")), _p(f"Ponts : {len(res.get('bridges', []))}")],
    ]
    # Paragraph markup: the helper escapes text, so bold is applied with a style instead
    head = [[Paragraph(c.text.replace("&lt;b&gt;", "<b>").replace("&lt;/b&gt;", "</b>"), S_CELL) for c in r] for r in head]
    t = Table(head, colWidths=[0.7 * W, 0.3 * W])
    t.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.6, INK), ("BOX", (1, 0), (1, -1), 0.6, INK),
                           ("BACKGROUND", (1, 0), (1, 0), SOFT), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    story.append(t)
    story.append(Spacer(1, 3 * mm))
    obs = analysis.observation or res.get("observation") or ""
    story.append(Paragraph("<b>Observation :</b> " + para_text(obs), S_BODY))
    story.append(Spacer(1, 4 * mm))

    # 2. road-book table (annex 2)
    story.append(_p("Road-book : tronçons et points noirs", S_H2))
    hdr = [_p(x, S_HEAD) for x in ("N° tronçon", "% tronçon", "Niveau", "Appréciation", "N° PN", "PK (km)")] + \
          [_p(s, S_HEAD) for _, s in CAT_SHORT] + [_p("Observations", S_HEAD), _p("Photo", S_HEAD)]
    widths = [0.11, 0.065, 0.045, 0.075, 0.04, 0.05, 0.04, 0.045, 0.035, 0.04, 0.05, 0.2, 0.2]
    rows = [hdr]
    styles = []
    order = 0
    for sec in res["sections"]:
        first = len(rows)
        mine = [by_id[i] for i in sec["black_spots"] if i in by_id]
        sec_cell = _p(f"Tronçon {sec['index']}<br/>km {sec['from_km']:.1f} – {sec['to_km']:.1f}<br/>"
                      f"({sec['start'][0]:.5f} ; {sec['start'][1]:.5f})".replace("&lt;br/&gt;", "<br/>"))
        sec_cell = Paragraph(sec_cell.text.replace("&lt;br/&gt;", "<br/>"), S_CELL)
        lv = sec.get("level")
        group_start = first
        for k, s in enumerate(mine or [None]):
            # the section's cells span at most SPAN_ROWS rows: a merged block cannot break across pages, and a
            # section with dozens of black spots (photos) would be taller than a page
            if k and k % SPAN_ROWS == 0:
                for col in range(4):
                    styles.append(("SPAN", (col, group_start), (col, len(rows) - 1)))
                if lv:
                    styles.append(("BACKGROUND", (2, group_start), (3, len(rows) - 1), colors.HexColor(LEVEL_TINTS[lv])))
                group_start = len(rows)
            if s is None:
                line = ["", "", "", "", "—", "", "", "", "", "", "", _p("Aucun point noir relevé"), ""]
            else:
                order += 1
                photo: object = ""
                img = images.get(s["id"])
                if img:
                    prev = preview_jpeg(img, 420)
                    if prev:
                        photo = LinkedImage(prev[0], prev[1], prev[2], 0.2 * W - 6, 26 * mm, None)
                iv = s.get("interval")
                text = s["label"] + (f"\n{s['note']}" if s.get("note") else "") + \
                    (f"\nDe PK {iv['from_km']:.2f} à {iv['to_km']:.2f} ({iv['start'][0]:.5f} ; {iv['start'][1]:.5f} → "
                     f"{iv['end'][0]:.5f} ; {iv['end'][1]:.5f})" if iv else
                     f"\n({s['latitude']:.5f} ; {s['longitude']:.5f})") + \
                    (f"\nVu sur {s['passes']} passage(s) vidéo" if s.get("passes") else "")
                line = ["", "", "", "", str(order), f"{s['km']:.1f}"] + \
                       ["X" if c in s["categories"] else "" for c, _ in CAT_SHORT] + [_p(text), photo]
            if k % SPAN_ROWS == 0:
                line[0] = sec_cell if k == 0 else _p(f"Tronçon {sec['index']} (suite)")
                line[1] = _pct(sec.get("pct")) if sec.get("max") else "—"
                line[2] = str(lv or "—")
                line[3] = _p(_lv(lv))
            rows.append([x if not isinstance(x, str) else _p(x) for x in line])
        last = len(rows) - 1
        if last > group_start:
            for col in range(4):
                styles.append(("SPAN", (col, group_start), (col, last)))
        if lv:
            styles.append(("BACKGROUND", (2, group_start), (3, last), colors.HexColor(LEVEL_TINTS[lv])))
    story.append(_table(rows, widths, style_extra=styles))

    # 3. section grids (annex 3)
    cats = {c.key: c.category for c in K.CRITERIA}
    for sec in res["sections"]:
        story.append(PageBreak())
        story.append(_p(f"Tronçon {sec['index']} — grille de cotation", S_H2))
        meta = (f"km de début {sec['from_km']:.1f} · km de fin {sec['to_km']:.1f} · longueur "
                f"{sec['length_km']:.1f} km" + (f" · {sec['road']}" if sec.get("road") else "") +
                (f" · localités : {', '.join(sec['places'][:8])}{' …' if len(sec['places']) > 8 else ''}"
                 if sec.get("places") else "") +
                f" · filmé {sec.get('filmed', 0) * 100:.0f} %")
        story.append(_p(meta, S_SMALL))
        story.append(Spacer(1, 2 * mm))
        pic = images.get(f"section-{sec['index']}")
        if pic:
            prev = preview_jpeg(pic, 900)
            if prev:
                story.append(LinkedImage(prev[0], prev[1], prev[2], 0.6 * W, 52 * mm, None))
                story.append(_p(f"Vue du tronçon (vidéo, PK {sec['photo']['km']:.1f})", S_SMALL))
                story.append(Spacer(1, 2 * mm))
        missing = 0
        for cat in K.CATEGORIES:
            rows = [[_p(K.CATEGORY_LABELS[cat]["fr"], S_HEAD), _p("Critère retenu", S_HEAD),
                     _p("Cotation", S_HEAD), _p("Max", S_HEAD), _p("Source / constat", S_HEAD)]]
            for c in K.CRITERIA:
                if cats[c.key] != cat:
                    continue
                v = sec["values"].get(c.key) or {}
                sc = c.score(v.get("value"))
                if sc is None:
                    missing += 1
                    continue
                opt = next(o.fr for o in c.options if o.code == v["value"])
                src = "Analyste" + (f" : {v['note']}" if v.get("note") else "") if v.get("overridden") else \
                    (v.get("evidence") or c.source) + (" (à vérifier)" if v.get("check") else "")
                rows.append([_p(c.fr), _p(opt), _p(str(sc)), _p(str(c.max)), _p(src, S_SMALL)])
            if len(rows) > 1:
                story.append(_table(rows, [0.22, 0.28, 0.07, 0.06, 0.37]))
                story.append(Spacer(1, 2 * mm))
        tot = [[_p("TOTAL"), _p(str(sec.get("total", 0))), _p(str(sec.get("max", 0)))],
               [_p("%"), _p(_pct(sec.get("pct")) if sec.get("max") else "—"), _p("")],
               [_p("Cotation du tronçon / niveau de risque"),
                _p(f"{_lv(sec.get('level'))}" + (" (provisoire)" if sec.get("provisional") else "")),
                _p(str(sec.get("level") or "—"))]]
        story.append(KeepTogether([_table(tot, [0.5, 0.25, 0.25], head_rows=0),
                                   Spacer(1, 1 * mm),
                                   _p(f"{missing} critère(s) non renseigné(s) : hors cotation (relevé terrain à "
                                      "compléter).", S_SMALL)]))

    # 4. route rating (annex 4)
    story.append(PageBreak())
    story.append(_p("Cotation de l'itinéraire (annexe 4)", S_H2))
    rows = [[_p(x, S_HEAD) for x in ("N°", "Longueur (km)", "Niveau de risque", "Niveau × km", "Niveau max × km")]]
    for sec in res["sections"]:
        lv = sec.get("level")
        rows.append([_p(str(sec["index"])), _p(f"{sec['length_km']:.1f}"), _p(str(lv or "—")),
                     _p(f"{(lv or 0) * sec['length_km']:.1f}" if lv else "—"), _p(f"{4 * sec['length_km']:.1f}" if lv else "—")])
    rows.append([_p("Total"), _p(f"{res['length_km']:.1f}"), _p(""), _p(f"{rs['weighted']:.1f}"), _p(f"{rs['max']:.1f}")])
    story.append(_table(rows, [0.1, 0.2, 0.2, 0.25, 0.25]))
    story.append(Spacer(1, 2 * mm))
    story.append(_p(f"Cotation de l'itinéraire : {_pct(rs.get('pct'))} → niveau {rs.get('level') or '—'} "
                    f"({_lv(rs.get('level'))}). Grille : ≥ 75 % très élevé (4) ; 50 – 75 % élevé (3) ; "
                    "25 – 50 % moyen (2) ; < 25 % faible (1).", S_BODY))

    # 4b. the analyst's segments: own grid (annex 3) + index of the sections covered (annex 4 formula)
    segs = SEG.out(getattr(analysis, "segments", None), res)
    if segs:
        story.append(Spacer(1, 4 * mm))
        story.append(_p("Segments de l'analyste", S_H2))
        story.append(_p("Tronçons définis sur la carte par l'analyste. Niveau du segment : sa propre grille (annexe 3) "
                        "à partir de ce qu'il contient ; à côté, la formule de l'annexe 4 sur les km des sections qu'il couvre.",
                        S_SMALL))
        story.append(Spacer(1, 1.5 * mm))
        rows = [[_p(x, S_HEAD) for x in ("Segment", "Du / au", "km", "Niveau (grille)", "Selon sections",
                                          "Points noirs", "Nids-de-poule", "Virages très aigus", "Accidents", "Exceptions flotte")]]
        for sg in segs:
            sc, bys, c = sg.get("score") or {}, sg.get("by_sections") or {}, sg.get("counts") or {}
            rows.append([
                _p(sg["name"] + (f" — {sg['note']}" if sg.get("note") else "")),
                _p(f"{SEG.end_name(sg['from'])} PK {sg['from']['km']:.1f} → {SEG.end_name(sg['to'])} PK {sg['to']['km']:.1f}"),
                _p(f"{sg.get('length_km', 0):.1f}"),
                _p(f"{sc.get('level') or '—'} ({_pct(sc.get('pct'))}){' provisoire' if sc.get('provisional') else ''}"),
                _p(f"{bys.get('level') or '—'} ({_pct(bys.get('pct'))})"),
                _p(str(c.get("black_spots", 0))), _p(str(c.get("potholes", 0))),
                _p(str(c.get("sharp_bends", 0) + c.get("observed_sharp_bends", 0))),
                _p(str(c.get("accidents", 0))), _p(str(c.get("fleet_events", 0))),
            ])
        story.append(_table(rows, [0.17, 0.2, 0.06, 0.11, 0.09, 0.07, 0.08, 0.08, 0.07, 0.07]))

    # 5. preliminary analysis + method
    if pre is not None and (pre.values or {}):
        sc = PR.score(pre.values)
        story.append(_p("Analyse préliminaire des risques routiers (§4)", S_H2))
        rows = [[_p(x, S_HEAD) for x in ("Donnée", "Appréciation", "Cotation")]]
        for key, fr, en, opts in PR.DATA:
            v = (pre.values or {}).get(key)
            lab = opts[PR.SCORES.index(v)][0] if v in PR.SCORES else "—"
            rows.append([_p(fr), _p(lab), _p(str(v or "—"))])
        rows.append([_p("Total / 48"), _p(_pct(sc["pct"])), _p(str(sc["total"]))])
        story.append(_table(rows, [0.5, 0.35, 0.15]))
        if sc["level"]:
            story.append(_p(f"Niveau de risque global : {sc['level']} ({PR.LEVEL_LABELS[sc['level']]['fr']})", S_BODY))
    story.append(_p("Méthode et sources", S_H2))
    data = res.get("data", {})
    osm = data.get("osm") or {}
    story.append(_p(
        "Cotation en démérite (§5.1.5) : le critère le plus défavorable reçoit la note la plus élevée ; % du "
        "tronçon = Σ cotations ÷ Σ maxima des critères renseignés. Tronçons homogènes selon l'infrastructure, puis "
        "l'environnement (§5.1.4)" + (" ; découpage ajusté par l'analyste." if data.get("manual_sections") else ".") +
        f" Sources : OpenStreetMap ({osm.get('source', 'non disponible')}, {osm.get('source_date', '')[:10]}) ; "
        f"géométrie de l'itinéraire (rayons des virages) ; dashcams ({data.get('filmed_km', 0):.0f} km filmés : nids "
        f"de poule, panneaux, véhicules stationnés validés) ; exceptions de conduite de la flotte "
        f"({data.get('fleet_km', 0):.0f} km avec données) ; accidents signalés ; relevé terrain de l'analyste.",
        S_SMALL))

    def footer(canv, d):
        canv.saveState()
        canv.setFont("Helvetica", 7)
        canv.setFillColor(MUTED)
        canv.drawString(MARGIN, 7 * mm, f"VIASafe · ARR · {route.name}")
        canv.drawRightString(A4[0] - MARGIN, 7 * mm, f"Page {d.page}")
        canv.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def xlsx(route, analysis) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    res = analysis.result
    rs = res["route_score"]
    spots = [s for s in res["black_spots"] if not s.get("hidden")]
    wb = Workbook()
    bold = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="1D4ED8")
    head_font = Font(bold=True, color="FFFFFF")

    def header(ws, cols, widths):
        ws.append(cols)
        for i, w in enumerate(widths, 1):
            c = ws.cell(row=ws.max_row, column=i)
            c.fill, c.font = head_fill, head_font
            ws.column_dimensions[c.column_letter].width = w
        ws.freeze_panes = f"A{ws.max_row + 1}"          # a reference: ws.cell() would add an empty row

    ws = wb.active
    ws.title = "Synthèse"
    for k, v in (("Axe", route.name), ("Itinéraire", _itinerary(route, analysis.direction)),
                 ("Sens", "retour" if analysis.direction == "reverse" else "aller"),
                 ("Longueur (km)", res["length_km"]), ("Cotation de l'itinéraire", rs.get("pct")),
                 ("Niveau", rs.get("level")), ("Appréciation", _lv(rs.get("level"))),
                 ("Tronçons", len(res["sections"])), ("Points noirs", len(spots)),
                 ("Ponts", len(res.get("bridges", []))),
                 ("Observation", analysis.observation or res.get("observation"))):
        ws.append([k, v])
        ws.cell(row=ws.max_row, column=1).font = bold
    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["B"].width = 100
    ws.cell(row=5, column=2).number_format = "0.00%"
    ws.append([])
    header(ws, ["N°", "Longueur (km)", "Niveau", "Niveau × km", "Niveau max × km"], [26, 100, 12, 14, 16])
    for sec in res["sections"]:
        lv = sec.get("level")
        ws.append([sec["index"], sec["length_km"], lv, (lv or 0) * sec["length_km"] if lv else None,
                   4 * sec["length_km"] if lv else None])

    ws = wb.create_sheet("Tronçons")
    header(ws, ["N°", "km début", "km fin", "Longueur (km)", "Route", "Localités", "Filmé", "Total", "Max", "%",
                "Niveau", "Appréciation", "Points noirs"], [6, 10, 10, 13, 20, 30, 8, 8, 8, 9, 8, 14, 12])
    for sec in res["sections"]:
        ws.append([sec["index"], sec["from_km"], sec["to_km"], sec["length_km"], sec.get("road"),
                   ", ".join(sec.get("places") or []), sec.get("filmed"), sec.get("total"), sec.get("max"),
                   sec.get("pct") if sec.get("max") else None, sec.get("level"), _lv(sec.get("level")),
                   len(sec["black_spots"])])
        ws.cell(row=ws.max_row, column=7).number_format = "0%"
        ws.cell(row=ws.max_row, column=10).number_format = "0.00%"

    ws = wb.create_sheet("Grilles")
    header(ws, ["Tronçon", "Catégorie", "Critère", "Valeur retenue", "Cotation", "Max", "Origine",
                "Valeur automatique", "Constat / source", "À vérifier", "Note de l'analyste"],
           [9, 24, 34, 40, 9, 6, 11, 30, 60, 10, 40])
    for sec in res["sections"]:
        for c in K.CRITERIA:
            v = sec["values"].get(c.key) or {}
            val = next((o.fr for o in c.options if o.code == v.get("value")), None)
            auto = next((o.fr for o in c.options if o.code == v.get("auto")), None)
            ws.append([sec["index"], K.CATEGORY_LABELS[c.category]["fr"], c.fr, val, c.score(v.get("value")),
                       c.max, "analyste" if v.get("overridden") else ("auto" if v.get("auto") else ""), auto,
                       v.get("evidence") or c.source, "oui" if v.get("check") else "", v.get("note")])

    ws = wb.create_sheet("Points noirs")
    header(ws, ["N°", "PK (km)", "Tronçon", "Observation", "Infra.", "Usagers", "Env.", "Trafic", "Accid./PN",
                "Latitude", "Longitude", "Constat", "Note", "Photo"], [5, 9, 9, 50, 7, 8, 6, 7, 9, 11, 11, 60, 30, 30])
    sec_of = {i: s["index"] for s in res["sections"] for i in s["black_spots"]}
    for n, s in enumerate(spots, 1):
        ws.append([n, s["km"], sec_of.get(s["id"]), s["label"]] + ["X" if c in s["categories"] else "" for c, _ in CAT_SHORT] +
                  [s["latitude"], s["longitude"], " | ".join(s.get("evidence") or []), s.get("note"),
                   (s.get("photo") or {}).get("image_url")])
    segs = SEG.out(getattr(analysis, "segments", None), res)
    if segs:
        ws = wb.create_sheet("Segments")
        header(ws, ["Segment", "Début", "PK début", "Fin", "PK fin", "Longueur (km)", "Niveau (grille annexe 3)",
                    "% grille", "Provisoire", "Niveau selon sections (annexe 4)", "% sections", "Sections couvertes",
                    "Points noirs", "Nids-de-poule", "Panneaux", "Véhicules stationnés", "Accidents",
                    "Points noirs flotte", "Exceptions flotte", "Exceptions par type", "Virages (carte)",
                    "dont très aigus", "Virages (vidéo)", "Ponts", "Note"],
               [30, 8, 9, 8, 9, 10, 12, 9, 10, 14, 10, 24, 8, 9, 9, 11, 9, 11, 11, 40, 10, 10, 10, 7, 40])
        for sg in segs:
            sc, bys, c = sg.get("score") or {}, sg.get("by_sections") or {}, sg.get("counts") or {}
            ws.append([sg["name"], SEG.end_name(sg["from"]), sg["from"]["km"], SEG.end_name(sg["to"]), sg["to"]["km"],
                       sg.get("length_km"), sc.get("level"), round((sc.get("pct") or 0) * 100, 1),
                       "oui" if sc.get("provisional") else "non", bys.get("level"), round((bys.get("pct") or 0) * 100, 1),
                       ", ".join(f"{x['index']} ({x['overlap_km']:.1f} km)" for x in sg.get("sections") or []),
                       c.get("black_spots"), c.get("potholes"), c.get("traffic_signs"), c.get("parked_vehicles"),
                       c.get("accidents"), c.get("fleet_black_spots"), c.get("fleet_events"),
                       "; ".join(f"{k}: {v}" for k, v in ((sg.get("fleet") or {}).get("by_type") or {}).items()),
                       c.get("bends"), c.get("sharp_bends"), c.get("observed_bends"), c.get("bridges"), sg.get("note")])
    ws = wb.create_sheet("Critères")
    header(ws, ["Catégorie", "Critère", "Options (de la plus défavorable à la plus favorable)", "Max", "Mesure",
                "Source"], [24, 34, 90, 6, 10, 60])
    for c in K.CRITERIA:
        ws.append([K.CATEGORY_LABELS[c.category]["fr"], c.fr,
                   " / ".join(f"{o.fr} ({c.max - i})" for i, o in enumerate(c.options)), c.max, c.status, c.source])
    for w in wb.worksheets:
        for row in w.iter_rows():
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
