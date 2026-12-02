import json

import pytest

from copilot.ui.handoff_center import script_safe_json


@pytest.mark.parametrize("nasty", [
    "</script><script>alert(1)</script>",
    "<!-- <script>",
    "a & b <b>bold</b>",
    "line1\nline2 end ",
    'quote " backslash \\ and ```fences```',
])
def test_embedded_prompt_cannot_break_out_of_the_script_tag(nasty):
    out = script_safe_json(nasty)
    for forbidden in ("<", ">", "&", " ", " "):
        assert forbidden not in out
    assert json.loads(out) == nasty          # and the browser still receives the exact original text
