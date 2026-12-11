"""IndexTTS-2.5 零样本语音引擎适配、独立文本分段与音频校验工具。"""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import subprocess
import wave

HIDDEN = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0

# IndexTTS-2.5 8 维情感向量顺序：[高兴, 愤怒, 悲伤, 害怕, 厌恶, 忧郁, 惊讶, 平静]
EMOTION_PRESETS: dict[str, dict] = {
    'calm': {'label': '冷静科普', 'vector': [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.75]},
    'warm': {'label': '温柔走心', 'vector': [0.15, 0.0, 0.12, 0.0, 0.0, 0.18, 0.0, 0.55]},
    'cheerful': {'label': '轻松开心', 'vector': [0.65, 0.0, 0.0, 0.0, 0.0, 0.0, 0.15, 0.20]},
    'playful': {'label': '吐槽惊讶', 'vector': [0.30, 0.0, 0.0, 0.0, 0.0, 0.0, 0.55, 0.15]},
    'melancholy': {'label': '低沉感伤', 'vector': [0.0, 0.0, 0.50, 0.0, 0.0, 0.40, 0.0, 0.10]},
    'passionate': {'label': '激动强调', 'vector': [0.45, 0.20, 0.0, 0.0, 0.0, 0.0, 0.35, 0.0]},
}

SUPPORTED_LANGS = ('ZH', 'EN', 'JA', 'ES', 'AR')
SUPPORTED_EXPORT_SR = (32000, 44100, 48000)
REF_AUDIO_SUFFIXES = {'.wav', '.mp3', '.m4a', '.flac', '.ogg', '.aac', '.wma'}


@dataclass
class SegmentPiece:
    index: int
    text: str
    paragraph_break: bool


def detect_engine_type(engine_dir: Path) -> str:
    """根据引擎目录结构识别内核类型；仅接受受支持的本地引擎目录。"""
    engine_dir = Path(engine_dir)
    if (engine_dir / 'indextts' / 'infer_v2_5.py').is_file():
        return 'indextts25'
    if (engine_dir / 'GPT_SoVITS' / 'TTS_infer_pack' / 'TTS.py').is_file():
        return 'gpt_sovits'
    raise ValueError('引擎目录中未找到 IndexTTS-2.5（indextts/infer_v2_5.py）或 GPT-SoVITS（GPT_SoVITS/TTS_infer_pack/TTS.py）。')


def engine_entry_file(engine_dir: Path, engine_type: str) -> Path:
    engine_dir = Path(engine_dir)
    if engine_type == 'indextts25':
        return engine_dir / 'indextts' / 'infer_v2_5.py'
    return engine_dir / 'GPT_SoVITS' / 'TTS_infer_pack' / 'TTS.py'


def resolve_default_runtime(engine_dir: Path, engine_type: str) -> Path:
    engine_dir = Path(engine_dir)
    if engine_type == 'indextts25':
        candidates = [
            engine_dir / '.venv' / 'Scripts' / 'python.exe',
            engine_dir / 'runtime' / 'python.exe',
            engine_dir / '.venv' / 'bin' / 'python',
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return candidates[0]
    return engine_dir / 'runtime' / 'python.exe'


def resolve_checkpoints_dir(engine_dir: Path, custom_checkpoints: str = '') -> Path:
    base = Path(str(custom_checkpoints)).expanduser().resolve() if str(custom_checkpoints or '').strip() else (Path(engine_dir) / 'checkpoints').resolve()
    if not (base / 'config.yaml').is_file():
        raise ValueError(f'找不到 IndexTTS-2.5 权重配置（{base / "config.yaml"}），请先确认 checkpoints 目录完整。')
    return base


def split_script(text: str) -> list[SegmentPiece]:
    """按空行与中英文句末标点自动分句，保留引文收尾引号。"""
    paragraphs = [p.strip() for p in re.split(r'\n\s*\n', text.strip()) if p.strip()]
    pieces: list[SegmentPiece] = []
    idx = 1
    for p_idx, para in enumerate(paragraphs):
        raw = [m.group(0).strip() for m in re.finditer(r'[^。！？!?；;\n]+[。！？!?；;]*[”」"\']?', para) if m.group(0).strip()]
        if not raw:
            raw = [para]
        for s_idx, sentence in enumerate(raw):
            pieces.append(SegmentPiece(index=idx, text=sentence, paragraph_break=(p_idx > 0 and s_idx == 0)))
            idx += 1
    return pieces


def fmt_srt_time(ms: int) -> str:
    ms = max(0, int(ms))
    hours = ms // 3_600_000
    ms %= 3_600_000
    minutes = ms // 60_000
    ms %= 60_000
    seconds = ms // 1000
    millis = ms % 1000
    return f'{hours:02}:{minutes:02}:{seconds:02},{millis:03}'


def _pcm_rms_and_peak(frames: bytes, sample_width: int) -> tuple[float, float]:
    if sample_width not in (1, 2, 3, 4):
        raise RuntimeError(f'不支持的 PCM 位深：{sample_width}')
    sample_count = len(frames) // sample_width
    if sample_count == 0:
        return 0.0, 0.0
    full_scale = float(1 << (sample_width * 8 - 1))
    sq = 0.0
    peak = 0
    for offset in range(0, sample_count * sample_width, sample_width):
        raw = frames[offset:offset + sample_width]
        val = (raw[0] - 128) if sample_width == 1 else int.from_bytes(raw, 'little', signed=True)
        mag = abs(val)
        if mag > peak:
            peak = mag
        sq += float(val) * val
    return math.sqrt(sq / sample_count) / full_scale, peak / full_scale


def validate_segment_wav(path: Path, text: str) -> dict[str, float | int]:
    """验证生成片段 WAV 格式合法、非静音且时长合理。"""
    try:
        with wave.open(str(path), 'rb') as wav:
            channels = wav.getnchannels()
            sample_width = wav.getsampwidth()
            frame_rate = wav.getframerate()
            frame_count = wav.getnframes()
            compression = wav.getcomptype()
            frames = wav.readframes(frame_count)
    except (OSError, EOFError, wave.Error) as exc:
        raise RuntimeError('WAV 文件损坏或无法读取') from exc
    if channels < 1 or frame_rate <= 0 or frame_count <= 0 or compression != 'NONE':
        raise RuntimeError('WAV 参数无效或不是未压缩 PCM')
    duration_ms = round(frame_count * 1000 / frame_rate)
    # 剥离 IndexTTS-2.5 拼音标注 <字|PINYIN> 后估算有效字数
    clean = re.sub(r'<([^|>\n]+)\|[^>\n]+>', r'\1', text)
    spoken_chars = len(re.sub(r'\s|[^\w\u4e00-\u9fff]', '', clean))
    expected_min_ms = max(350, min(2200, spoken_chars * 45))
    if duration_ms < expected_min_ms:
        raise RuntimeError(f'音频时长异常（{duration_ms}ms，按文本长度至少应约 {expected_min_ms}ms）')
    rms, peak = _pcm_rms_and_peak(frames, sample_width)
    if rms < 0.0015 or peak < 0.006:
        raise RuntimeError(f'音频接近静音（RMS={rms:.5f}, peak={peak:.5f}）')
    return {'duration_ms': duration_ms, 'rms': rms, 'peak': peak}


def normalize_reference_audio(ffmpeg: str, src_path: Path, dst_wav: Path, min_sec: float = 3.0, max_sec: float = 30.0) -> float:
    """将用户任意常见格式参考录音无损转为 32kHz 单声道 16-bit PCM WAV，并校验时长范围。"""
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_wav.with_name(dst_wav.stem + '.convert.wav')
    try:
        subprocess.run(
            [str(ffmpeg), '-y', '-loglevel', 'error', '-i', str(src_path), '-vn', '-ac', '1', '-ar', '32000',
             '-c:a', 'pcm_s16le', str(tmp)],
            check=True,
            creationflags=HIDDEN,
        )
        with wave.open(str(tmp), 'rb') as wav:
            dur = wav.getnframes() / float(wav.getframerate())
        if not (min_sec <= dur <= max_sec):
            raise ValueError(f'参考录音时长需在 {int(min_sec)}～{int(max_sec)} 秒之间（当前 {dur:.1f} 秒）。建议截取 5～12 秒清晰人声。')
        tmp.replace(dst_wav)
        return round(dur, 2)
    except subprocess.CalledProcessError as exc:
        raise ValueError('无法解码该参考录音文件，请确认音频未损坏。') from exc
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def normalize_emotion_fields(data: dict, allow_inherit: bool = False) -> dict:
    """校验并规范化情绪控制参数。"""
    allowed_modes = ('inherit', 'auto', 'preset', 'text') if allow_inherit else ('auto', 'preset', 'text')
    mode = str(data.get('emo_mode') or ('inherit' if allow_inherit else 'auto')).strip().lower()
    if mode not in allowed_modes:
        raise ValueError('情绪模式无效，仅支持：' + ' / '.join(allowed_modes))
    preset = str(data.get('emo_preset') or '').strip().lower()
    if mode == 'preset' and preset not in EMOTION_PRESETS:
        raise ValueError('请选择有效的情绪预设。')
    emo_text = str(data.get('emo_text') or '').strip()[:200]
    if mode == 'text' and not emo_text:
        raise ValueError('选择自定义情绪描述时，请填写情绪说明（例如：轻松好笑又带一点心疼）。')
    try:
        alpha = float(data.get('emo_alpha', 0.65))
    except (TypeError, ValueError):
        raise ValueError('情绪强度需为 0.0～1.0 的数字。')
    if not 0.0 <= alpha <= 1.0:
        raise ValueError('情绪强度范围需在 0.0～1.0 之间。')
    return {'emo_mode': mode, 'emo_preset': preset if mode == 'preset' else '', 'emo_text': emo_text if mode == 'text' else '', 'emo_alpha': round(alpha, 2)}


def resolve_segment_emotion(project: dict, seg: dict) -> dict:
    """解析某句实际生效的情绪参数（单句设置优先于项目默认）。"""
    seg_mode = seg.get('emo_mode') or 'inherit'
    if seg_mode == 'inherit':
        return {
            'emo_mode': project.get('emo_mode') or 'auto',
            'emo_preset': project.get('emo_preset') or '',
            'emo_text': project.get('emo_text') or '',
            'emo_alpha': float(project.get('emo_alpha', 0.65)),
        }
    return {
        'emo_mode': seg_mode,
        'emo_preset': seg.get('emo_preset') or '',
        'emo_text': seg.get('emo_text') or '',
        'emo_alpha': float(seg.get('emo_alpha', 0.65)),
    }


def resolve_segment_speed(project: dict, seg: dict) -> float:
    raw = seg.get('speed')
    if raw is None or raw == '':
        return float(project.get('speed', 1.0))
    return float(raw)
