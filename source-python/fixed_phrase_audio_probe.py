"""Explicit one-session diagnostic file sink. Never opens a device or network."""
import json
import os
from pathlib import Path
import wave
import numpy as np

MAX_SAMPLES = 20 * 16000

def save_pair(directory, raw, model_input, *, session, segment, profile_type='unknown', asr_attempt=1):
    if type(session) is not int or session <= 0 or type(segment) is not int or segment != 0:
        raise ValueError('Invalid diagnostic identity')
    if type(asr_attempt) is not int or asr_attempt not in (1, 2):
        raise ValueError('Invalid ASR attempt')
    arrays = (np.asarray(raw), np.asarray(model_input))
    if any(a.ndim != 1 or a.dtype not in (np.dtype('float32'), np.dtype('float64')) for a in arrays):
        raise ValueError('Invalid diagnostic arrays')
    if len(arrays[0]) != len(arrays[1]) or not 2000 <= len(arrays[0]) <= MAX_SAMPLES:
        raise ValueError('Invalid diagnostic duration')
    if any(not bool(np.isfinite(a).all()) for a in arrays):
        raise ValueError('Nonfinite diagnostic audio')
    target = Path(directory)
    if not target.is_absolute() or target.resolve() != target or not target.parent.is_dir():
        raise ValueError('Invalid explicit destination')
    # Exclusive mkdir is the on-disk once-only marker. Never reuse or overwrite.
    target.mkdir(mode=0o700, exist_ok=False)
    def output(name):
        return os.fdopen(os.open(target/name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb')
    metadata = {'session': session, 'segment': segment, 'sample_rate': 16000,
                'samples': len(arrays[0]), 'duration_seconds': len(arrays[0])/16000,
                'profile_type': profile_type if profile_type in ('builtin','bluetooth','wired') else 'unknown',
                'asr_attempt': asr_attempt, 'metrics': {}}
    for name, array in zip(('raw', 'model-input'), arrays):
        with output(name+'.npy') as f:
            np.save(f, array, allow_pickle=False)
        pcm = (np.clip(array.astype(np.float64), -1.0, 1.0-1.0/32768)*32768).astype('<i2')
        with output(name+'.wav') as f:
            with wave.open(f, 'wb') as w:
                w.setnchannels(1);w.setsampwidth(2);w.setframerate(16000)
                w.writeframes(pcm.tobytes())
        metadata['metrics'][name] = {
            'rms': float(np.sqrt(np.mean(array.astype(np.float64)**2))),
            'peak': float(np.max(np.abs(array))),
            'dc': float(np.mean(array.astype(np.float64))),
            'near_full_scale_fraction': float(np.mean(np.abs(array)>=0.99))}
    with output('metadata.json') as f:
        f.write((json.dumps(metadata,ensure_ascii=False,indent=2)+'\n').encode())
    return metadata
