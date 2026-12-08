# Источник общего контракта Jev для телефонных сценариев

Пользователь уточнил, что сведения о подключении Jev нужны и для других сценариев, а не только для напоминания о встрече. Поэтому описание провайдера, протокола и разделения обязанностей нужно искать независимо от первого сценария.

Первичные источники: [System One API](https://docs.typesafe.ai/api/system-one.md) — URL и форма HTTPS-запроса; [Choice](https://docs.typesafe.ai/primitives/choice.md) — варианты, вероятности и формат ответа; [Confidence](https://docs.typesafe.ai/confidence.md#choice) — формула уверенности; [Models](https://docs.typesafe.ai/models.md) — идентификатор версии.

Реализация в коммите `064114670e`: `src/sip_audio_service/dialog.py` — транспорт, модель и параметры первого сценария; `src/sip_audio_service/config.py` — переменная окружения; `README.md` — локальный `EnvironmentFile`. Наличие первой реализации не означает наличие универсального интерфейса сценариев.
