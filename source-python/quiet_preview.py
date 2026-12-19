"""Control-only preview heuristic; never alters PCM, VAD or ASR results.

小声判定只决定"要不要把未定稿的流式文字写进输入框"，不改变收音、增益、
VAD 或识别结果。判定必须真正接近耳语才成立，否则用户正常说话会被判成
小声、所有软件都没有流式滚动。
"""
import math

# 判定门槛（工程候选，依据实测电平收紧）：
# - 音量需求（目标值/当前电平）≥ 20：即电平不到目标的 1/20，约等于耳语；
# - 信噪比 ≤ 4：说话与底噪几乎同量级；
# - 连续 480ms 才锁定，避免句首换气/起音误判。
QUIET_DEMAND = 20.0
QUIET_SNR = 4.0
QUIET_LATCH_SAMPLES = 7680
NORMAL_LATCH_SAMPLES = 2560


def feedback_text(level, processing=False, phase=0):
    """Ten honest level segments; processing cycles one of three dots."""
    if processing:
        dots = ['·', '·', '·']
        dots[int(phase) % 3] = '●'
        return '   '.join(dots)
    value = float(level)
    if not math.isfinite(value):
        value = 0.0
    lit = max(0, min(10, int(max(0.0, min(1.0, value)) * 10)))
    return '▮' * lit + '▯' * (10 - lit)


class QuietPreviewState:
    """Hold preview for 480ms of qualifying signal; latch quiet for this session.

    These thresholds are a conservative UI heuristic, not a speech/identity
    detector. 'pending' means insufficient evidence, not 'recognition working'.
    A fresh instance belongs to each accepted recording session.
    """
    def __init__(self):
        self.mode = 'pending'
        self._quiet_samples = 0
        self._normal_samples = 0
        self.disabled = False

    @property
    def suppress(self):
        return self.mode != 'normal'

    def force_quiet(self):
        """本版关闭流式：不写任何未定稿草稿，只保留音平条与定稿一次写入。"""
        self.disabled = True
        self.mode = 'quiet'
        self._quiet_samples = 0
        self._normal_samples = 0

    def force_normal(self):
        """非耳机（内置/有线）不参与小声判定，直接按正常音量处理且不再改变。"""
        self.disabled = True
        self.mode = 'normal'
        self._quiet_samples = 0
        self._normal_samples = 0

    def observe(self, rms, noise_floor, target_rms, samples, min_rms):
        if self.disabled:
            return
        values = (rms, noise_floor, target_rms, min_rms)
        if (not all(math.isfinite(v) for v in values)
                or rms <= 0 or target_rms <= 0 or samples <= 0):
            return
        if self.mode == 'quiet':
            return
        # Silence must neither train the state nor open the preview.
        if rms < max(min_rms, 1e-6):
            self._quiet_samples = self._normal_samples = 0
            return
        gain_demand = target_rms / max(rms, 1e-6)
        snr = rms / max(noise_floor, 1e-6)
        if gain_demand >= QUIET_DEMAND and snr <= QUIET_SNR:
            self._quiet_samples += samples
            self._normal_samples = 0
            if self._quiet_samples >= QUIET_LATCH_SAMPLES:
                self.mode = 'quiet'
        else:
            self._normal_samples += samples
            self._quiet_samples = 0
            if self._normal_samples >= NORMAL_LATCH_SAMPLES:
                self.mode = 'normal'
