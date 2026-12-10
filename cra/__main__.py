"""启动：python -m cra（或安装后运行 cra）。"""
from __future__ import annotations

import logging

import uvicorn

from .config import Settings
from .web.app import create_app


def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _, created = settings.ensure_admin_key()
    log = logging.getLogger("cra")
    if created:
        log.warning("没有设置 CRA_ADMIN_KEY，已生成管理密钥并保存在 %s（只显示在这个文件里）",
                    (settings.data_dir / "admin_key.txt").resolve())
    if not settings.static_api_keys:
        log.info("还没有调用密钥：登录管理后台 /admin/ 新建一个")
    app = create_app(settings)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level=settings.log_level, proxy_headers=settings.trust_proxy_headers,
                forwarded_allow_ips="*" if settings.trust_proxy_headers else None)


if __name__ == "__main__":
    main()
