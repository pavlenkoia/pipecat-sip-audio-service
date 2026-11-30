# Log

- 2026-11-30T07:40:50Z — абонент подтвердил слышимость и память о предыдущем ходе, отметил пропуски и неверный ответ (`raw/phone-dialog-listener-2026-11-30.md`).

- 2026-11-30T07:33:31Z — подтверждён ответ `codex/gpt-6-luna` на запрос Chat Completions с `medium` (`raw/dialog-gateway-smoke-2026-11-30.md`).

- 2026-11-30T07:28:56Z — описан отдельный телефонный режим Gigapisar → LLM → Silero (`raw/phone-dialog-mode-2026-11-30.md`).

- 2026-11-30T07:20:19Z — абонент подтвердил, что услышал инструкцию Silero целиком (`raw/pipecat-silero-listener-2026-11-30.md`).

- 2026-11-30T07:18:55Z — подключён Silero TTS для инструкции и проверен звонок через Asterisk (`raw/pipecat-silero-live-call-2026-11-30.md`).

- 2026-11-30T07:11:04Z — записан отзыв пользователя о прослушивании Qwen и Silero после G.711 (`raw/qwen-silero-listening-2026-11-30.md`).

- 2026-11-30T07:01:07Z — сравнили на сервере Qwen3-TTS на GPU и Silero на CPU; подготовлены дорожки 24 кГц и G.711 (`raw/qwen-silero-render-2026-11-30.md`).

- 2026-11-30T06:19:01Z — сопоставлены локальные TTS для русской телефонии и ограничения моделей (`raw/local-tts-options-2026-11-30.md`).

- 2026-11-30T06:09:37Z — включён и проверен гибридный T-one/Gigapisar (`raw/pipecat-hybrid-stt-live-call-2026-11-30.md`).

- 2026-11-30T05:55:28Z — подключён T-one к Pipecat и проверен живой вызов через Asterisk (`raw/pipecat-t-one-live-call-2026-11-30.md`).

- 2026-11-30T05:47:18Z — проверена пауза T-one 0,6 с на тех же SIP-записях (`raw/t-one-endpoint-tuning-2026-11-30.md`).

- 2026-11-30T05:41:18Z — сравнены T-one и Gigapisar на восьми SIP-записях (`raw/sip-stt-comparison-2026-11-30.md`).

- 2026-11-30T05:28:38Z — запущен и проверен T-one рядом с Gigapisar (`raw/t-one-deployment-2026-11-30.md`).

- 2026-11-30T05:23:14Z — сопоставлены локальные потоковые STT и ресурсы сервера (`raw/streaming-stt-options-2026-11-30.md`).

- 2026-11-30T05:00:24Z — проверены файловый контракт Gigapisar и приём телефонного WAV (`raw/gigapisar-observation-2026-11-30.md`).

- 2026-11-27T08:47:08Z — импорт спецификации и создание заметок о границе транспорта и результате вызова (`raw/pipecat-sip-audio-service-spec.md`).

- 2026-11-27T11:06:51Z — добавлена поправка: штатные библиотеки без патчей, ограничение доступа в окружении (`raw/pipecat-spec-amendment.md`).

- 2026-11-27T11:25:52Z — решение пользователя: допустить `codec: null`, если штатный API не сообщает кодек (`raw/codec-null-decision.md`).

- 2026-11-27T11:29:37Z — принято ограничение классификации закрытия штатным SDK (`raw/close-reason-decision.md`).

- 2026-11-27T12:09:59Z — подтверждено воспроизведение при исходящем вызове через Asterisk и временное UDP-перенаправление (`raw/asterisk-outbound-observation-2026-11-27.md`).

- 2026-11-27T12:17:14Z — выбран постоянный входной SIP-порт через управляемое UDP-перенаправление (`raw/fixed-sip-port-decision.md`).

- 2026-11-27T12:18:57Z — выбраны постоянные файлы и автозапуск пользовательского systemd-сервиса (`raw/systemd-user-autostart-2026-11-27.md`).

- 2026-11-27T12:25:22Z — выбран отдельный CLI исходящего звонка через AMI (`raw/outbound-cli-decision.md`).

- 2026-11-27T12:31:08Z — зафиксировано ограничение корреляции исходящего вызова с записью (`raw/outbound-recording-correlation.md`).

- 2026-11-27T12:34:48Z — согласован вывод пути к записи при одном звонке за раз (`raw/outbound-recording-single-call.md`).

- 2026-11-27T08:47:08Z — bundle initialized.
