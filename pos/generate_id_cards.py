"""One-time / on-demand: generates a printable ID-card PNG for every active
employee, for the login-page barcode attendance scanner (routes/
attendance_kiosk.py, templates/portal/login.html).

Pulls employee_id, first_name, last_name, position, department, location,
hire_date straight from the real staff/positions/departments/locations
tables (only reads — never writes anything). Card header uses "Sip & Snack"
+ the existing static/img/sn15-logo-transparent.png mark (falls back to a
plain text wordmark if that file is ever missing, so this never hard-fails
on that).

Barcode = Code128 encoding ONLY employee_id — no name, no email, no phone,
no position/department/location, nothing else personal goes into the
scannable code itself; those fields are printed as plain text on the card
for a human to read, never encoded.

Output: one PNG per active employee in id_cards/ (e.g. id_cards/EMP0001.png),
created next to this script. That folder is listed in .gitignore — these
are effectively access credentials (anyone holding the printed barcode can
mark that employee's attendance) and must never be committed.

Usage (from pos/, with the venv active and a reachable DATABASE_URL):
    python generate_id_cards.py
"""
import os

from PIL import Image, ImageDraw, ImageFont
import barcode
from barcode.writer import ImageWriter

from app import create_app
from database import execute_query

OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'id_cards')
LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'img', 'sn15-logo-transparent.png')

CARD_SIZE = (638, 1020)
BG_COLOR = (255, 255, 255)
INK_COLOR = (29, 36, 51)        # matches --sns-ink used across the app's templates
PRIMARY_COLOR = (21, 122, 94)   # matches --sns-primary (#157a5e, green)
ID_ACCENT = (214, 40, 40)       # Employee ID row accent (red)
JOINED_ACCENT = (224, 160, 30)  # Joined row accent (amber)
MUTED_COLOR = (107, 114, 128)


def _font(size, bold=False):
    """Best-effort real font, falling back to Pillow's built-in bitmap font
    if no system TrueType font is found — this script must still produce a
    usable (if plainer) card on a minimal machine rather than crash."""
    candidates = (
        ['arialbd.ttf', 'DejaVuSans-Bold.ttf'] if bold else ['arial.ttf', 'DejaVuSans.ttf']
    )
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _fetch_active_employees():
    return execute_query("""
        SELECT s.employee_id, s.first_name, s.last_name, s.hire_date,
               p.title AS position, d.name AS department, l.name AS location
        FROM staff s
        LEFT JOIN positions p ON s.position_id = p.id
        LEFT JOIN departments d ON s.department_id = d.id
        LEFT JOIN locations l ON s.location_id = l.id
        WHERE s.is_active = TRUE
        ORDER BY s.employee_id
    """, fetch=True) or []


def _render_barcode(employee_id):
    """Code128, employee_id ONLY — no other field is ever encoded."""
    code128 = barcode.get('code128', employee_id, writer=ImageWriter())
    return code128.render(writer_options={
        'write_text': False,   # the ID is already printed separately, larger, in _draw_card
        'module_height': 14.0,
        'quiet_zone': 4.0,
    })


def _draw_card(employee):
    card = Image.new('RGB', CARD_SIZE, BG_COLOR)
    draw = ImageDraw.Draw(card)
    cx = CARD_SIZE[0] // 2
    W = CARD_SIZE[0]

    # --- Header band with logo ---
    header_h = 190
    draw.rectangle([0, 0, W, header_h], fill=INK_COLOR)
    draw.rectangle([0, header_h - 6, W, header_h], fill=PRIMARY_COLOR)
    if os.path.exists(LOGO_PATH):
        try:
            logo = Image.open(LOGO_PATH).convert('RGBA')
            logo.thumbnail((260, 100))
            card.paste(logo, (cx - logo.width // 2, 20), logo)
        except Exception:
            draw.text((cx, 70), 'Sip & Snack', font=_font(34, bold=True), fill=(255, 255, 255), anchor='mm')
    else:
        draw.text((cx, 70), 'Sip & Snack', font=_font(34, bold=True), fill=(255, 255, 255), anchor='mm')
    draw.text((cx, 148), 'EMPLOYEE ID CARD', font=_font(18, bold=True), fill=PRIMARY_COLOR, anchor='mm')

    # --- Photo placeholder (initials avatar — no employee photo stored) ---
    photo_size = 280
    px = cx - photo_size // 2
    py = header_h + 36
    avatar = Image.new('RGB', (photo_size, photo_size), (235, 237, 232))
    ad = ImageDraw.Draw(avatar)
    ad.ellipse((photo_size*.18, photo_size*.66, photo_size*.82, photo_size*1.30), fill=INK_COLOR)
    ad.ellipse((photo_size*.30, photo_size*.14, photo_size*.70, photo_size*.60), fill=(214, 178, 148))
    initials = "".join(p[0] for p in f"{employee['first_name']} {employee['last_name']}".split()[:2]).upper()
    ad.text((photo_size*.5, photo_size*.86), initials, font=_font(32, bold=True), fill='white', anchor='mm')
    mask = Image.new('L', (photo_size, photo_size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, photo_size, photo_size), radius=24, fill=255)
    card.paste(avatar, (px, py), mask)
    draw.rounded_rectangle((px, py, px + photo_size, py + photo_size), radius=24, outline=PRIMARY_COLOR, width=4)

    # --- Name & role, centered ---
    y = py + photo_size + 44
    full_name = f"{employee['first_name']} {employee['last_name']}"
    draw.text((cx, y), full_name, font=_font(38, bold=True), fill=INK_COLOR, anchor='mm')
    y += 42
    draw.text((cx, y), employee.get('position') or 'Position not set',
               font=_font(24, bold=True), fill=MUTED_COLOR, anchor='mm')

    # --- Divider ---
    y += 36
    draw.line((60, y, W - 60, y), fill=(225, 225, 220), width=2)

    # --- Detail rows: label and value on the SAME line, values column-aligned ---
    label_x = 60
    value_x = 60 + 190
    row_h = 54

    def detail_row(y, label, value, accent=PRIMARY_COLOR):
        draw.text((label_x, y), label.upper(), font=_font(15, bold=True), fill=accent, anchor='lm')
        draw.text((value_x, y), value or '—', font=_font(23, bold=True), fill=INK_COLOR, anchor='lm')

    y += 40
    detail_row(y, 'Employee ID', employee['employee_id'], accent=ID_ACCENT)
    y += row_h
    detail_row(y, 'Department', employee.get('department'))
    y += row_h
    detail_row(y, 'Location', employee.get('location'))
    y += row_h
    hire_date = employee.get('hire_date')
    joined_str = hire_date.strftime('%d %b %Y') if hire_date else None
    detail_row(y, 'Joined', joined_str, accent=JOINED_ACCENT)
    y += row_h

    # --- Barcode — encodes employee_id only (see _render_barcode) ---
    barcode_img = _render_barcode(employee['employee_id'])
    bw, bh = barcode_img.size
    target_w = W - 180
    scale = target_w / bw
    barcode_img = barcode_img.resize((target_w, int(bh * scale)))
    bc_y = y + 20
    card.paste(barcode_img, (cx - barcode_img.width // 2, bc_y))

    # --- Thin brand-color footer strip, no tagline ---
    draw.rectangle((0, CARD_SIZE[1] - 16, W, CARD_SIZE[1]), fill=PRIMARY_COLOR)
    draw.rounded_rectangle((3, 3, W - 3, CARD_SIZE[1] - 3), radius=18, outline=(210, 210, 205), width=2)

    return card


def generate_all():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    employees = _fetch_active_employees()
    if not employees:
        print('No active employees found — nothing to generate.')
        return

    for emp in employees:
        card = _draw_card(emp)
        out_path = os.path.join(OUTPUT_DIR, f"{emp['employee_id']}.png")
        card.save(out_path)
        print(f"  - {emp['employee_id']}: {emp['first_name']} {emp['last_name']} -> {out_path}")

    print(f"\nDone — generated {len(employees)} ID card(s) in {OUTPUT_DIR}/")


if __name__ == '__main__':
    app = create_app()
    with app.app_context():
        generate_all()
