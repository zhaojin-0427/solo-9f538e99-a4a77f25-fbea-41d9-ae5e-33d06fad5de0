"""运行配置，全部可由环境变量覆盖。"""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    # SQLite 数据库文件路径；docker-compose 中覆盖为 /data/badminton.db
    db_path: str = os.getenv("SCORE_DB_PATH", "data/badminton.db")
    umpire_api_key: str = os.getenv("UMPIRE_API_KEY", "umpire-key")
    assistant_api_key: str = os.getenv("ASSISTANT_API_KEY", "assistant-key")
    # 写入事务获取锁的等待时间（毫秒），并发入账时后到者等待先到者提交
    busy_timeout_ms: int = int(os.getenv("SQLITE_BUSY_TIMEOUT_MS", "5000"))


settings = Settings()
