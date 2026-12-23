"""Named label layouts rendered offline; no Bluetooth imports or device I/O.

A template turns a few validated fields into the exact PNG for a measured stock and
returns it through ``printing.prepare``, so the result is an ordinary prepared label:
a human still reviews the preview and its digest before anything is submitted.
"""

import datetime
import io
from collections.abc import Callable
from dataclasses import dataclass
from importlib.resources import files
from typing import Annotated

import qrcode
from PIL import Image, ImageDraw, ImageFont
from pydantic import StringConstraints

from .models import StrictModel
from .printing import canvas_size, prepare

# One printable line: no control characters, so a field cannot smuggle in line breaks.
Line = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=48, pattern=r"^[^\x00-\x1f\x7f]+$"
    ),
]
MARGIN = 6
QR_SIDE = 100  # dots available to the code, quiet zone included
QR_MIN_MODULE = 3  # dots per module; smaller does not scan reliably at 203 dpi


class SampleV1(StrictModel):
    """Fields of the ``sample_v1`` label. Only ``sample_id`` is required."""

    sample_id: Line
    user: Line | None = None
    date: datetime.date | None = None  # Defaults to the service host's local date at render time.
    project: Line | None = None
    experiment: Line | None = None
    state: Line | None = None  # e.g. "Solid", "Liquid"
    storage: Line | None = None  # e.g. "Dry, Argon"
    quantity: Line | None = None  # e.g. "25 mg", "2.5 mL"
    qr_payload: Annotated[str, StringConstraints(min_length=1, max_length=120)] | None = None


def _font(size):
    return ImageFont.load_default(size=size)


def _fitted(draw, text, size, width, stroke=0):
    """Largest font at or below ``size`` that keeps ``text`` within ``width``."""
    for candidate in range(size, 9, -1):
        font = _font(candidate)
        if draw.textlength(text, font=font) + 2 * stroke <= width:
            return font
    raise ValueError(f"{text!r} does not fit legibly; shorten it")


def _qr(payload):
    code = qrcode.QRCode(border=2, box_size=1, error_correction=qrcode.constants.ERROR_CORRECT_M)
    code.add_data(payload)
    code.make(fit=True)
    modules = code.modules_count + 4
    module = QR_SIDE // modules
    if module < QR_MIN_MODULE:
        raise ValueError("QR payload is too long for the small code on this label; shorten it")
    side = modules * module
    return code.make_image().convert("L").resize((side, side), Image.NEAREST), module


def render_sample_v1(fields: SampleV1, size):
    width, height = size
    image = Image.new("L", size, 255)
    draw = ImageDraw.Draw(image)

    code, module = _qr(fields.qr_payload or fields.sample_id)
    code_x = width - MARGIN - code.width
    image.paste(code, (code_x, MARGIN))
    text_width = code_x - 6 - MARGIN

    with files("niimbot_server").joinpath("assets/ac-mark.png").open("rb") as stream:
        mark = Image.open(stream).convert("L")
    image.paste(mark, (MARGIN, MARGIN))
    x = MARGIN + mark.width + 8
    y = MARGIN
    day = (fields.date or datetime.date.today()).isoformat()
    for line, font_size in ((fields.user, 16), (day, 15)):
        if line:
            draw.text((x, y), line, font=_fitted(draw, line, font_size, code_x - 6 - x), fill=0)
            y += 20

    y = MARGIN + mark.height + 5
    # The default face has no bold cut; a one-dot stroke gives the ID its weight.
    font = _fitted(draw, fields.sample_id, 22, text_width, stroke=1)
    draw.text((MARGIN + 1, y), fields.sample_id, font=font, fill=0, stroke_width=1, stroke_fill=0)
    y += 27
    for line in (fields.project, fields.experiment):
        if line:
            draw.text((MARGIN, y), line, font=_fitted(draw, line, 15, text_width), fill=0)
            y += 18

    top = max(y, MARGIN + code.height) + 4
    box_right = width - MARGIN - 1
    handling = [
        (caption, value)
        for caption, value in (
            ("STATE", fields.state),
            ("STORE", fields.storage),
            ("QTY", fields.quantity),
        )
        if value
    ]
    if handling:
        column_x = code_x + 2 * module
        box_right = column_x - 8
        row_y = top
        for caption, value in handling:
            draw.text((column_x, row_y), caption, font=_font(10), fill=0)
            font = _fitted(draw, value, 17, width - MARGIN - column_x, stroke=1)
            draw.text(
                (column_x + 1, row_y + 11),
                value,
                font=font,
                fill=0,
                stroke_width=1,
                stroke_fill=0,
            )
            row_y += 38
    draw.rectangle((MARGIN, top, box_right, height - MARGIN - 1), outline=0, width=2)
    draw.text((MARGIN + 6, top + 4), "Structure", font=_font(11), fill=0)

    output = io.BytesIO()
    image.convert("1", dither=Image.Dither.NONE).save(output, format="PNG")
    return output.getvalue()


@dataclass(frozen=True)
class Template:
    name: str
    description: str
    fields: type[StrictModel]
    render: Callable
    min_width_px: int
    min_height_px: int


TEMPLATES = {
    template.name: template
    for template in [
        Template(
            name="sample_v1",
            description=(
                "Sample label: AC mark, user, date, bold human-readable sample ID, optional "
                "project and experiment, QR of the sample ID at top right, optional state / "
                "storage / quantity at bottom right, and an empty box for a hand-drawn "
                "structure. Designed for 50 x 30 mm stock on the B1."
            ),
            fields=SampleV1,
            render=render_sample_v1,
            min_width_px=384,
            min_height_px=232,
        )
    ]
}


def render_template(settings, name, fields, width_mm, length_mm, *, copies=1, density=3):
    """Validate ``fields`` and return a PreparedLabel for review. Nothing is sent."""
    template = TEMPLATES[name]  # KeyError: unknown template
    size = canvas_size(settings, width_mm, length_mm)
    if size[0] < template.min_width_px or size[1] < template.min_height_px:
        raise ValueError(
            f"{name} needs at least {template.min_width_px} x {template.min_height_px} dots; "
            f"this printer and stock give {size[0]} x {size[1]}"
        )
    png = template.render(template.fields.model_validate(fields), size)
    return prepare(settings, width_mm, length_mm, png=png, copies=copies, density=density)
