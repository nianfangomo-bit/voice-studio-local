"""在用户选择的独立 Python 中做小型依赖与 CUDA 验证，不下载模型。"""
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))


def main():
    """结构化输出版本和失败原因；兼容 IndexTTS-2.5 与 GPT-SoVITS 运行环境。"""
    result = {'ok': False, 'python': sys.version.split()[0]}
    try:
        import torch
        import torchaudio
        import numpy
        from runtime_guard import probe_cuda
        result.update(probe_cuda(torch))
        result.update(torchaudio=str(torchaudio.__version__), numpy=str(numpy.__version__))
        try:
            import indextts  # noqa: F401
            result['indextts'] = True
        except Exception:
            result['indextts'] = False
        try:
            import soundfile  # noqa: F401
            result['soundfile'] = True
        except Exception:
            result['soundfile'] = False
    except Exception as exc:
        result.update(detail='运行环境依赖无法加载，请恢复已验证的完整环境，不要单独升级某个库。', error=str(exc)[-1500:])
    print('VOICE_PROBE_JSON=' + json.dumps(result, ensure_ascii=True))


if __name__ == '__main__':
    main()
