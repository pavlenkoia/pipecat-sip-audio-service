from __future__ import annotations

from pathlib import Path
import wave

import pytest
from sip_audio_service.config import load_settings


def _write_prompt(path: Path, frames: int = 80) -> None:
    with wave.open(str(path), "wb") as prompt:
        prompt.setnchannels(1)
        prompt.setsampwidth(2)
        prompt.setframerate(8000)
        prompt.writeframes(b"\0\0" * frames)


def _config(tmp_path: Path, body: str = "") -> Path:
    path = tmp_path / "service.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_defaults_and_valid_resources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    Path("assets").mkdir()
    _write_prompt(Path("assets/prompt.wav"))

    settings = load_settings(_config(tmp_path))

    assert settings.sip_user == "audio"
    assert settings.sip_host == "127.0.0.1"
    assert settings.sip_net_interface is None
    assert settings.prompt_file == tmp_path / "assets/prompt.wav"
    assert settings.output_directory == tmp_path / "data/calls"
    assert settings.record_seconds == 10
    assert settings.call_timeout_seconds == 60
    assert settings.output_directory.is_dir()


def test_custom_public_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_prompt(tmp_path / "custom.wav")
    config = _config(
        tmp_path,
        "sip:\n  user: test\n  host: pbx.example\n  net_interface: 192.0.2.10\n"
        "scenario:\n  prompt_file: custom.wav\n  record_seconds: 2.5\n"
        "  call_timeout_seconds: 15\noutput:\n  directory: result\n",
    )
    settings = load_settings(config)

    assert settings.sip_user == "test"
    assert settings.sip_host == "pbx.example"
    assert settings.sip_net_interface == "192.0.2.10"
    assert settings.record_seconds == 2.5
    assert settings.call_timeout_seconds == 15
    assert settings.output_directory == tmp_path / "result"

@pytest.mark.parametrize(
    ("yaml", "message"),
    [
        ("sip: []\n", "sip must be a YAML mapping"),
        ("sip:\n  user: ''\n", "sip.user"),
        ("sip:\n  net_interface: invalid\n", "sip.net_interface"),
        ("scenario:\n  record_seconds: 0\n", "record_seconds"),
        ("scenario:\n  call_timeout_seconds: .nan\n", "call_timeout_seconds"),
        ("scenario:\n  silero_url: http://127.0.0.1:28739/synthesize\n", "scenario.prompt_text"),
        ("scenario:\n  prompt_text: инструкция\n", "scenario.silero_url"),
    ],
)
def test_rejects_invalid_config_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, yaml: str, message: str
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_prompt(tmp_path / "prompt.wav")
    suffix = "  prompt_file: prompt.wav\n" if yaml.startswith("scenario:") else "scenario:\n  prompt_file: prompt.wav\n"
    config = _config(tmp_path, yaml + suffix)

    with pytest.raises(ValueError, match=message):
        load_settings(config)


def test_rejects_missing_prompt_before_creating_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="prompt WAV"):
        load_settings(_config(tmp_path))
    assert not (tmp_path / "data/calls").exists()


def test_rejects_truncated_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    prompt = tmp_path / "truncated.wav"
    _write_prompt(prompt, frames=80)
    prompt.write_bytes(prompt.read_bytes()[:-8])
    config = _config(
        tmp_path,
        "scenario:\n  prompt_file: truncated.wav\n",
    )

    with pytest.raises(ValueError, match="truncated"):
        load_settings(config)


def test_rejects_wrong_prompt_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    prompt = tmp_path / "wrong.wav"
    with wave.open(str(prompt), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b"\0\0\0\0" * 10)
    config = _config(tmp_path, "scenario:\n  prompt_file: wrong.wav\n")

    with pytest.raises(ValueError, match="PCM 16-bit, mono, 8000 Hz"):
        load_settings(config)


def test_rejects_empty_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_prompt(tmp_path / "empty.wav", frames=0)
    config = _config(tmp_path, "scenario:\n  prompt_file: empty.wav\n")

    with pytest.raises(ValueError, match="non-empty"):
        load_settings(config)


def test_rejects_unwritable_output_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_prompt(tmp_path / "prompt.wav")
    output_file = tmp_path / "not-a-directory"
    output_file.write_text("file", encoding="utf-8")
    config = _config(
        tmp_path,
        "scenario:\n  prompt_file: prompt.wav\n"
        "output:\n  directory: not-a-directory/child\n",
    )

    with pytest.raises(ValueError, match="output.directory"):
        load_settings(config)


