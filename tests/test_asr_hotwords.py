from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from asr_engine import ASREngine
from asr_funasr import FunASREngine
from asr_funasr_nano import FunASRNanoEngine
from asr_worker import _transcribe


def test_nano_receives_hotwords_and_clears_them_on_the_next_request():
    nano = FunASRNanoEngine.__new__(FunASRNanoEngine)
    nano.language = "ja"
    nano._model = Mock()
    nano._model.generate.return_value = [{"text": "配信"}]
    engine = FunASREngine.__new__(FunASREngine)
    engine.family = "funasr-nano"
    engine._engine = nano
    audio = np.zeros(1600, dtype=np.float32)

    result = _transcribe(engine, {"audio": audio, "hotwords": ("配信", "初見")})
    assert result["text"] == "配信"
    assert nano._model.generate.call_args.kwargs["hotwords"] == ["配信", "初見"]

    _transcribe(engine, {"audio": audio})
    assert nano._model.generate.call_args.kwargs["hotwords"] == []


def test_sensevoice_receives_audio_without_unsupported_hotwords():
    engine = FunASREngine.__new__(FunASREngine)
    engine.family = "sensevoice"
    engine._engine = Mock()
    audio = np.zeros(1600, dtype=np.float32)

    _transcribe(engine, {"audio": audio, "hotwords": ("配信",)})

    engine._engine.transcribe.assert_called_once_with(audio)


def test_whisper_uses_native_hotwords_or_the_legacy_prompt(monkeypatch):
    modern = Mock()
    legacy = Mock()

    class ModernWhisper:
        def transcribe(self, audio, *, hotwords=None, **kwargs):
            modern(hotwords)
            return [], SimpleNamespace(language="ja")

    class LegacyWhisper:
        def transcribe(self, audio, *, initial_prompt=None, **kwargs):
            legacy(initial_prompt)
            return [], SimpleNamespace(language="ja")

    audio = np.zeros(1600, dtype=np.float32)
    for model_class, received in ((ModernWhisper, modern), (LegacyWhisper, legacy)):
        monkeypatch.setattr("asr_engine.WhisperModel", Mock(return_value=model_class()))
        engine = ASREngine(device="cpu")
        _transcribe(engine, {"audio": audio, "hotwords": ("アプリ", "初見さん")})
        received.assert_called_once_with("アプリ, 初見さん")

        _transcribe(engine, {"audio": audio})
        assert received.call_args.args == (None,)
