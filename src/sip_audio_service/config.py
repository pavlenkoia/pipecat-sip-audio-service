"""Load and validate the application's YAML configuration."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import math
import os
from pathlib import Path
import tempfile
import wave
import unicodedata
from typing import Any
from urllib.parse import urlsplit

import yaml

from .dialog import DialogLLMSettings, InterviewSettings, InterviewSlot, ReminderSettings
from .spoken_numbers import address_for_speech, for_speech


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated runtime options.

    ``sip_host`` is the SIP domain; ``sip_net_interface`` optionally selects
    the local address for the public SIP transport (``None`` uses its normal
    network selection). SIP listen-port selection is not exposed by that
    transport's supported API.
    """

    sip_user: str
    sip_host: str
    sip_net_interface: str | None
    prompt_file: Path
    output_directory: Path
    record_seconds: float
    call_timeout_seconds: float
    gigaam_url: str | None = None
    silero_prompt: tuple[str, str] | None = None
    dialog_llm: DialogLLMSettings | None = None
    xiaozhi_credentials: Path | None = None
    reject_incoming: bool = False


def _optional_url(value: Any, name: str, scheme: str, secure: str) -> str | None:
    if value is None:
        return None
    try:
        if not isinstance(value, str) or any(c.isspace() for c in value):
            raise ValueError
        endpoint = urlsplit(value)
        if (endpoint.scheme not in {scheme, secure} or not endpoint.hostname
                or endpoint.username is not None or endpoint.fragment or endpoint.port == 0):
            raise ValueError
    except ValueError:
        raise ValueError(f"{name} must be a {scheme}:// or {secure}:// URL without credentials") from None
    return value


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a YAML mapping")
    return value


def _positive_seconds(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive number")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return seconds


def _validate_prompt(path: Path) -> None:
    try:
        with wave.open(str(path), "rb") as prompt:
            if (
                prompt.getnchannels() != 1
                or prompt.getsampwidth() != 2
                or prompt.getframerate() != 8000
                or prompt.getcomptype() != "NONE"
                or prompt.getnframes() <= 0
            ):
                raise ValueError(
                    f"prompt WAV {path} must be non-empty PCM 16-bit, mono, 8000 Hz"
                )
            expected_bytes = (
                prompt.getnframes() * prompt.getnchannels() * prompt.getsampwidth()
            )
            frames = prompt.readframes(prompt.getnframes())
            if len(frames) != expected_bytes:
                raise ValueError(f"prompt WAV {path} is truncated")
    except (OSError, EOFError, wave.Error) as exc:
        raise ValueError(f"cannot read valid prompt WAV {path}: {exc}") from exc


def _bearer_key(name: str) -> str:
    key = os.getenv(name, "")
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError(f"set {name} to a valid bearer token")
    return key


def _interview_text(value: Any, name: str, *, max_bytes: int = 256) -> str:
    if not isinstance(value, str) or any(unicodedata.category(char) == "Cc" for char in value):
        raise ValueError(f"{name} must be non-empty text without control characters, up to {max_bytes} UTF-8 bytes")
    text = value.strip()
    try:
        valid = bool(text) and len(text.encode("utf-8")) <= max_bytes
    except UnicodeEncodeError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be non-empty text without control characters, up to {max_bytes} UTF-8 bytes")
    return text


def _dialog_settings(value: Any) -> DialogLLMSettings | None:
    if value is None:
        return None
    dialog = _mapping(value, "scenario.dialog_llm")
    base_url = _optional_url(dialog.get("base_url"), "scenario.dialog_llm.base_url", "http", "https")
    if base_url is None or "?" in base_url:
        raise ValueError("scenario.dialog_llm.base_url must be an API base URL without a query")
    model = dialog.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("scenario.dialog_llm.model must be a non-empty model ID")
    effort = dialog.get("reasoning_effort")
    if effort is not None and (not isinstance(effort, str) or not effort.strip()):
        raise ValueError("scenario.dialog_llm.reasoning_effort must be a non-empty string or null")
    key = _bearer_key("DIALOG_LLM_API_KEY")
    if dialog.get("reminder") is not None and dialog.get("interview") is not None:
        raise ValueError("scenario.dialog_llm.reminder and interview cannot be combined")
    reminder = None
    if dialog.get('reminder') is not None:
        values = _mapping(dialog['reminder'], 'scenario.dialog_llm.reminder')
        fields = []
        for name in ('organization', 'meeting'):
            text = values.get(name, '' if name == 'organization' else None)
            if (not isinstance(text, str) or len(text.encode()) > 1024
                    or (name == 'meeting' and not text.strip())):
                raise ValueError(f'scenario.dialog_llm.reminder.{name} must be text up to 1024 bytes; meeting must not be empty')
            fields.append(text.strip())
        reminder = ReminderSettings(
            *fields,
            opening_wait_seconds=_positive_seconds(
                values.get('opening_wait_seconds', 2.5),
                'scenario.dialog_llm.reminder.opening_wait_seconds',
            ),
            jev_api_key=_bearer_key("TYPESAFE_API_KEY"),
        )
    interview = None
    if dialog.get("interview") is not None:
        name = "scenario.dialog_llm.interview"
        values = _mapping(dialog["interview"], name)
        if not {"organization", "vacancy", "slot"} <= set(values) or set(values) - {"organization", "vacancy", "slot", "greeting", "interview_location"}:
            raise ValueError(f"{name} requires organization, vacancy and slot, with optional greeting and interview_location")
        organization = _interview_text(values["organization"], f"{name}.organization")
        vacancy = _interview_text(values["vacancy"], f"{name}.vacancy")
        location = values.get("interview_location")
        if location is not None:
            _interview_text(location, f"{name}.interview_location")
            address_for_speech(location)
        greeting = values.get("greeting")
        if greeting is not None:
            try:
                valid_greeting = (isinstance(greeting, str) and bool(greeting.strip())
                                  and not any(unicodedata.category(char) == "Cc" for char in greeting)
                                  and len(greeting.encode("utf-8")) <= 4096)
            except UnicodeEncodeError:
                valid_greeting = False
            if not valid_greeting:
                raise ValueError(f"{name}.greeting must be non-empty text without control characters, up to 4096 UTF-8 bytes")
            greeting = greeting.strip()
        slot_name = f"{name}.slot"
        slot = _mapping(values["slot"], slot_name)
        if set(slot) != {"offer", "confirmation"}:
            raise ValueError(f"{slot_name} requires only offer and confirmation")
        slot_values = [_interview_text(slot[field], f"{slot_name}.{field}",
                                       max_bytes=1024 if greeting is not None else 256)
                       for field in ("offer", "confirmation")]
        for field, text in zip(("offer", "confirmation"), slot_values):
            try:
                for_speech(text)
            except ValueError as exc:
                raise ValueError(f"{slot_name}.{field} must be a speakable phrase: {exc}") from None
        interview = InterviewSettings(
            organization, vacancy,
            InterviewSlot(*slot_values),
            _bearer_key("TYPESAFE_API_KEY"),
            greeting,
            location,
        )
    return DialogLLMSettings(f"{base_url.rstrip('/')}/chat/completions", model, key, effort, reminder, interview)


def _validate_output_directory(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            raise ValueError(f"output.directory {path} is not a directory")
        # Check actual write access rather than relying on access(2), which can
        # report writable for privileged processes even when creation fails.
        with tempfile.NamedTemporaryFile(prefix=".sip-audio-write-check-", dir=path):
            pass
    except (OSError, NotADirectoryError) as exc:
        raise ValueError(f"output.directory {path} is not writable: {exc}") from exc


def load_settings(path: str | Path) -> Settings:
    """Load YAML settings and validate required resources before SIP startup.

    Relative paths are resolved from the current working directory. Missing
    keys use service defaults. The output directory is created and checked for
    writability; the prompt must be readable, non-empty 8 kHz mono signed
    16-bit PCM WAV. Raises ``ValueError`` with a user-facing explanation for
    invalid YAML/settings/resources.
    """
    config_path = Path(path)
    try:
        with config_path.open(encoding="utf-8") as config_file:
            data = yaml.safe_load(config_file)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(f"cannot load configuration {config_path}: {exc}") from exc

    root = {} if data is None else _mapping(data, "configuration")
    sip = _mapping(root.get("sip", {}), "sip")
    scenario = _mapping(root.get("scenario", {}), "scenario")
    output = _mapping(root.get("output", {}), "output")

    user = sip.get("user", "audio")
    host = sip.get("host", "127.0.0.1")
    net_interface = sip.get("net_interface")
    reject_incoming = sip.get("reject_incoming", False)
    if not isinstance(reject_incoming, bool):
        raise ValueError("sip.reject_incoming must be a boolean")
    if not isinstance(user, str) or not user.strip():
        raise ValueError("sip.user must be a non-empty string")
    if not isinstance(host, str) or not host.strip():
        raise ValueError("sip.host must be a non-empty SIP domain")
    if net_interface is not None:
        if not isinstance(net_interface, str):
            raise ValueError("sip.net_interface must be an IP address or null")
        try:
            ipaddress.ip_address(net_interface)
        except ValueError as exc:
            raise ValueError(
                f"sip.net_interface must be a valid IP address, got {net_interface!r}"
            ) from exc

    if 't_one_url' in scenario or 'gigapisar_url' in scenario:
        raise ValueError('obsolete STT configuration: use scenario.gigaam_url')
    gigaam_url = _optional_url(scenario.get('gigaam_url'), 'scenario.gigaam_url', 'ws', 'wss')
    silero_url = _optional_url(scenario.get("silero_url"), "scenario.silero_url", "http", "https")
    prompt_text = scenario.get("prompt_text")
    dialog_llm = _dialog_settings(scenario.get("dialog_llm"))
    xiaozhi_value = scenario.get('xiaozhi_credentials')
    xiaozhi_credentials = None
    if xiaozhi_value is not None:
        if not isinstance(xiaozhi_value, str) or not xiaozhi_value.strip():
            raise ValueError('scenario.xiaozhi_credentials must be a directory path')
        if any(scenario.get(key) is not None for key in
               ('dialog_llm', 'gigaam_url', 'silero_url', 'prompt_text')):
            raise ValueError('Xiaozhi cannot be combined with local speech/dialog settings')
        xiaozhi_credentials = Path(xiaozhi_value).resolve()
        if not (xiaozhi_credentials / 'identity.json').is_file():
            raise ValueError('Xiaozhi identity.json is missing')
    if dialog_llm is not None and dialog_llm.reminder is not None:
        if prompt_text is not None:
            raise ValueError('reminder generates its greeting; remove scenario.prompt_text')
        prompt_text = dialog_llm.reminder.greeting
    if dialog_llm is not None and dialog_llm.interview is not None:
        if "prompt_text" in scenario:
            raise ValueError('interview generates its greeting; remove scenario.prompt_text')
        prompt_text = dialog_llm.interview.greeting
    if silero_url is not None or prompt_text is not None:
        if (silero_url is None or not isinstance(prompt_text, str)
                or not prompt_text.strip() or len(prompt_text.encode()) > 4096):
            raise ValueError(
                "scenario.silero_url and non-empty scenario.prompt_text (up to 4096 bytes) are required together"
            )
    if dialog_llm is not None and (gigaam_url is None or silero_url is None):
        raise ValueError('scenario.dialog_llm requires scenario.gigaam_url, silero_url and prompt_text')
    prompt_value = scenario.get("prompt_file", "assets/prompt.wav")
    output_value = output.get("directory", "data/calls")
    if not isinstance(prompt_value, str) or not prompt_value.strip():
        raise ValueError("scenario.prompt_file must be a non-empty path")
    if not isinstance(output_value, str) or not output_value.strip():
        raise ValueError("output.directory must be a non-empty path")
    prompt_file = Path(prompt_value)
    output_directory = Path(output_value)
    if not prompt_file.is_absolute():
        prompt_file = Path.cwd() / prompt_file
    if not output_directory.is_absolute():
        output_directory = Path.cwd() / output_directory

    settings = Settings(
        sip_user=user,
        sip_host=host,
        sip_net_interface=net_interface,
        prompt_file=prompt_file,
        output_directory=output_directory,
        record_seconds=_positive_seconds(
            scenario.get("record_seconds", 10), "scenario.record_seconds"
        ),
        call_timeout_seconds=_positive_seconds(
            scenario.get("call_timeout_seconds", 60),
            "scenario.call_timeout_seconds",
        ),
        gigaam_url=gigaam_url,
        silero_prompt=(silero_url, prompt_text) if silero_url is not None else None,
        dialog_llm=dialog_llm,
        xiaozhi_credentials=xiaozhi_credentials,
        reject_incoming=reject_incoming,
    )
    if not reject_incoming and settings.silero_prompt is None and settings.xiaozhi_credentials is None:
        _validate_prompt(settings.prompt_file)
    _validate_output_directory(settings.output_directory)
    return settings
