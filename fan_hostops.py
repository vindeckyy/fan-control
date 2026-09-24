"""The dashboard's host-side methods, shared by both desktop shells.

The React dashboard calls a few methods that only the shell can answer - file
dialogs, the clipboard, and the daemon RPCs that fetch what gets written. GTK
answers them in-process (fan_gtk.py), the Windows shell over its loopback
bridge (fan_windows_gui.py). The method names and the shape of what gets
written are the same on both, so they live here.
"""

from __future__ import annotations

import json
import pathlib

#: Methods the shell answers itself; everything else goes to the daemon.
HOST_METHODS = frozenset({
    "diagnostics.copy",
    "history.pick_export",
    "diagnostics.pick_export",
    "curves.pick_export",
    "curves.pick_import",
})

#: Host methods that need a file dialog; the rest act immediately.
DIALOG_METHODS = HOST_METHODS - {"diagnostics.copy"}

HISTORY_EXPORT_NAME = "fan-history.csv"
#: Upper bound on control ticks requested per ``history.export`` page. The
#: daemon shrinks the page until the reply fits — one tick is a row per fan and
#: per sensor, so a fixed size cannot be safe — and the loop below advances by
#: the tick count it returns.
EXPORT_PAGE_SAMPLES = 2000
DIAGNOSTICS_EXPORT_NAME = "fan-diagnostics.json"
CURVE_IMPORT_NAME = "curve.json"


def export_history_csv(rpc):
    """The whole history as one CSV document, paged to fit the reply limit.

    The daemon appends a tick every control interval, so a real history is far
    larger than a single reply; asking for all of it at once used to be refused
    outright. Pages are stitched here, the header is written once, and the loop
    advances by the page's own tick count because the daemon may return fewer
    than requested (``partial`` says it resized the page to fit the reply).

    A page that came from the degraded in-memory ring raises instead of
    returning a document that silently stops where the database failed: the
    callers write the file only when this returns.
    """
    lines = []
    offset = 0
    while True:
        page = rpc.handle("history.export", {"offset": offset, "limit": EXPORT_PAGE_SAMPLES})
        if page.get("degraded"):
            raise RuntimeError(
                "history export stopped early: the history database is unavailable, "
                "so the file would be incomplete"
            )
        rows = [line for line in page["csv"].splitlines() if line]
        if rows and not lines:
            lines.append(rows[0])
        lines.extend(rows[1:])
        samples = int(page.get("samples", 0))
        if samples <= 0:
            return "\n".join(lines) + "\n"
        offset += samples


def curve_export_name(params):
    """Suggested file name for ``curves.pick_export``."""
    return f"{params.get('name', 'curve')}.json"


def curve_export_text(exported):
    """File body for ``curves.pick_export``."""
    return json.dumps(exported, indent=2, default=str)


def curve_import_params(data, path):
    """``curves.set`` params for a curve file the user picked.

    Curves exported by an older build used ``curve`` instead of ``points`` and
    may omit the name or the temperature source.
    """
    return {
        "name": data.get("name") or pathlib.Path(path).stem,
        "points": data.get("points") or data.get("curve"),
        "temp_source": data.get("temp_source", "max"),
    }
