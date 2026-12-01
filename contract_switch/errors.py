"""业务错误类型：合作方服务与财务服务共用。"""
from __future__ import annotations

from typing import Any


class ContractError(Exception):
    """业务错误，映射为 HTTP 响应。"""

    def __init__(self, code: str, message: str, status: int = 409,
                 details: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or []


class NotFound(ContractError):
    def __init__(self, message: str):
        super().__init__("not_found", message, status=404)


class Conflict(ContractError):
    def __init__(self, code: str, message: str,
                 details: list[dict[str, Any]] | None = None):
        super().__init__(code, message, status=409, details=details)


class Unavailable(ContractError):
    def __init__(self, code: str, message: str):
        super().__init__(code, message, status=400)
