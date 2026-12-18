"""Optional speech-language identification using a user-supplied local model."""
from __future__ import annotations

import math
from pathlib import Path
import subprocess
import tempfile

ALIASES = {'zh-cn': 'zh', 'zh-tw': 'zh', '中文': 'zh', '普通话': 'zh',
           'english': 'en', '英文': 'en', '马来语': 'ms', 'malay': 'ms'}


def normalize_language(value: str) -> str:
    value = value.strip().lower()
    return ALIASES.get(value, value)


def decide(samples: list[dict], settings: dict) -> dict:
    targets = {normalize_language(v) for v in settings['targets']}
    threshold = settings.get('min_probability', 0.8)
    confident = [s for s in samples if s.get('speech') and s.get('probability', 0) >= threshold]
    # A confident non-target sample is a mismatch; incomplete/uncertain samples
    # remain unknown instead of falsely claiming all speech matches.
    if any(s['language'] not in targets for s in confident):
        status = 'mismatch'
    elif samples and len(confident) == len(samples):
        status = 'match'
    else:
        status = 'unknown'
    accepted = status == 'match' or (status == 'unknown' and settings.get('unknown_policy', 'review') == 'keep')
    return {'status': status, 'accepted': accepted, 'targets': sorted(targets),
            'method': 'sampled_audio_local_whisper', 'samples': samples,
            'unknown_policy': settings.get('unknown_policy', 'review')}


def check_language(media: Path, duration: float, config: dict) -> dict:
    settings = config.get('language', {})
    if not settings.get('enabled'):
        return {'status': 'disabled', 'accepted': True}
    model_path = Path(settings.get('model_path', ''))
    if not settings.get('model_path') or not model_path.is_dir():
        raise ValueError('Language identification requires a local model_path')
    from faster_whisper import WhisperModel
    model = WhisperModel(str(model_path), device='cpu', compute_type='int8', cpu_threads=4, local_files_only=True)
    duration = duration if math.isfinite(duration) and duration > 0 else 30
    length = min(30, duration)
    offsets = sorted({round(max(0, (duration - length) * fraction), 2) for fraction in (0.05, 0.5, 0.9)})
    samples = []
    with tempfile.TemporaryDirectory(prefix='language-') as directory:
        for index, offset in enumerate(offsets):
            audio = Path(directory) / f'{index}.wav'
            subprocess.run([config.get('tools', {}).get('ffmpeg', 'ffmpeg'), '-v', 'error',
                            '-ss', str(offset), '-i', str(media), '-t', str(length),
                            '-vn', '-ac', '1', '-ar', '16000', '-y', str(audio)],
                           check=True, capture_output=True, timeout=60)
            segments, info = model.transcribe(str(audio), beam_size=1, vad_filter=True)
            speech = any(segment.text.strip() for segment in segments)
            samples.append({'offset_seconds': offset, 'length_seconds': length,
                            'language': normalize_language(info.language),
                            'probability': float(info.language_probability), 'speech': speech})
    return decide(samples, settings)
