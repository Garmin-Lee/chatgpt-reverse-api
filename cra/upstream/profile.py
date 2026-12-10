"""浏览器指纹：TLS 指纹（curl_cffi 的 impersonate）和请求头要对得上，同一个账号一直用同一份。"""
from __future__ import annotations

from dataclasses import dataclass

DEFAULT_IMPERSONATE = "chrome146"


@dataclass(frozen=True)
class BrowserProfile:
    impersonate: str
    user_agent: str
    sec_ch_ua: str
    platform: str = '"Windows"'
    mobile: str = "?0"
    accept_language: str = "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7"

    @classmethod
    def chrome(cls, impersonate: str = DEFAULT_IMPERSONATE) -> "BrowserProfile":
        digits = "".join(ch for ch in impersonate if ch.isdigit()) or "146"
        major = digits[:3] if len(digits) >= 3 else digits
        return cls(
            impersonate=impersonate,
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/%s.0.0.0 Safari/537.36" % major
            ),
            sec_ch_ua='"Google Chrome";v="%s", "Chromium";v="%s", "Not_A Brand";v="24"' % (major, major),
        )

    def client_hints(self) -> dict[str, str]:
        return {
            "Sec-Ch-Ua": self.sec_ch_ua,
            "Sec-Ch-Ua-Mobile": self.mobile,
            "Sec-Ch-Ua-Platform": self.platform,
        }
