"""Static files of the admin console (APR-7, ADR-0023).

The console page loads its CSS, JS, fonts and mark from `/admin/ui/static/<name>`. The page,
`app.js` and `app.css` are built by Vite into `ui/dist/` and committed. Only the names in
`STATIC_FILES` are served; the URL never becomes a path (no traversal, no directory listing).
The files hold no bench data, so they need no token. The shared design files (tokens, components,
fonts, mark) live in `benchwarden/design/` and are byte-identical copies of `docs/design/`.
"""

from __future__ import annotations

from importlib import resources
from importlib.resources.abc import Traversable

_PACKAGE = resources.files("benchwarden")
_DESIGN = _PACKAGE / "design"
_DIST = _PACKAGE / "admin" / "ui" / "dist"

_FONTS = [
    "barlow-latin-400-normal.woff2",
    "barlow-latin-500-normal.woff2",
    "barlow-latin-600-normal.woff2",
    "barlow-latin-700-normal.woff2",
    "barlow-condensed-latin-600-normal.woff2",
    "jetbrains-mono-latin-400-normal.woff2",
    "jetbrains-mono-latin-500-normal.woff2",
]

STATIC_FILES: dict[str, Traversable] = {
    "tokens.css": _DESIGN / "tokens.css",
    "components.css": _DESIGN / "components.css",
    "fonts.css": _DESIGN / "fonts.css",
    "mark.svg": _DESIGN / "assets" / "mark.svg",
    "favicon.svg": _DESIGN / "assets" / "favicon.svg",
    **{name: _DESIGN / "fonts" / name for name in _FONTS},
}
# The console's own build is not part of the open-source tree; serve it only where it ships.
STATIC_FILES.update(
    {name: _DIST / name for name in ("app.css", "app.js") if (_DIST / name).is_file()}
)

_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}


def read_static(name: str) -> tuple[bytes, str] | None:
    """The bytes and media type of an allow-listed console file, or None. Reads package data."""
    file = STATIC_FILES.get(name)
    if file is None:
        return None
    return file.read_bytes(), _TYPES[name[name.rindex(".") :]]
