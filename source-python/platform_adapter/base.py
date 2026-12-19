"""
通用输入法操作系统适配层抽象基类 (Platform Adapter Base)
保持核心业务逻辑（Sherpa-onnx、SenseVoice、Qwen、词典）100% 平台无关。
"""
from abc import ABC, abstractmethod
from typing import Optional, Dict, Any, Tuple


class BasePlatformInjector(ABC):
    """
    跨平台文本注入与上下文感知抽象接口：
    - macOS: AXUIElement (AXValue / AXSelectedText) + Quartz HID
    - Windows: UI Automation (IUIAutomationTextRange) + SendInput
    - Linux / Mobile: X11/Wayland / InputConnection
    """

    @abstractmethod
    def is_available(self) -> bool:
        """检查当前平台适配驱动是否具备系统权限"""
        pass

    @abstractmethod
    def insert_text(self, text: str) -> bool:
        """
        在当前激活窗口光标处无痕插入文本。
        返回 True 表示内存直写成功；False 表示需降级模拟按键或剪贴板。
        """
        pass

    @abstractmethod
    def replace_draft(self, num_backspaces: int, new_text: str) -> bool:
        """
        原子替换当前输入框中的草稿内容。
        若支持 AXSelectedTextRange，直接选区覆盖（0 退格按键延迟）；
        若不支持，返回 False 走底层逐键退格回退逻辑。
        """
        pass

    @abstractmethod
    def get_focused_context(self, max_chars: int = 120) -> Optional[Dict[str, Any]]:
        """
        获取当前前台应用焦点输入框的上下文信息（用于读屏补全与大模型 Prompt）。
        返回:
            {
                "app_name": str,
                "bundle_id": str,
                "role": str,
                "text_before": str,
                "selected_text": str,
                "text_after": str,
                "is_secure": bool,  # 是否密码框
            }
        """
        pass

    @abstractmethod
    def get_focused_input_bounds(self) -> Optional[Tuple[float, float, float, float]]:
        """
        获取当前前台激活输入框或光标的屏幕绝对包围盒 (x, y, width, height)。
        若成功返回 (x, y, w, h)，失败或不支持返回 None (坐标体系标准化为屏幕左下角原点)。
        """
        pass

    def capture_focus_anchor(self) -> Optional[Dict[str, Any]]:
        """捕获当前焦点控件的轻量级锚点，用于防跨窗口/跨控件误删"""
        return None

    def is_focus_anchor_matched(self, anchor: Optional[Dict[str, Any]]) -> bool:
        """检查当前焦点是否与录音开始时的锚点保持一致"""
        return True

    def release_focus_anchor(self, anchor: Optional[Dict[str, Any]]):
        """释放焦点锚点占用的底层资源"""
        pass

