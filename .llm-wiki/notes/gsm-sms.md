---
type: Note
title: SMS через GSM-шлюз
description: Прямая отправка через SMSCommand GSM-шлюза отдельно от AMI Asterisk.
tags: [sms, gsm, asterisk]
sources: [raw/gsm-sms-api-2026-12-09.md, raw/gsm-sms-received-2026-12-09.md, raw/mcp-sms-contract-2026-12-09.md]
timestamp: 2026-12-09T13:28:01Z
---

# SMS через GSM-шлюз

Шлюз 192.168.0.50:5038 предоставляет SMSCommand через AMI/TCP; это отдельное подключение от [AMI Asterisk для звонков](/notes/transport-boundary.md). Пользователь `api` и пароль в приватном окружении MCP. При проверке span 2 был доступен; остальные три не обнаружили SIM. Состояние может измениться.

Одна пробная отправка URL-кодированного русского текста вернула UpdateSMSSend с Status 1. Пользователь подтвердил получение этого SMS на телефоне. [Документация Yeastar](https://support.yeastar.com/hc/en-us/articles/217392758-How-to-Use-TG-SMS-API).

Инструмент MCP `send_sms` отправляет SMS через тот же интерфейс. Идемпотентность резервируется до отправки и ограничена сроком хранения; неизвестный исход автоматически не повторяется. Статус `sent` не доказывает доставку. [Контракт](/raw/mcp-sms-contract-2026-12-09.md).

## timeline

- time: 2026-12-09T13:27:16Z
  kind: evidence
  summary: Шлюз принял тестовую SMS и сообщил успешную отправку; доставка на телефон не подтверждена.
  source: raw/gsm-sms-api-2026-12-09.md

- time: 2026-12-09T13:28:01Z
  kind: evidence
  summary: Пользователь подтвердил получение тестового сообщения на телефоне.
  source: raw/gsm-sms-received-2026-12-09.md

- time: 2026-12-09T13:28:01Z
  kind: decision
  summary: По запросу пользователя добавлена отправка через MCP с постоянным резервированием ключа и без автоматического повтора неизвестного исхода.
  source: raw/mcp-sms-contract-2026-12-09.md
