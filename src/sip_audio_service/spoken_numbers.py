"""Render interview numbers as Russian speech without changing dialog state."""

import re

_UNITS = ('ноль', 'один', 'два', 'три', 'четыре', 'пять', 'шесть', 'семь', 'восемь', 'девять',
          'десять', 'одиннадцать', 'двенадцать', 'тринадцать', 'четырнадцать', 'пятнадцать',
          'шестнадцать', 'семнадцать', 'восемнадцать', 'девятнадцать')
_GENITIVE = ('нуля', 'одного', 'двух', 'трёх', 'четырёх', 'пяти', 'шести', 'семи', 'восьми', 'девяти',
             'десяти', 'одиннадцати', 'двенадцати', 'тринадцати', 'четырнадцати', 'пятнадцати',
             'шестнадцати', 'семнадцати', 'восемнадцати', 'девятнадцати')
_TENS = ('', '', 'двадцать', 'тридцать', 'сорок', 'пятьдесят', 'шестьдесят', 'семьдесят', 'восемьдесят', 'девяносто')
_TENS_GENITIVE = ('', '', 'двадцати', 'тридцати', 'сорока', 'пятидесяти', 'шестидесяти', 'семидесяти', 'восьмидесяти', 'девяноста')
_HUNDREDS = ('', 'сто', 'двести', 'триста', 'четыреста', 'пятьсот', 'шестьсот', 'семьсот', 'восемьсот', 'девятьсот')
_HUNDREDS_GENITIVE = ('', 'ста', 'двухсот', 'трёхсот', 'четырёхсот', 'пятисот', 'шестисот', 'семисот', 'восьмисот', 'девятисот')
_ORDINAL = ('', 'первого', 'второго', 'третьего', 'четвёртого', 'пятого', 'шестого', 'седьмого',
            'восьмого', 'девятого', 'десятого', 'одиннадцатого', 'двенадцатого', 'тринадцатого',
            'четырнадцатого', 'пятнадцатого', 'шестнадцатого', 'семнадцатого', 'восемнадцатого',
            'девятнадцатого', 'двадцатого', '', '', '', '', '', '', '', '', '', 'тридцатого')
_MONTH = re.compile(r'\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\b', re.IGNORECASE)
_TOKEN = re.compile(r'\d+(?::\d+)?')
_GENITIVE_CONTEXT = re.compile(r'\b(?:после|до|с|со|около|от)\s*$', re.IGNORECASE)


def _form(n: int, one: str, few: str, many: str) -> str:
    return many if 11 <= n % 100 <= 14 else one if n % 10 == 1 else few if n % 10 in (2, 3, 4) else many


def _number(n: int, genitive: bool = False, feminine: bool = False) -> str:
    if not 0 <= n <= 9999:
        raise ValueError('number outside supported speech range')
    if n == 0:
        return _GENITIVE[0] if genitive else _UNITS[0]
    parts = []
    if n >= 1000:
        thousands, n = divmod(n, 1000)
        parts.append(_number(thousands, genitive, feminine=True))
        parts.append(_form(thousands, 'тысячи', 'тысяч', 'тысяч') if genitive
                     else _form(thousands, 'тысяча', 'тысячи', 'тысяч'))
    hundreds, n = divmod(n, 100)
    if hundreds:
        parts.append((_HUNDREDS_GENITIVE if genitive else _HUNDREDS)[hundreds])
    if n >= 20:
        tens, n = divmod(n, 10)
        parts.append((_TENS_GENITIVE if genitive else _TENS)[tens])
    if n:
        word = (_GENITIVE if genitive else _UNITS)[n]
        if feminine and n in (1, 2):
            word = 'одной' if genitive and n == 1 else word if genitive else ('одна', 'две')[n - 1]
        parts.append(word)
    return ' '.join(parts)


def for_speech(text: str) -> str:
    """Spell numbers for interview TTS; reject ambiguous numeric formats."""
    if re.search(r'\d\s*[./–—-]\s*\d|(?<!\d)-\s*\d', text):
        raise ValueError('ambiguous numeric format in interview speech')
    if re.search(r'\b\d{4}\s*[, ]+\s*\d{1,2}\s*[, ]+\s*\d{1,2}\b|\b\d{1,2}:\d{2}:\d{2}\b|'
                 r'\b\d{1,2}:\d{2}\s*(?:Z\b|[+-]\d{2}(?::?\d{2})?)', text, re.IGNORECASE):
        raise ValueError('technical date or time format in interview speech')

    def replace(match: re.Match) -> str:
        token = match.group()
        if ':' in token:
            hours, minutes = token.split(':')
            if len(minutes) != 2 or int(hours) > 23 or int(minutes) > 59:
                raise ValueError('invalid time in interview speech')
            h, m = int(hours), int(minutes)
            if _GENITIVE_CONTEXT.search(text[:match.start()]):
                return (f"{_number(h, True)} {_form(h, 'часа', 'часов', 'часов')} "
                        f"{_number(m, True, feminine=True)} {_form(m, 'минуты', 'минут', 'минут')}")
            return (f"{_number(h)} {_form(h, 'час', 'часа', 'часов')} "
                    f"{_number(m, feminine=True)} {_form(m, 'минута', 'минуты', 'минут')}")
        n = int(token)
        if _MONTH.match(text, match.end()):
            if not 1 <= n <= 31:
                raise ValueError('invalid day of month in interview speech')
            if n <= 20 or n == 30:
                return _ORDINAL[n]
            tens, unit = divmod(n, 10)
            return f'{_TENS[tens]} {_ORDINAL[unit]}'
        return _number(n, genitive=bool(_GENITIVE_CONTEXT.search(text[:match.start()])))

    return _TOKEN.sub(replace, text)
