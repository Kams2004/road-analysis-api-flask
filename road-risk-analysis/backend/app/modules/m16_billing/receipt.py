"""
The receipt of a paid subscription, as a one-page PDF (A5) the customer downloads from the app.

Drawn with reportlab in the product's look: navy header with the logo, a white ticket with the amount, what
was bought, who paid and how, the period it opens, then the publisher's line. Texts in French, English or
Spanish. Montserrat and the two logos are in assets/ (the font under the SIL Open Font License).
"""
from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone
from pathlib import Path

from reportlab.lib.colors import Color, HexColor
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

ASSETS = Path(__file__).parent / "assets"
W, H = 420.0, 595.0                       # A5, points
CAMEROON = timedelta(hours=1)             # payments are dated in the customer's time (UTC+1, no summer time)

NAVY, GREEN, GREEN_SOFT, YELLOW = HexColor("#021041"), HexColor("#0A7A35"), HexColor("#E6F5EC"), HexColor("#FFC400")
WAVE_GREEN, INK, MUTED, LINE, PAGE = HexColor("#14A650"), HexColor("#0B1437"), HexColor("#667085"), HexColor("#E7EBF2"), HexColor("#F2F5FA")

REGULAR, SEMI, BOLD, XBOLD = "WF-Regular", "WF-SemiBold", "WF-Bold", "WF-ExtraBold"
_FILES = {REGULAR: "Montserrat_400Regular.ttf", SEMI: "Montserrat_600SemiBold.ttf",
          BOLD: "Montserrat_700Bold.ttf", XBOLD: "Montserrat_800ExtraBold.ttf"}

METHODS = {"mtn": "MTN Mobile Money", "orange": "Orange Money"}

TEXTS = {
    "fr": {
        "title": "Reçu de paiement", "number": "N° DE REÇU", "date": "DATE", "paid": "PAYÉ",
        "plan": {"day": "Abonnement journalier", "month": "Abonnement mensuel", "year": "Abonnement annuel"},
        "days": lambda n: f"{n} jour" if n == 1 else f"{n} jours",
        "account": "Compte", "email": "E-mail", "method": "Moyen de paiement", "phone": "Numéro débité",
        "paid_on": "Date du paiement", "period": "Période d’accès", "ref": "Référence de l’opérateur",
        "at": "à", "from_to": lambda a, b: f"du {a} au {b}",
        "thanks": "Merci de rouler avec Waka Fine.",
        "issued": lambda d: f"Reçu émis par CAMTRACK S.A.S. le {d}.",
        "months": ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
                   "novembre", "décembre"],
        "day": lambda d, m, y: f"{d}{'er' if d == 1 else ''} {m} {y}",
        "file": "Recu",
    },
    "en": {
        "title": "Payment receipt", "number": "RECEIPT NO.", "date": "DATE", "paid": "PAID",
        "plan": {"day": "Daily subscription", "month": "Monthly subscription", "year": "Yearly subscription"},
        "days": lambda n: f"{n} day" if n == 1 else f"{n} days",
        "account": "Account", "email": "E-mail", "method": "Payment method", "phone": "Number charged",
        "paid_on": "Payment date", "period": "Access period", "ref": "Operator reference",
        "at": "at", "from_to": lambda a, b: f"{a} to {b}",
        "thanks": "Thank you for driving with Waka Fine.",
        "issued": lambda d: f"Receipt issued by CAMTRACK S.A.S. on {d}.",
        "months": ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
                   "November", "December"],
        "day": lambda d, m, y: f"{d} {m} {y}",
        "file": "Receipt",
    },
    "es": {
        "title": "Recibo de pago", "number": "N.º DE RECIBO", "date": "FECHA", "paid": "PAGADO",
        "plan": {"day": "Suscripción diaria", "month": "Suscripción mensual", "year": "Suscripción anual"},
        "days": lambda n: f"{n} día" if n == 1 else f"{n} días",
        "account": "Cuenta", "email": "Correo electrónico", "method": "Medio de pago", "phone": "Número cobrado",
        "paid_on": "Fecha del pago", "period": "Período de acceso", "ref": "Referencia del operador",
        "at": "a las", "from_to": lambda a, b: f"del {a} al {b}",
        "thanks": "Gracias por conducir con Waka Fine.",
        "issued": lambda d: f"Recibo emitido por CAMTRACK S.A.S. el {d}.",
        "months": ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
                   "noviembre", "diciembre"],
        "day": lambda d, m, y: f"{d} de {m} de {y}",
        "file": "Recibo",
    },
}


def _fonts() -> None:
    known = pdfmetrics.getRegisteredFontNames()
    for name, file in _FILES.items():
        if name not in known:
            pdfmetrics.registerFont(TTFont(name, str(ASSETS / file)))


def money(amount: int, currency: str = "XAF") -> str:
    """4 000 FCFA: whole francs, thousands apart, no line break inside."""
    digits = f"{int(amount):,}".replace(",", "\u00a0")
    return f"{digits}\u00a0{'FCFA' if currency == 'XAF' else currency}"


def file_name(receipt: str, lang: str) -> str:
    return f"{TEXTS.get(lang, TEXTS['fr'])['file']}-WakaFine-{receipt}.pdf"


def _fit(c: Canvas, text: str, font: str, size: float, room: float, least: float = 6.5) -> float:
    """The largest size, from `size` down, at which the text fits in `room`."""
    while size > least and c.stringWidth(text, font, size) > room:
        size -= 0.25
    return size


def _clip(c: Canvas, text: str, font: str, size: float, room: float) -> str:
    """The text, cut with an ellipsis when it is still too long at its smallest size."""
    if c.stringWidth(text, font, size) <= room:
        return text
    while len(text) > 4 and c.stringWidth(text + "…", font, size) > room:
        text = text[:-1]
    return text.rstrip() + "…"


def _spaced(c: Canvas, x: float, y: float, text: str, font: str, size: float, spacing: float, right: bool = False) -> None:
    """Small capitals with letter spacing; `right`: x is the right edge."""
    width = c.stringWidth(text, font, size) + spacing * (len(text) - 1)
    t = c.beginText(x - width if right else x, y)
    t.setFont(font, size)
    t.setCharSpace(spacing)
    t.textOut(text)
    t.setCharSpace(0)                       # the spacing would stay on for every text drawn after
    c.drawText(t)


def render(*, receipt: str, amount: int, currency: str, plan: str, days: int, method: str, phone: str,
           paid_at: datetime, period_start: datetime | None, period_end: datetime | None,
           name: str | None, email: str | None, operator_ref: str | None,
           lang: str = "fr", now: datetime | None = None) -> bytes:
    """The PDF. Times are naive UTC, as stored; `phone` is already masked."""
    _fonts()
    tx = TEXTS.get(lang, TEXTS["fr"])

    def day(d: datetime) -> str:
        d = d + CAMEROON
        return tx["day"](d.day, tx["months"][d.month - 1], d.year)

    def moment(d: datetime) -> str:
        local = d + CAMEROON
        return f"{day(d)} {tx['at']} {local:%H:%M}"

    buf = io.BytesIO()
    c = Canvas(buf, pagesize=(W, H), pageCompression=1)
    c.setTitle(f"{tx['title']} {receipt}")
    c.setAuthor("Waka Fine")
    c.setSubject(tx["title"])

    # page and header
    c.setFillColor(PAGE)
    c.rect(0, 0, W, H, stroke=0, fill=1)
    band = H - 168
    p = c.beginPath()
    p.moveTo(0, H); p.lineTo(W, H); p.lineTo(W, band + 10)
    p.curveTo(W * 0.72, band + 26, W * 0.42, band - 14, 0, band + 6)
    p.close()
    c.setFillColor(NAVY)
    c.drawPath(p, stroke=0, fill=1)
    for colour, drop in ((YELLOW, 4.5), (WAVE_GREEN, 0.0)):
        w = c.beginPath()
        w.moveTo(W, band + 10 - drop)
        w.curveTo(W * 0.72, band + 26 - drop, W * 0.42, band - 14 - drop, 0, band + 6 - drop)
        c.setStrokeColor(colour); c.setLineWidth(2.4)
        c.drawPath(w, stroke=1, fill=0)

    # logo, name, title
    cx, cy = 54.0, H - 58.0
    c.setFillColor(Color(1, 1, 1, alpha=0.12)); c.circle(cx, cy, 30, stroke=0, fill=1)
    c.setFillColor(NAVY); c.setStrokeColor(Color(1, 1, 1, alpha=0.9)); c.setLineWidth(1.6)
    c.circle(cx, cy, 26, stroke=1, fill=1)
    c.drawImage(ImageReader(str(ASSETS / "waka-fine.png")), cx - 21, cy - 21, 42, 42, mask="auto")
    c.saveState()
    c.transform(1, 0, 0.2, 1, 92, H - 60)                  # the name leans, as in the app
    c.setFont(XBOLD, 21); c.setFillColor(Color(1, 1, 1))
    c.drawString(0, 0, "Waka")
    c.setFillColor(YELLOW)
    c.drawString(c.stringWidth("Waka", XBOLD, 21) + 1, 0, "Fine")
    c.restoreState()
    c.setFillColor(Color(1, 1, 1, alpha=0.78)); c.setFont(SEMI, 9.5)
    c.drawString(93, H - 76, tx["title"])

    right = W - 28
    c.setFillColor(Color(1, 1, 1, alpha=0.6))
    _spaced(c, right, H - 44, tx["number"], BOLD, 6.5, 0.9, right=True)
    c.setFillColor(Color(1, 1, 1)); c.setFont(BOLD, 11.5)
    c.drawRightString(right, H - 58, receipt)
    c.setFillColor(Color(1, 1, 1, alpha=0.6))
    _spaced(c, right, H - 76, tx["date"], BOLD, 6.5, 0.9, right=True)
    c.setFillColor(Color(1, 1, 1)); c.setFont(SEMI, 9.5)
    c.drawRightString(right, H - 89, day(paid_at))

    # the ticket
    rows = [(tx["account"], name or email or "—")]
    if name and email:
        rows.append((tx["email"], email))
    rows += [(tx["method"], METHODS.get(method, method)), (tx["phone"], phone), (tx["paid_on"], moment(paid_at))]
    if period_start and period_end:
        rows.append((tx["period"], tx["from_to"](day(period_start), day(period_end))))
    if operator_ref:
        rows.append((tx["ref"], operator_ref))

    left, card_w, row_h = 24.0, W - 48.0, 27.0
    top = H - 112                                           # the ticket starts over the header
    tear = top - 128                                        # the dashed line under the amount
    bottom = tear - 18 - row_h * len(rows) - 46
    c.setFillColor(Color(0.01, 0.06, 0.25, alpha=0.07))
    c.roundRect(left, bottom - 3, card_w, top - bottom, 16, stroke=0, fill=1)
    c.setFillColor(Color(1, 1, 1))
    c.roundRect(left, bottom, card_w, top - bottom, 16, stroke=0, fill=1)

    mid = W / 2
    label = tx["paid"]
    lw = c.stringWidth(label, BOLD, 8.5) + 0.8 * (len(label) - 1)
    pill_w, pill_y = lw + 38, top - 38
    c.setFillColor(GREEN_SOFT)
    c.roundRect(mid - pill_w / 2, pill_y, pill_w, 20, 10, stroke=0, fill=1)
    tick_x = mid - pill_w / 2 + 14
    c.setFillColor(GREEN); c.circle(tick_x, pill_y + 10, 6, stroke=0, fill=1)
    c.setStrokeColor(Color(1, 1, 1)); c.setLineWidth(1.4); c.setLineCap(1); c.setLineJoin(1)
    k = c.beginPath(); k.moveTo(tick_x - 2.8, pill_y + 10); k.lineTo(tick_x - 0.8, pill_y + 7.9); k.lineTo(tick_x + 3, pill_y + 12.2)
    c.drawPath(k, stroke=1, fill=0)
    c.setFillColor(GREEN)
    _spaced(c, tick_x + 10, pill_y + 6.9, label, BOLD, 8.5, 0.8)

    total = money(amount, currency)
    size = _fit(c, total, XBOLD, 34, card_w - 48, least=20)
    c.setFillColor(NAVY); c.setFont(XBOLD, size)
    c.drawCentredString(mid, top - 78, total)
    what = f"{tx['plan'].get(plan, plan)} · {tx['days'](days)}"
    c.setFillColor(MUTED); c.setFont(SEMI, 10.5)
    c.drawCentredString(mid, top - 98, what)

    def tear_line(y: float) -> None:
        c.setStrokeColor(HexColor("#CBD3E1")); c.setLineWidth(0.9); c.setDash(3, 3.2)
        c.line(left + 14, y, left + card_w - 14, y)
        c.setDash()
        c.setFillColor(PAGE)
        c.circle(left, y, 8, stroke=0, fill=1); c.circle(left + card_w, y, 8, stroke=0, fill=1)

    tear_line(tear)
    y = tear - 18
    inner_l, inner_r = left + 22, left + card_w - 22
    for i, (key, value) in enumerate(rows):
        base = y - row_h * i - 16
        c.setFillColor(MUTED); c.setFont(REGULAR, 9)
        c.drawString(inner_l, base, key)
        room = inner_r - inner_l - c.stringWidth(key, REGULAR, 9) - 14
        vs = _fit(c, value, SEMI, 9.5, room, least=7.5)
        value = _clip(c, value, SEMI, vs, room)
        c.setFillColor(INK); c.setFont(SEMI, vs)
        c.drawRightString(inner_r, base, value)
        if i < len(rows) - 1:
            c.setStrokeColor(LINE); c.setLineWidth(0.6)
            c.line(inner_l, base - 9.5, inner_r, base - 9.5)
    tear_line(bottom + 40)
    c.setFillColor(NAVY); c.setFont(BOLD, 10)
    c.drawCentredString(mid, bottom + 17, tx["thanks"])

    # publisher and credit
    issued = tx["issued"](day(now or datetime.now(timezone.utc).replace(tzinfo=None)))
    c.setFillColor(MUTED); c.setFont(REGULAR, 7.5)
    c.drawCentredString(mid, 52, issued)
    credit, logo_w, logo_h = "Powered by", 44.0, 44.0 * 238 / 480
    cw = c.stringWidth(credit, SEMI, 7.5)
    start = mid - (cw + 6 + logo_w) / 2
    c.setFont(SEMI, 7.5); c.drawString(start, 30, credit)
    c.drawImage(ImageReader(str(ASSETS / "camtrack.png")), start + cw + 6, 22, logo_w, logo_h, mask="auto")

    c.showPage()
    c.save()
    return buf.getvalue()
