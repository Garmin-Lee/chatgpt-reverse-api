"""配置：全部来自环境变量（前缀 CRA_），没有配置文件。"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get("CRA_" + name, default).strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    value = _env(name, "1" if default else "0").lower()
    return value in ("1", "true", "yes", "on")


@dataclass
class Settings:
    host: str = "0.0.0.0"
    port: int = 8080
    data_dir: Path = Path("data")
    admin_key: str = ""
    static_api_keys: list[str] = field(default_factory=list)
    default_proxy: str = ""
    impersonate: str = "chrome146"
    timezone: str = "Asia/Shanghai"
    refresh_interval: int = 600
    max_upload_mb: int = 20
    trust_proxy_headers: bool = False
    allow_remote_images: bool = False
    log_level: str = "info"
    call_retention_days: int = 30

    @classmethod
    def from_env(cls) -> "Settings":
        keys = [k.strip() for k in _env("API_KEYS").split(",") if k.strip()]
        return cls(
            host=_env("HOST", "0.0.0.0"),
            port=_int("PORT", 8080),
            data_dir=Path(_env("DATA_DIR", "data")),
            admin_key=_env("ADMIN_KEY"),
            static_api_keys=keys,
            default_proxy=_env("PROXY"),
            impersonate=_env("IMPERSONATE", "chrome146"),
            timezone=_env("TIMEZONE", "Asia/Shanghai"),
            refresh_interval=max(60, _int("REFRESH_INTERVAL", 600)),
            max_upload_mb=max(1, _int("MAX_UPLOAD_MB", 20)),
            trust_proxy_headers=_bool("TRUST_PROXY_HEADERS", False),
            allow_remote_images=_bool("ALLOW_REMOTE_IMAGES", False),
            log_level=_env("LOG_LEVEL", "info").lower(),
            call_retention_days=max(1, _int("CALL_RETENTION_DAYS", 30)),
        )

    def ensure_admin_key(self) -> tuple[str, bool]:
        """没配 CRA_ADMIN_KEY 时生成一个存到数据目录（只有这台机器能看到），返回 (密钥, 是否新生成)。"""
        if self.admin_key:
            return self.admin_key, False
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.data_dir / "admin_key.txt"
        if path.exists():
            self.admin_key = path.read_text(encoding="utf-8").strip()
            if self.admin_key:
                return self.admin_key, False
        self.admin_key = secrets.token_urlsafe(24)
        path.write_text(self.admin_key + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return self.admin_key, True
