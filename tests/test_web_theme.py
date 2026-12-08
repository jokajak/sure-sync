"""Exercise the shared theme controls and saved appearance behavior offline."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"


@pytest.mark.parametrize(
    ("template", "page_script"),
    [
        ("index.html", "/static/app.js"),
        ("accounts.html", "/static/app.js"),
        ("upload.html", "/static/upload.js"),
    ],
)
def test_theme_button_is_shared(template, page_script):
    env = Environment(loader=FileSystemLoader(WEB / "templates"), autoescape=True)
    html = env.get_template(template).render(sure_accounts=[], uploads=[], accounts=[])
    assert html.count('id="theme-toggle"') == 1
    assert '<button type="button" class="theme-toggle"' in html
    for mode in ("system", "light", "dark"):
        assert f'class="theme-icon theme-icon-{mode}"' in html
    assert html.index('src="/static/theme.js"') < html.index('href="/static/style.css"')
    assert f'src="{page_script}" defer' in html


def test_theme_preferences():
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is required in CI to run theme preference tests")
        pytest.skip("node is not installed")
    subprocess.run(
        [
            node,
            str(ROOT / "tests/js/theme_harness.js"),
            str(WEB / "static/theme.js"),
        ],
        timeout=30,
        check=True,
    )
