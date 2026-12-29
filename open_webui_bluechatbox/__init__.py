"""BlueChatBox for Open WebUI. Loaded by the BlueChatBox function in Open WebUI (function/bluechatbox.py)."""

from .client import VERSION as __version__
from .service import Settings, restart, stop, use_tool

__all__ = ["Settings", "restart", "stop", "use_tool", "__version__"]
