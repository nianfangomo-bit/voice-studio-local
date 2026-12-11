"""IndexTTS-2.5 零样本引擎配置、声线上传、单句情绪/语速控制与导出采样率回归测试。"""
import shutil
import tempfile
import unittest
import wave
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
import indextts_engine as idx_eng
from server import make_app
from studio import Studio


def write_sine_wav(path: Path, seconds: float = 4.0, sr: int = 32000):
    import math
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = bytearray()
    total = int(seconds * sr)
    for i in range(total):
        sample = int(8000 * math.sin(2 * math.pi * 440.0 * i / sr))
        frames.extend(sample.to_bytes(2, 'little', signed=True))
    with wave.open(str(path), 'wb') as w:
        w.setparams((1, 2, sr, 0, 'NONE', 'not compressed'))
        w.writeframes(bytes(frames))


class IndexTTS25EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.engine = self.base / 'index-tts'
        (self.engine / 'indextts').mkdir(parents=True)
        (self.engine / 'indextts' / 'infer_v2_5.py').write_text('# stub indextts 2.5\n', encoding='utf-8')
        (self.engine / 'checkpoints').mkdir(parents=True)
        (self.engine / 'checkpoints' / 'config.yaml').write_text('gpt: {}\n', encoding='utf-8')
        self.fake_py = self.engine / '.venv' / 'Scripts' / 'python.exe'
        self.fake_py.parent.mkdir(parents=True)
        self.fake_py.write_bytes(b'stub')
        self.ffmpeg = shutil.which('ffmpeg') or r'E:\VoiceStudio-install-20261124-rc1033-nvidia50\engine\runtime\ffmpeg.exe'
        self.studio = Studio(self.base / 'data')
        self.app = make_app(self.studio, 'secret-token', 8792)
        self.client = TestClient(self.app, base_url='http://127.0.0.1:8792')
        self.client.headers['Origin'] = 'http://127.0.0.1:8792'
        self.client.cookies.set('voice_session', 'secret-token')

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def _configure_indextts(self):
        return self.studio.configure({
            'trusted': True,
            'environment_name': 'IndexTTS-2.5 测试环境',
            'engine': str(self.engine),
            'ffmpeg': str(self.ffmpeg),
        }, verify_runtime=False)

    def test_detect_and_configure_indextts25_without_legacy(self):
        self.assertEqual(idx_eng.detect_engine_type(self.engine), 'indextts25')
        saved = self._configure_indextts()
        self.assertEqual(saved['engine_type'], 'indextts25')
        self.assertEqual(saved['version'], 'IndexTTS-2.5')
        self.assertEqual(saved['legacy'], '')
        self.assertTrue(Path(saved['checkpoints']).is_dir())
        self.assertEqual(Path(saved['runtime']), self.fake_py.resolve())

    def test_zero_shot_upload_preview_and_emotion_fingerprint(self):
        if not Path(self.ffmpeg).is_file():
            self.skipTest('FFmpeg not available for audio conversion test')
        self._configure_indextts()
        ref = self.base / 'my_sample.wav'
        write_sine_wav(ref, seconds=4.2)

        # Upload zero-shot voice via authenticated streaming API
        res = self.client.post(
            '/api/voices/upload?name=测试零样本声线&filename=my_sample.wav&authorization=本人录制',
            content=ref.read_bytes(),
        )
        self.assertEqual(res.status_code, 200, res.text)
        voice = res.json()
        self.assertEqual(voice['engine_type'], 'indextts25')
        self.assertEqual(voice['status'], 'published')
        self.assertGreaterEqual(voice['duration_sec'], 4.0)

        # Preview uploaded reference audio safely inside store
        audio_res = self.client.get(f"/api/voices/{voice['id']}/audio")
        self.assertEqual(audio_res.status_code, 200)
        self.assertEqual(audio_res.content[:4], b'RIFF')

        # Create project without legacy module
        proj = self.studio.create_project({
            'name': 'AI与爱测试',
            'voice_id': voice['id'],
            'text': '我们一直以为，AI 是完美的。\n\n直到有一天，画风突然变了！',
            'lang': 'ZH',
            'export_sr': 44100,
            'emo_mode': 'preset',
            'emo_preset': 'warm',
            'emo_alpha': 0.7,
        })
        self.assertEqual(len(proj['segments']), 2)
        self.assertEqual(proj['export_sr'], 44100)
        self.assertEqual(proj['emo_preset'], 'warm')
        self.assertTrue(proj['segments'][1]['paragraph'])

        seg0 = proj['segments'][0]
        fp_initial = self.studio.fingerprint(proj, seg0)

        # Changing display subtitle only must NOT invalidate audio cache
        proj = self.studio.edit_segment(proj['id'], seg0['id'], {'display': '我们一直以为，AI 很完美。'})
        self.assertEqual(self.studio.fingerprint(proj, proj['segments'][0]), fp_initial)

        # Changing per-segment emotion MUST invalidate audio cache
        proj = self.studio.edit_segment(proj['id'], seg0['id'], {
            'emo_mode': 'text', 'emo_text': '轻松好笑又带一点心疼', 'emo_alpha': 0.6
        })
        fp_after_emo = self.studio.fingerprint(proj, proj['segments'][0])
        self.assertNotEqual(fp_after_emo, fp_initial)

        # Changing per-segment speed MUST invalidate audio cache
        proj = self.studio.edit_segment(proj['id'], seg0['id'], {'speed': 1.15})
        self.assertNotEqual(self.studio.fingerprint(proj, proj['segments'][0]), fp_after_emo)

    def test_validate_segment_strips_pinyin_annotations(self):
        wav = self.base / 'annotated.wav'
        write_sine_wav(wav, seconds=1.2)
        stats = idx_eng.validate_segment_wav(wav, '他在银<行|HANG2>里<行|XING2>走。')
        self.assertGreaterEqual(stats['duration_ms'], 1100)


if __name__ == '__main__':
    unittest.main()
