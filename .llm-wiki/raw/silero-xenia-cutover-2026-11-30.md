# Переключение телефонного TTS на Xenia

2026-11-30 пользователь разрешил переключить голос и перезапустить сервис после рекомендации xenia.

В deploy/silero-tts.service явно добавлено --speaker xenia для прежней модели v5_6_ru. Unit скопирован tian@192.168.0.30 в ~/.config/systemd/user/silero-tts.service; выполнены daemon-reload и restart silero-tts.service. Модель CIS, STT и SIP не менялись. Значение по умолчанию CLI остаётся baya, но развёрнутый unit его перекрывает. Это переключение конфигурации, не подтверждение слышимости на телефоне.
