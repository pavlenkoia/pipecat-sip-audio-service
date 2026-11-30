# Развёртывание T-one на `192.168.0.30`

Источники: SSH `tian@192.168.0.30`, `systemctl is-active` и `systemctl show` для `t-one-stt.service`, запросы к `pisar.service`, клиент WebSocket через SSH-туннель с рабочей машины.

- Systemd unit `t-one-stt.service` установлен в `/etc/systemd/system/`, включён на загрузку и запущен от `tian`, независимо от `pisar.service`. Используются sherpa-onnx v2.0.3 Linux x64 CPU и модель `sherpa-onnx-streaming-t-one-russian-2025-09-08` из официальных [релизов](https://github.com/k2-fsa/sherpa-onnx/releases), SHA-256 обоих архивов сверены перед распаковкой.
- Штатный бинарник слушает TCP `*:18738`; `IPAddressDeny=any` и `IPAddressAllow=localhost` в systemd ограничивают трафик. Прямое подключение с рабочей машины к `192.168.0.30:18738` не прошло, WebSocket через SSH-туннель заработал. Nginx, Gigapisar и Pipecat не менялись.
- Комплектный русский `0.wav` (6,36 с, mono PCM16 8 кГц) отправлялся как float32 LE кадрами 20 мс в темпе записи. Первый непустой partial на 1,24 с, первый final на 4,83 с во внутренней паузе до команды `Done`, второй final на 6,45 с. T-one: «сейчас к тебе приедет бригада давай» / «давай я жду». На момент проверки `NRestarts=0`, `MemoryCurrent=542396416` байт (≈517 МиБ).
- Gigapisar оставался active, `/health` ответил `ok`. Тот же целый WAV через loopback POST дал HTTP 200 за 0,423 с после начала запроса: «Ну сейчас к тебе приедет бригада. Давай. Давай, я жду.» Это файловая задержка, не время до текста в живом звонке. Один комплектный образец не оценивает качество на реальных SIP-звонках или параллельную нагрузку.
