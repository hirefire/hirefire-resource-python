from typing import Any

from hirefire_resource.middleware import asgi, inner_app

__all__ = ["HireFireMiddleware"]


class HireFireMiddleware(asgi.HireFireMiddleware):
    def __init__(self, app: Any) -> None:
        super().__init__(inner_app(app, "asgi_app"))
