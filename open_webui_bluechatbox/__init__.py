"""BlueChatBox for Open WebUI. Loaded by the BlueChatBox function in Open WebUI (function/bluechatbox.py)."""

from .client import VERSION as __version__
from .service import Settings, restart, stop

__all__ = ["Settings", "restart", "stop", "__version__"]
