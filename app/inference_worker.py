"""Private subprocess: supports both IndexTTS-2.5 (zero-shot) and legacy GPT-SoVITS v2Pro."""
from __future__ import annotations
import json
import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from studio import atomic_json, digest, load_legacy, HIDDEN
import indextts_engine as idx_eng


def _normalize_to_32k(ffmpeg_path: str, src_wav: Path, dst_wav: Path):
    normalized = dst_wav.with_name(dst_wav.stem + '.normalized.wav')
    subprocess.run([ffmpeg_path, '-y', '-loglevel', 'error', '-i', str(src_wav), '-ac', '1', '-ar', '32000',
                    '-c:a', 'pcm_s16le', str(normalized)], check=True, creationflags=HIDDEN)
    normalized.replace(dst_wav)


def _run_indextts25(request, folder, progress, results):
    s = request['settings']
    p = request['project']
    v = p['voice']
    progress('核验 IndexTTS-2.5 引擎与参考录音指纹')
    engine = Path(s['engine'])
    entry = engine / 'indextts' / 'infer_v2_5.py'
    if digest(entry) != s['engine_hash'] or v['engine_hash'] != s['engine_hash']:
        raise RuntimeError('引擎版本发生变化，请重新确认环境并创建声线。')
    if digest(v['reference']) != v['reference_hash']:
        raise RuntimeError('参考录音文件已改变，请重新上传该声线。')
    checkpoints = Path(s.get('checkpoints') or (engine / 'checkpoints'))
    cfg_path = checkpoints / 'config.yaml'
    if not cfg_path.is_file():
        raise RuntimeError(f'缺少 IndexTTS-2.5 模型配置：{cfg_path}')

    os.environ['PATH'] = str(Path(s['ffmpeg']).parent) + os.pathsep + os.environ['PATH']
    os.environ['HF_HUB_CACHE'] = str(checkpoints / 'hf_cache')
    # 若本地 hf_cache 已就绪则强制完全离线；首次初始化缺辅助模型时允许按需拉取到 hf_cache。
    if (checkpoints / 'hf_cache' / 'w2v-bert-2.0' / 'preprocessor_config.json').is_file() and (checkpoints / 'hf_cache' / 'campplus_cn_common.bin').is_file():
        os.environ['HF_HUB_OFFLINE'] = '1'
        os.environ['TRANSFORMERS_OFFLINE'] = '1'
    else:
        os.environ.pop('HF_HUB_OFFLINE', None)
        os.environ.pop('TRANSFORMERS_OFFLINE', None)

    os.chdir(str(engine))
    sys.path.insert(0, str(engine))
    import torch
    from runtime_guard import require_cuda
    atomic_json(folder / 'cuda-check.json', require_cuda(torch))

    # 只有本次任务包含“自定义中文情绪描述”片段时才加载 QwenEmotion，省显存且启动更快。
    needs_qwen_emo = any(idx_eng.resolve_segment_emotion(p, seg)['emo_mode'] == 'text' for seg in request['segments'])
    progress('加载 IndexTTS-2.5 模型（首次需等待，无虚拟进度）' + (' · 含情感理解模块' if needs_qwen_emo else ''))
    from indextts.infer_v2_5 import IndexTTS2
    tts = IndexTTS2(
        cfg_path=str(cfg_path),
        model_dir=str(checkpoints),
        use_bf16=True,
        use_cuda_kernel=False,
        use_deepspeed=False,
        use_qwen_emo=needs_qwen_emo,
    )

    lang = str(p.get('lang') or 'ZH').upper()
    for index, seg in enumerate(request['segments']):
        target = folder / (seg['id'] + '.wav')
        raw_out = folder / (seg['id'] + '.raw.wav')
        emo = idx_eng.resolve_segment_emotion(p, seg)
        eff_speed = idx_eng.resolve_segment_speed(p, seg)
        duration_factor = max(0.5, min(2.0, round(1.0 / eff_speed, 3)))
        last_error = None
        for attempt in range(3):
            progress(f'IndexTTS-2.5 生成第 {index+1}/{len(request["segments"])} 段；尝试 {attempt+1}/3')
            try:
                kwargs = {
                    'spk_audio_prompt': v['reference'],
                    'text': seg['spoken'],
                    'lang': lang,
                    'output_path': str(raw_out),
                    'duration_factor': duration_factor,
                    'verbose': False,
                }
                if emo['emo_mode'] == 'preset' and emo['emo_preset'] in idx_eng.EMOTION_PRESETS:
                    kwargs['emo_vector'] = list(idx_eng.EMOTION_PRESETS[emo['emo_preset']]['vector'])
                    kwargs['emo_alpha'] = emo['emo_alpha']
                    kwargs['use_random'] = attempt > 0
                elif emo['emo_mode'] == 'text' and emo['emo_text']:
                    kwargs['use_emo_text'] = True
                    kwargs['emo_text'] = emo['emo_text']
                    kwargs['emo_alpha'] = emo['emo_alpha']
                    kwargs['use_random'] = attempt > 0
                tts.infer(**kwargs)
                _normalize_to_32k(s['ffmpeg'], raw_out, target)
                raw_out.unlink(missing_ok=True)
                stats = idx_eng.validate_segment_wav(target, seg['spoken'])
                results.append({'id': seg['id'], 'audio': {
                    'path': str(target), 'fingerprint': seg['fingerprint'],
                    'sha256': digest(target), 'seed': attempt + 1, 'stats': stats,
                    'engine_type': 'indextts25', 'created': time.time(),
                }})
                progress(f'已验证 {len(results)}/{len(request["segments"])} 段')
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                traceback.print_exc()
        if last_error:
            raise RuntimeError(f'片段 {index+1} 连续三次未通过检查：{last_error}')


def _run_gpt_sovits(request, folder, progress, results):
    s = request['settings']
    p = request['project']
    v = p['voice']
    progress('核验模型和参考录音指纹')
    engine = Path(s['engine'])
    if digest(engine / 'GPT_SoVITS/TTS_infer_pack/TTS.py') != s['engine_hash'] or v['engine_hash'] != s['engine_hash']:
        raise RuntimeError('引擎版本发生变化，请重新确认环境并导入声线。')
    for name in ('gpt', 'sovits', 'reference'):
        if digest(v[name]) != v[name + '_hash']:
            raise RuntimeError('声线文件已改变，请重新导入该声线：' + name)
    core = load_legacy(s)
    os.environ['PATH'] = str(Path(s['ffmpeg']).parent) + os.pathsep + os.environ['PATH']
    os.environ['HF_HUB_OFFLINE'] = '1'
    os.environ['TRANSFORMERS_OFFLINE'] = '1'
    os.chdir(str(engine))
    sys.path.insert(0, str(engine))
    sys.path.insert(0, str(engine / 'GPT_SoVITS'))
    import yaml
    import torch
    import soundfile as sf
    from runtime_guard import require_cuda
    atomic_json(folder / 'cuda-check.json', require_cuda(torch))
    config = yaml.safe_load((engine / 'GPT_SoVITS/configs/tts_infer.yaml').read_text(encoding='utf-8'))
    config['custom'] = {'device': 'cuda', 'is_half': True, 'version': 'v2Pro',
        't2s_weights_path': v['gpt'], 'vits_weights_path': v['sovits'],
        'bert_base_path': str(engine / 'GPT_SoVITS/pretrained_models/chinese-roberta-wwm-ext-large'),
        'cnhuhbert_base_path': str(engine / 'GPT_SoVITS/pretrained_models/chinese-hubert-base')}
    config_path = folder / 'private_infer.yaml'
    config_path.write_text(yaml.safe_dump(config), encoding='utf-8')
    progress('加载声线模型（首次需要等待，无虚拟进度）')
    from GPT_SoVITS.TTS_infer_pack.TTS import TTS, TTS_Config
    tts = TTS(TTS_Config(str(config_path)))
    for index, seg in enumerate(request['segments']):
        target = folder / (seg['id'] + '.wav')
        last_error = None
        for attempt in range(3):
            progress(f'生成第 {index+1}/{len(request["segments"])} 段；尝试 {attempt+1}/3')
            try:
                payload = {'text': seg['spoken'], 'text_lang': 'zh', 'prompt_lang': 'zh',
                    'ref_audio_path': v['reference'], 'prompt_text': v['prompt_text'], 'aux_ref_audio_paths': [],
                    'text_split_method': 'cut0', 'batch_size': 1, 'streaming_mode': False,
                    'return_fragment': False, 'speed_factor': p['speed'], 'seed': attempt+1,
                    'parallel_infer': True, 'top_k': 15, 'top_p': 1.0, 'temperature': 1.0,
                    'repetition_penalty': 1.35, 'sample_steps': 32, 'super_sampling': False}
                sr, audio = next(tts.run(payload))
                sf.write(str(target), audio, sr, subtype='PCM_16')
                core.validate_segment_wav(target, seg['spoken'])
                _normalize_to_32k(s['ffmpeg'], target, target)
                stats = core.validate_segment_wav(target, seg['spoken'])
                results.append({'id': seg['id'], 'audio': {'path': str(target), 'fingerprint': seg['fingerprint'],
                    'sha256': digest(target), 'seed': attempt+1, 'stats': stats, 'created': time.time()}})
                progress(f'已验证 {len(results)}/{len(request["segments"])} 段')
                last_error = None
                break
            except Exception as e:
                last_error = e
                traceback.print_exc()
        if last_error:
            raise RuntimeError(f'片段 {index+1} 连续三次未通过检查：{last_error}')


# 中文维护：核验引擎、权重和参考音频指纹后持锁生成片段；验证通过才写入恢复记录。
def main(request_path):
    request = json.loads(Path(request_path).read_text(encoding='utf-8'))
    folder = Path(request['job_dir'])
    results = []

    def progress(message):
        atomic_json(folder / 'progress.json', {'message': message, 'results': results})

    if os.name == 'nt':
        import ctypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        handle = kernel.OpenProcess(0x100000, False, request['parent_pid'])
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        def watch():
            if handle:
                kernel.WaitForSingleObject(handle, 0xFFFFFFFF)
                os._exit(3)
        threading.Thread(target=watch, daemon=True).start()
    try:
        from worker_lease import hold as hold_lease
        hold_lease(request.get('lease_path') or folder.parent.parent / 'worker.lock', folder)
        lockfile = open(request['lock_path'], 'a+b')
        lockfile.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(lockfile.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise RuntimeError('另一个本软件推理进程仍占用显卡锁，请等待其结束后重试。')
        else:
            import fcntl
            fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)

        engine_type = request['settings'].get('engine_type') or request['project']['voice'].get('engine_type') or 'gpt_sovits'
        if engine_type == 'indextts25':
            _run_indextts25(request, folder, progress, results)
        else:
            _run_gpt_sovits(request, folder, progress, results)
        progress('全部片段生成完成')
        return 0
    except Exception as e:
        traceback.print_exc()
        atomic_json(folder / 'error.json', {'error': str(e)})
        return 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1]))
