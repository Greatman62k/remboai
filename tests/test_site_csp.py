"""Keep the static site's restrictive CSP aligned with its HTML."""
from __future__ import annotations

import base64
import hashlib
import re
from html.parser import HTMLParser
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


class InlineContent(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.script_text: list[str] = []
        self.inline_attributes: list[tuple[str, str]] = []
        self._in_inline_script = False
        self._script_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        normalized = {name.lower(): value for name, value in attrs}
        self.inline_attributes.extend(
            (tag, name) for name in normalized if name == "style" or name.startswith("on")
        )
        if tag.lower() == "script" and "src" not in normalized:
            self._in_inline_script = True
            self._script_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_inline_script:
            self.script_text.append("".join(self._script_parts))
            self._in_inline_script = False

    def handle_data(self, data: str) -> None:
        if self._in_inline_script:
            self._script_parts.append(data)


def _site_html() -> list[Path]:
    return sorted((ROOT / "site").rglob("*.html"))


def _csp() -> str:
    caddy = (ROOT / "deploy/Caddyfile").read_text()
    match = re.search(r'Content-Security-Policy "([^"]+)"', caddy)
    assert match, "Caddy must define the browser Content-Security-Policy"
    return match.group(1)


def test_csp_hashes_every_inline_site_script_without_unsafe_inline():
    policy = _csp()
    script_src = next(
        directive for directive in policy.split(";") if directive.strip().startswith("script-src ")
    )
    for path in _site_html():
        parser = InlineContent()
        parser.feed(path.read_text())
        for script in parser.script_text:
            digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
            assert f"'sha256-{digest}'" in script_src, f"missing CSP hash for {path}"
    assert "'unsafe-inline'" not in policy
    assert "'unsafe-eval'" not in policy


def test_site_has_no_inline_styles_or_event_handlers():
    for path in _site_html():
        parser = InlineContent()
        parser.feed(path.read_text())
        assert not parser.inline_attributes, f"inline attributes in {path}: {parser.inline_attributes}"
    assert "style-src-attr 'none'" in _csp()
    assert "script-src-attr 'none'" in _csp()
    assert "img-src 'self'" in _csp()
    assert "img-src 'self' data:" not in _csp()
