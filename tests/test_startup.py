from __future__ import annotations

from pathlib import Path
import wave

import pytest
import yaml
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



def _interview_config(tmp_path, monkeypatch):
    monkeypatch.setenv("DIALOG_LLM_API_KEY", "dialog-key")
    monkeypatch.setenv("TYPESAFE_API_KEY", "choice-key")
    return {
        "scenario": {
            "gigaam_url": "ws://127.0.0.1/stt",
            "silero_url": "http://127.0.0.1/tts",
            "dialog_llm": {
                "base_url": "http://127.0.0.1/v1",
                "model": "model",
                "interview": {
                    "organization": " Компания ",
                    "vacancy": " инженера ",
                    "slot": {"offer": " в четверг ", "confirmation": " В четверг в два "},
                },
            },
        },
        "output": {"directory": str(tmp_path / "calls")},
    }


def test_interview_config_generates_greeting_without_wav(tmp_path, monkeypatch):
    config = _interview_config(tmp_path, monkeypatch)
    settings = load_settings(_config(tmp_path, yaml.safe_dump(config, allow_unicode=True)))
    interview = settings.dialog_llm.interview
    assert (interview.organization, interview.vacancy) == ("Компания", "инженера")
    assert (interview.slot.offer, interview.slot.confirmation) == ("в четверг", "В четверг в два")
    assert settings.silero_prompt == (
        "http://127.0.0.1/tts",
        "Здравствуйте! Вы отправляли резюме в компанию «Компания» на вакансию инженера. "
        "Хотим пригласить вас на собеседование. Вам удобно прийти в четверг?",
    )
    assert "choice-key" not in repr(interview)


@pytest.mark.parametrize('field', ['offer', 'confirmation'])
def test_interview_rejects_technical_date_before_startup(tmp_path, monkeypatch, field):
    config = _interview_config(tmp_path, monkeypatch)
    config['scenario']['dialog_llm']['interview']['slot'][field] = '2026-12-10T10:00:00+05:00'
    with pytest.raises(ValueError, match='speakable phrase'):
        load_settings(_config(tmp_path, yaml.safe_dump(config, allow_unicode=True)))


def test_prepared_interview_accepts_long_generated_time(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from sip_audio_service.interview_datetime import spoken_interview_datetime

    config = _interview_config(tmp_path, monkeypatch)
    interview = config['scenario']['dialog_llm']['interview']
    spoken = spoken_interview_datetime(datetime(2026, 12, 11, 23, 59, 59, 999999, tzinfo=timezone.utc))
    assert len(spoken.encode('utf-8')) > 256
    interview['slot'] = {'offer': spoken, 'confirmation': spoken}
    interview['greeting'] = 'Приглашение'
    settings = load_settings(_config(tmp_path, yaml.safe_dump(config, allow_unicode=True)))
    assert settings.dialog_llm.interview.slot.offer == spoken
    del interview['greeting']
    with pytest.raises(ValueError, match='256 UTF-8 bytes'):
        load_settings(_config(tmp_path, yaml.safe_dump(config, allow_unicode=True)))


@pytest.mark.parametrize("case", [
    "missing_slot", "legacy_slots", "list_slot", "extra_interview",
    "extra_slot", "empty", "control", "too_long", "reminder", "prompt",
    "missing_gigaam", "missing_silero", "missing_choice_key", "missing_dialog_key",
])
def test_rejects_invalid_interview_config(tmp_path, monkeypatch, case):
    config = _interview_config(tmp_path, monkeypatch)
    scenario = config["scenario"]
    dialog = scenario["dialog_llm"]
    interview = dialog["interview"]
    slot = interview["slot"]
    if case == "missing_slot":
        del interview["slot"]
    elif case == "legacy_slots":
        interview["slots"] = [interview.pop("slot"), {"offer": "в пятницу", "confirmation": "В пятницу"}]
    elif case == "list_slot":
        interview["slot"] = [slot]
    elif case == "extra_interview":
        interview["extra"] = "value"
    elif case == "extra_slot":
        slot["extra"] = "value"
    elif case == "empty":
        interview["vacancy"] = "  "
    elif case == "control":
        slot["offer"] = "четверг\nдва"
    elif case == "too_long":
        interview["organization"] = "я" * 129
    elif case == "reminder":
        dialog["reminder"] = {"meeting": "завтра"}
    elif case == "prompt":
        scenario["prompt_text"] = None
    elif case == "missing_gigaam":
        del scenario["gigaam_url"]
    elif case == "missing_silero":
        del scenario["silero_url"]
    elif case == "missing_choice_key":
        monkeypatch.delenv("TYPESAFE_API_KEY")
    elif case == "missing_dialog_key":
        monkeypatch.delenv("DIALOG_LLM_API_KEY")
    with pytest.raises(ValueError):
        load_settings(_config(tmp_path, yaml.safe_dump(config, allow_unicode=True)))


def test_fixed_port_ready_fd_signals_only_after_proxy_ready(monkeypatch):
    import os
    import select
    import sys
    from types import SimpleNamespace
    from sip_audio_service import fixed_port

    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(sys, "argv", ["fixed_port", "--config", "unused", "--ready-fd", str(write_fd)])
    monkeypatch.setattr(fixed_port, "load_settings", lambda _: SimpleNamespace(
        sip_net_interface="127.0.0.1", call_timeout_seconds=10))
    monkeypatch.setattr(fixed_port.signal, "signal", lambda *args: None)
    monkeypatch.setattr(fixed_port.os, "killpg", lambda *args: None)

    class Probe:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def bind(self, address):
            pass

    class Process:
        pid = 123
        returncode = 1

        def poll(self):
            return 1

        def wait(self, **kwargs):
            return 1

    monkeypatch.setattr(fixed_port.socket, "socket", lambda *args: Probe())
    monkeypatch.setattr(fixed_port.subprocess, "Popen", lambda *args, **kwargs: Process())
    calls = []

    def wait_for_port(process, address, expected=None):
        assert not select.select([read_fd], [], [], 0)[0]
        calls.append(expected)
        return expected or 40000

    monkeypatch.setattr(fixed_port, "_wait_for_port", wait_for_port)
    try:
        assert fixed_port.main() == 1
        assert calls == [None, 53305]
        assert os.read(read_fd, 2) == b"1"
        assert os.read(read_fd, 1) == b""
    finally:
        os.close(read_fd)


def test_fixed_port_ready_fd_closes_on_startup_failure(monkeypatch):
    import os
    import sys
    from sip_audio_service import fixed_port

    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(sys, "argv", ["fixed_port", "--config", "unused", "--ready-fd", str(write_fd)])
    monkeypatch.setattr(fixed_port.signal, "signal", lambda *args: None)

    def fail(_):
        raise ValueError("invalid config")

    monkeypatch.setattr(fixed_port, "load_settings", fail)
    try:
        assert fixed_port.main() == 1
        assert os.read(read_fd, 1) == b""
    finally:
        os.close(read_fd)
