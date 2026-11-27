# Наблюдение: порт SIP в штатных версиях

Источники: Pipecat v1.17.0 `src/pipecat/transports/sip/connection.py`, baresip-python v0.6.1 и его закреплённый libbaresip `src/uag.c`.

- В публичном конструкторе `SIPConnection` есть `net_interface`, но нет настройки SIP-порта.
- При отсутствии `sip_listen` ветка `uag_transp_add` копирует локальный адрес и устанавливает порт 0 перед `sip_transp_add`; порт выбирает операционная система.
- Локальная проверка `uv run --locked pytest -q tests/test_startup.py tests/test_call.py tests/test_record_echo.py tests/test_sip_wire.py` прошла: 17 passed. Сетевой тест осуществил три собственных loopback-вызова на один порт: два штатных и один с отбоем во время записи.

Проверка на Asterisk не проводилась.
