"""kemo-agent Web 后端包。"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from web.app import create_app as create_app
    from web.service import WebRunService as WebRunService

__all__ = ["create_app", "WebRunService"]


def __getattr__(name: str):
    if name == "create_app":
        from web.app import create_app
        return create_app
    if name == "WebRunService":
        from web.service import WebRunService
        return WebRunService
    raise AttributeError(name)
