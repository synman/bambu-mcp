"""public_url.py: links a caller can open, and whether this machine has a screen to open them on.

BAMBU_MCP_PUBLIC_HOST   host name in every link the server hands out. Default: localhost.
BAMBU_MCP_OPEN_BROWSER  0 when the server runs with no desktop, as in a container. Default: 1.
                        The show-me tools then open nothing and return the link.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import quote

# Pages and images the tools write, and the only names /api/generated serves.
GENERATED_DIR = Path("/tmp")
_STAMP = r"_\d{8}-\d{6}_[0-9a-f]{6}"
_GENERATED = re.compile(r"(plate_viewer_|plate_layout_)[^/\\\x00]+\.(html|png)|bambu_job_state_[^/\\\x00]+\.jpg"
                        rf"|photo_[A-Za-z0-9_-]+{_STAMP}\.png|flow_report_(tiles|texture|tower|ranked){_STAMP}\.html|flow_sheet{_STAMP}\.png")


def public_host() -> str:
    return os.environ.get("BAMBU_MCP_PUBLIC_HOST", "").strip() or "localhost"


def base(port: int) -> str:
    return f"http://{public_host()}:{port}"


def has_desktop() -> bool:
    return os.environ.get("BAMBU_MCP_OPEN_BROWSER", "1").strip().lower() not in ("0", "false", "no", "off")


def generated_file(name: str) -> Path | None:
    """The file /api/generated may serve under this name, or None. A symlink is refused, never followed."""
    if not _GENERATED.fullmatch(name):
        return None
    path = GENERATED_DIR / name
    return path if path.is_file() and not path.is_symlink() else None


def generated_url(path: str | Path) -> str | None:
    """The link for a file a show-me tool wrote, or None while the REST API is not running."""
    import api_server
    port = api_server.get_port()
    return f"{base(port)}/api/generated?file={quote(Path(path).name, safe='')}" if port else None
