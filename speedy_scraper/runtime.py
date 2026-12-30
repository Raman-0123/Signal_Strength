"""Runtime detection shared by Streamlit pages and detached workers."""
from __future__ import annotations

import os
import sys


def requires_headless() -> bool:
    """A hosted service or Linux process without a display cannot open windows."""
    hosted = any(
        os.environ.get(key, "").lower() not in {"", "0", "false", "no"}
        for key in (
            "SPEEDY_HEADLESS", "STREAMLIT_SHARING_MODE", "STREAMLIT_CLOUD",
            "CODESPACES", "RENDER",
        )
    )
    return hosted or (
        sys.platform.startswith("linux")
        and not os.environ.get("DISPLAY")
        and not os.environ.get("WAYLAND_DISPLAY")
    )
