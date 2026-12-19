"""
操作系统平台适配层统一入口
自动根据宿主操作系统（macOS / Windows / Linux）挂载对应无障碍注入与环境感知驱动。
"""
import sys
from typing import Optional
from .base import BasePlatformInjector

_ACTIVE_INJECTOR: Optional[BasePlatformInjector] = None


def get_platform_injector() -> BasePlatformInjector:
    """获取单例平台注入驱动"""
    global _ACTIVE_INJECTOR
    if _ACTIVE_INJECTOR is not None:
        return _ACTIVE_INJECTOR

    if sys.platform == "darwin":
        from .macos import MacOSPlatformInjector
        _ACTIVE_INJECTOR = MacOSPlatformInjector()
    else:
        # 非 macOS 平台的预留存根（后续用于 Windows UI Automation 接入）
        class GenericFallbackInjector(BasePlatformInjector):
            def is_available(self) -> bool:
                return False

            def insert_text(self, text: str) -> bool:
                return False

            def replace_draft(self, num_backspaces: int, new_text: str) -> bool:
                return False

            def get_focused_context(self, max_chars: int = 120):
                return None

        _ACTIVE_INJECTOR = GenericFallbackInjector()

    return _ACTIVE_INJECTOR
