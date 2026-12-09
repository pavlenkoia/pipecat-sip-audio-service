"""Parse interview timestamps and render their original wall time for speech."""

import re
from datetime import datetime

from .spoken_numbers import _form, _number, for_speech


_TIMESTAMP = re.compile(
    r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}'
    r'(?::\d{2}(?:\.\d{1,6})?)?'
    r'(?P<offset>Z|[+-]\d{2}:\d{2})',
    re.ASCII,
)
_WEEKDAYS = ('понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота', 'воскресенье')
_MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля',
           'августа', 'сентября', 'октября', 'ноября', 'декабря')


def parse_interview_datetime(value: str) -> datetime:
    """Parse an ISO timestamp with an explicit offset, without losing precision."""
    if not isinstance(value, str) or not (match := _TIMESTAMP.fullmatch(value)):
        raise ValueError('interview time must be an ISO 8601 timestamp with an offset')
    offset = match.group('offset')
    if offset != 'Z' and (int(offset[1:3]) > 23 or int(offset[4:6]) > 59):
        raise ValueError('invalid UTC offset')
    return datetime.fromisoformat(value)


def _microseconds_for_speech(value: int) -> str:
    thousands, remainder = divmod(value, 1000)
    parts = []
    if thousands:
        parts.extend((_number(thousands, feminine=True),
                      _form(thousands, 'тысяча', 'тысячи', 'тысяч')))
    if remainder:
        parts.append(_number(remainder, feminine=True))
    parts.append(_form(value, 'микросекунда', 'микросекунды', 'микросекунд'))
    return ' '.join(parts)


def spoken_interview_datetime(value: datetime) -> str:
    """Describe the date and wall time in the datetime's own offset."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('interview time must have an offset')
    date = for_speech(f'{value.day} {_MONTHS[value.month - 1]}')
    time = (for_speech(f'{value.hour:02d}:{value.minute:02d}') if value.minute else
            f"{_number(value.hour)} {_form(value.hour, 'час', 'часа', 'часов')}")
    result = f'{_WEEKDAYS[value.weekday()]}, {date}, в {time}'
    if value.second:
        result += (f" {_number(value.second, feminine=True)} "
                   f"{_form(value.second, 'секунда', 'секунды', 'секунд')}")
    if value.microsecond:
        result += f' и {_microseconds_for_speech(value.microsecond)}'
    return result
