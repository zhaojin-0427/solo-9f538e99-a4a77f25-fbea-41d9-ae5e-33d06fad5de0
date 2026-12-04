"""基于 API Key 的简易角色鉴权。

* umpire（裁判）：报新球 + 更正旧球；
* assistant（助理）：只能报新球。

请求头 ``X-API-Key``，在 /docs 页面点右上角 Authorize 即可演示。
"""

from __future__ import annotations

from typing import Literal

from fastapi import HTTPException, Security
from fastapi.security import APIKeyHeader

from .config import settings

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

Role = Literal["umpire", "assistant"]


def require_role(*allowed: Role):
    def checker(api_key: str | None = Security(api_key_header)) -> Role:
        if not api_key:
            raise HTTPException(status_code=401, detail="缺少 X-API-Key 请求头")
        if api_key == settings.umpire_api_key:
            role: Role = "umpire"
        elif api_key == settings.assistant_api_key:
            role = "assistant"
        else:
            raise HTTPException(status_code=401, detail="API Key 无效")
        if role not in allowed:
            raise HTTPException(
                status_code=403,
                detail=f"角色 {role} 无权执行该操作，需要 {list(allowed)} 之一",
            )
        return role

    return checker
