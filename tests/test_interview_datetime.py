from datetime import datetime, timedelta, timezone

import pytest

from sip_audio_service.interview_datetime import (
    parse_interview_datetime,
    spoken_interview_datetime,
)


@pytest.mark.parametrize(('text', 'expected'), [
    ('2026-12-11T14:00:00+05:00', datetime(2026, 12, 11, 14, tzinfo=timezone(timedelta(hours=5)))),
    ('2024-02-29T23:59:59Z', datetime(2024, 2, 29, 23, 59, 59, tzinfo=timezone.utc)),
    ('2026-01-01T00:01-03:30', datetime(2026, 1, 1, 0, 1, tzinfo=timezone(-timedelta(hours=3, minutes=30)))),
    ('2026-01-01T00:00:00.000001+00:00', datetime(2026, 1, 1, microsecond=1, tzinfo=timezone.utc)),
])
def test_parse_interview_datetime(text, expected):
    assert parse_interview_datetime(text) == expected


@pytest.mark.parametrize('text', [
    '2026-12-11T14:00:00', '2026-12-11', '2026-12-11 14:00:00+05:00',
    '20261211T140000+0500', '2026-12-11T14:00:00+0500',
    '2026-12-11T14:00:00+05', '2026-12-11T14:00:00z',
    '2026-12-11T14:00:00+05:60', '2026-12-11T14:00:00+24:00',
    '2026-02-29T14:00:00Z', '2026-12-11T24:00:00Z',
    '2026-12-11T14:00:60Z', '2026-12-11T14:00:00.1234567Z',
    ' 2026-12-11T14:00:00Z', 'tomorrow', '', None,
])
def test_reject_invalid_timestamps(text):
    with pytest.raises(ValueError):
        parse_interview_datetime(text)


@pytest.mark.parametrize(('text', 'expected'), [
    ('2026-12-11T14:00:00+05:00', 'пятница, одиннадцатого декабря, в четырнадцать часов'),
    ('2024-02-29T23:59:59Z', 'четверг, двадцать девятого февраля, в двадцать три часа пятьдесят девять минут пятьдесят девять секунд'),
    ('2026-01-01T00:01:01-03:30', 'четверг, первого января, в ноль часов одна минута одна секунда'),
    ('2026-05-31T02:02:02+14:00', 'воскресенье, тридцать первого мая, в два часа две минуты две секунды'),
    ('2026-12-11T11:11:11Z', 'пятница, одиннадцатого декабря, в одиннадцать часов одиннадцать минут одиннадцать секунд'),
    ('2026-12-11T14:00:00.000001Z', 'пятница, одиннадцатого декабря, в четырнадцать часов и одна микросекунда'),
    ('2026-12-11T14:00:01.123456Z', 'пятница, одиннадцатого декабря, в четырнадцать часов одна секунда и сто двадцать три тысячи четыреста пятьдесят шесть микросекунд'),
])
def test_spoken_interview_datetime(text, expected):
    assert spoken_interview_datetime(parse_interview_datetime(text)) == expected


def test_speech_rejects_naive_datetime():
    with pytest.raises(ValueError):
        spoken_interview_datetime(datetime(2026, 12, 11, 14))
