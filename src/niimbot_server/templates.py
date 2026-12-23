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
from typing import Annotated, Literal

import qrcode
from PIL import Image, ImageDraw, ImageFont
from pydantic import StringConstraints, field_validator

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
BOX_WIDTH = 176  # dots; the structure window is about 22 mm wide
QR_SIDE = 100  # dots available to the code, quiet zone included
# Printed in the label footer. Bump the version and the date whenever the layout changes.
SAMPLE_NAME = "SDL2_Samples_v2"
SAMPLE_REVISED = "2026-12-23"
QR_MIN_MODULE = 3  # dots per module; smaller does not scan reliably at 203 dpi


class SampleV2(StrictModel):
    """Fields of the ``SDL2_Samples_v2`` label. Only ``sample_id`` is required."""

    sample_id: Line
    user: Line | None = None
    date: datetime.date | None = None  # Defaults to the service host's local date at render time.
    project: Line | None = None  # may wrap onto a second line
    state: Literal["Solid", "Liquid"] | None = None  # "solid" / "liquid" in any case
    location: Line | None = None  # where the sample is kept, e.g. "LM472 desiccator"
    qr_payload: Annotated[str, StringConstraints(min_length=1, max_length=120)] | None = None

    @field_validator("state", mode="before")
    @classmethod
    def _state_case(cls, value):
        return value.strip().capitalize() if isinstance(value, str) else value


def _font(size):
    return ImageFont.load_default(size=size)


def _fitted(draw, text, size, width):
    """Largest font at or below ``size`` that keeps ``text`` within ``width``."""
    for candidate in range(size, 9, -1):
        font = _font(candidate)
        if draw.textlength(text, font=font) <= width:
            return font
    raise ValueError(f"{text!r} does not fit legibly; shorten it")


def _wrapped(draw, text, size, first_width, second_width):
    """Largest font that fits ``text`` on one line, or on two when it must wrap.

    Breaks after a space or hyphen when one is available, otherwise mid-word. Returns
    the font and one or two lines; text too long for two legible lines is refused.
    """
    for candidate in range(size, 9, -1):
        font = _font(candidate)

        def fits(part, width, font=font):
            return draw.textlength(part, font=font) <= width

        if fits(text, first_width):
            return font, [text]
        cuts = [i for i in range(len(text) - 1, 0, -1) if fits(text[:i].rstrip(), first_width)]
        natural = [i for i in cuts if text[i - 1] in " -"]
        for cut in natural + cuts:
            rest = text[cut:].lstrip()
            if fits(rest, second_width):
                return font, [text[:cut].rstrip(), rest]
    raise ValueError(f"{text!r} does not fit legibly on two lines; shorten it")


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


def render_sample(fields: SampleV2, size):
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
    font = _fitted(draw, fields.sample_id, 22, text_width)
    draw.text((MARGIN, y), fields.sample_id, font=font, fill=0)
    top = y + 30
    bottom = height - MARGIN - 1

    # Left: a tall structure window. Right, below the QR: everything about the sample.
    box_right = MARGIN + BOX_WIDTH - 1
    draw.rectangle((MARGIN, top, box_right, bottom), outline=0, width=2)
    draw.text((MARGIN + 6, top + 4), "Structure", font=_font(11), fill=0)

    column_x = box_right + 9
    right = width - MARGIN - 4
    y = max(top, MARGIN + code.height + 4)
    caption_font = _font(15)

    def caption_end(caption):
        return column_x + 5 + round(draw.textlength(f"{caption}:", font=caption_font))

    # One row each, "State: Solid": the caption leads, the value follows in a lighter size.
    # Only the project may wrap; its second row starts back at the column edge.
    rows = []
    if fields.project:
        font, parts = _wrapped(
            draw, fields.project, 14, right - caption_end("Project"), right - column_x
        )
        rows.append(("Project", parts[0], font))
        rows.extend((None, part, font) for part in parts[1:])
    for caption, value in (
        ("State", fields.state),
        ("Location", fields.location),
    ):
        if value:
            rows.append((caption, value, _fitted(draw, value, 14, right - caption_end(caption))))
    # Footer: which layout printed this label, so an old label can be read correctly later.
    footer = f"{SAMPLE_NAME}  {SAMPLE_REVISED}"
    draw.text((width - MARGIN, bottom + 1), footer, font=_font(10), fill=0, anchor="rd")
    if rows:
        row = min(26, (bottom - 11 - y) // len(rows))
        for caption, value, font in rows:
            baseline = y + row - 6
            value_x = column_x
            if caption:
                draw.text(
                    (column_x, baseline), f"{caption}:", font=caption_font, fill=0, anchor="ls"
                )
                value_x = caption_end(caption)
            draw.text((value_x, baseline), value, font=font, fill=0, anchor="ls")
            y += row

    output = io.BytesIO()
    image.convert("1", dither=Image.Dither.NONE).save(output, format="PNG")
    return output.getvalue()


@dataclass(frozen=True)
class Template:
    name: str
    description: str
    fields: type[StrictModel]
    render: Callable
    revised: str  # date of this layout, as printed in the footer
    min_width_px: int
    min_height_px: int


TEMPLATES = {
    template.name: template
    for template in [
        Template(
            name=SAMPLE_NAME,
            description=(
                "Sample label: AC mark, user, date, large human-readable sample ID, QR of the "
                "sample ID at top right, a tall empty box at bottom left for a hand-drawn "
                "structure, and beside it optional Project (up to two lines), State (Solid or "
                "Liquid) and Location lines, with the template name and date in the bottom "
                "right corner. Designed for 50 x 30 mm stock on the B1. Replaces sample_v1."
            ),
            fields=SampleV2,
            render=render_sample,
            revised=SAMPLE_REVISED,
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
