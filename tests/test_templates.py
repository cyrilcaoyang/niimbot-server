import datetime

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_service import CountPrinter

from niimbot_server.api import create_app
from niimbot_server.models import Settings
from niimbot_server.printing import PreparedLabel
from niimbot_server.protocol import decode_png
from niimbot_server.templates import TEMPLATES, render_template

FULL = {
    "sample_id": "TEST-20261223-01",
    "user": "Yang Cao",
    "date": "2026-12-23",
    "project": "Project name",
    "state": "Solid",
    "location": "LM472 desiccator",
}
B1 = Settings(profile="b1")


def pixels(label):
    with decode_png(label.request.png_base64, 384) as image:
        return image.size, image.tobytes()


def test_SDL2_Samples_v2_fills_the_stock_and_is_deterministic():
    first = render_template(B1, "SDL2_Samples_v2", FULL, 50, 30)
    size, data = pixels(first)
    assert size == (384, 239)
    assert data == pixels(render_template(B1, "SDL2_Samples_v2", FULL, 50, 30))[1]
    # A separate job per render: a preview is never an implicit resubmission.
    assert (
        first.request.job_id != render_template(B1, "SDL2_Samples_v2", FULL, 50, 30).request.job_id
    )
    first.validate_for(B1)


def test_every_field_changes_the_label():
    baseline = pixels(render_template(B1, "SDL2_Samples_v2", FULL, 50, 30))[1]
    for field in FULL:
        other = {"date": "2026-01-02", "state": "Liquid"}.get(field, "Other")
        changed = {**FULL, field: other}
        assert pixels(render_template(B1, "SDL2_Samples_v2", changed, 50, 30))[1] != baseline, field
    payload = {**FULL, "qr_payload": "https://example.invalid/s/1"}
    assert pixels(render_template(B1, "SDL2_Samples_v2", payload, 50, 30))[1] != baseline


def test_only_sample_id_is_required_and_date_defaults_to_today():
    minimal = pixels(render_template(B1, "SDL2_Samples_v2", {"sample_id": "S-1"}, 50, 30))[1]
    today = {"sample_id": "S-1", "date": datetime.date.today().isoformat()}
    assert pixels(render_template(B1, "SDL2_Samples_v2", today, 50, 30))[1] == minimal


def test_long_values_fit_beside_the_structure_window_and_state_ignores_case():
    # A long location was refused by the first layout's ~90-dot handling column.
    fields = {**FULL, "state": "liquid", "location": "LM472 desiccator, RT"}
    capitalised = pixels(
        render_template(B1, "SDL2_Samples_v2", {**fields, "state": "Liquid"}, 50, 30)
    )
    assert pixels(render_template(B1, "SDL2_Samples_v2", fields, 50, 30)) == capitalised
    with decode_png(
        render_template(B1, "SDL2_Samples_v2", fields, 50, 30).request.png_base64, 384
    ) as im:
        # The structure window is taller than wide and its interior is left blank.
        assert im.crop((10, 100, 178, 229)).getextrema() == (255, 255)
        assert im.getpixel((6, 150)) == 0 and im.getpixel((181, 150)) == 0


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"sample_id": ""},
        {"sample_id": "two\nlines"},
        {"sample_id": "S-1", "unknown": "x"},
        {"sample_id": "S-1", "project": "p" * 49},
        {"sample_id": "S-1", "date": "yesterday"},
        {"sample_id": "S-1", "state": "Solid, pale yellow"},
        {"sample_id": "S-1", "storage": "Dry, Argon"},
        {"sample_id": "S-1", "experiment": "oxines-1a"},
        {"sample_id": "S-1", "quantity": "25 mg"},
    ],
)
def test_invalid_fields_are_refused(fields):
    with pytest.raises(ValidationError):
        render_template(B1, "SDL2_Samples_v2", fields, 50, 30)


def test_footer_names_the_template_and_the_old_name_is_gone():
    with decode_png(
        render_template(B1, "SDL2_Samples_v2", {"sample_id": "S-1"}, 50, 30).request.png_base64, 384
    ) as im:
        assert im.crop((300, 222, 378, 233)).getextrema()[0] == 0
    with pytest.raises(KeyError):
        render_template(B1, "sample_v1", {"sample_id": "S-1"}, 50, 30)


def test_project_wraps_onto_a_second_line_before_shrinking_or_refusing():
    def ink_rows(project):
        fields = {"sample_id": "S-1", "project": project}
        label = render_template(B1, "SDL2_Samples_v2", fields, 50, 30)
        with decode_png(label.request.png_base64, 384) as im:
            column = im.crop((194, 110, 378, 218))  # above the footer
            return {
                y
                for y in range(column.height)
                if column.crop((0, y, 184, y + 1)).getextrema()[0] == 0
            }

    one, two = ink_rows("Chelators"), ink_rows("radiopharma-inspired-chelators")
    assert max(two) > max(one) + 10  # the long name used a second row
    assert ink_rows("x" * 48)  # breaks mid-word when there is no space or hyphen
    with pytest.raises(ValueError, match="two lines"):
        render_template(B1, "SDL2_Samples_v2", {"sample_id": "S-1", "project": "W" * 48}, 50, 30)


def test_text_and_stock_that_cannot_fit_are_refused_not_shrunk_away():
    with pytest.raises(ValueError, match="fit legibly"):
        render_template(B1, "SDL2_Samples_v2", {"sample_id": "W" * 48}, 50, 30)
    with pytest.raises(ValueError, match="QR payload"):
        render_template(
            B1, "SDL2_Samples_v2", {"sample_id": "S-1", "qr_payload": "x" * 120}, 50, 30
        )
    with pytest.raises(ValueError, match="needs at least"):
        render_template(B1, "SDL2_Samples_v2", FULL, 50, 20)
    with pytest.raises(ValueError, match="needs at least"):
        render_template(Settings(), "SDL2_Samples_v2", FULL, 12.5, 30)  # D110_M head is 96 dots
    with pytest.raises(KeyError):
        render_template(B1, "missing", FULL, 50, 30)


def test_endpoints_render_without_claim_or_hardware(tmp_path):
    driver = CountPrinter()
    settings = Settings(profile="b1", journal=tmp_path / "jobs.sqlite3")
    with TestClient(create_app(settings, driver)) as client:
        listed = client.get("/templates").json()
        assert [t["name"] for t in listed] == list(TEMPLATES)
        assert listed[0]["fields_schema"]["required"] == ["sample_id"]
        assert listed[0]["revised"] == "2026-12-23"
        assert "/templates" in client.get("/llms.txt").text

        body = {"width_mm": 50, "length_mm": 30, "fields": FULL}
        response = client.post("/templates/SDL2_Samples_v2/render", json=body)
        assert response.status_code == 200
        rendered = response.json()
        label = PreparedLabel.model_validate(rendered["label"])
        assert rendered["approval_sha256"] == label.digest()
        assert (label.equipment_id, label.profile) == ("niimbot_b1", "b1")

        refusals = [
            ("/templates/missing/render", body, 404, "not_found"),
            ("/templates/SDL2_Samples_v2/render", {**body, "fields": {}}, 400, "invalid_fields"),
            ("/templates/SDL2_Samples_v2/render", {**body, "length_mm": 20}, 400, "invalid_label"),
            ("/templates/SDL2_Samples_v2/render", {**body, "density": 9}, 422, None),
        ]
        for path, payload, status, code in refusals:
            response = client.post(path, json=payload)
            assert response.status_code == status, path
            if code:
                assert response.json()["code"] == code
        assert "sample_id" in client.post(refusals[1][0], json=refusals[1][1]).json()["detail"]

        # Rendering is not printing: nothing reached the driver or the journal.
        assert driver.scans == driver.connections == driver.prints == 0
        assert client.get(f"/jobs/{label.request.job_id}").status_code == 404
        assert client.get("/status").json()["last_error"] is None


def test_rendered_label_prints_only_through_the_claimed_control(tmp_path):
    settings = Settings(profile="b1", journal=tmp_path / "jobs.sqlite3")
    with TestClient(create_app(settings)) as client:
        body = {"width_mm": 50, "length_mm": 30, "fields": FULL}
        request = client.post("/templates/SDL2_Samples_v2/render", json=body).json()["label"][
            "request"
        ]
        assert client.post("/control/print", json=request).status_code == 423
        claim = {"owner": "test", "session_id": "test"}
        headers = {"X-Claim-Token": client.post("/control/claim", json=claim).json()["claim_token"]}
        assert client.post("/control/connect", headers=headers).status_code == 200
        accepted = client.post("/control/print", json=request, headers=headers)
        assert accepted.status_code == 202
        assert accepted.json()["job_id"] == request["job_id"]
