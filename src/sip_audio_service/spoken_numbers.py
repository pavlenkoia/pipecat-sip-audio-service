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

_ADDRESS_LETTERS = dict(zip(
    'абвгдеёжзийклмнопрстуфхцчшщыэюяabcdefghijklmnopqrstuvwxyz',
    ('а', 'бэ', 'вэ', 'гэ', 'дэ', 'е', 'ё', 'жэ', 'зэ', 'и', 'и краткое', 'ка', 'эль', 'эм',
     'эн', 'о', 'пэ', 'эр', 'эс', 'тэ', 'у', 'эф', 'ха', 'цэ', 'че', 'ша', 'ща', 'ы', 'э', 'ю', 'я',
     'эй', 'би', 'си', 'ди', 'и', 'эф', 'джи', 'эйч', 'ай', 'джей', 'кей', 'эл', 'эм', 'эн',
     'оу', 'пи', 'кью', 'ар', 'эс', 'ти', 'ю', 'ви', 'дабл-ю', 'экс', 'уай', 'зэд')))
_ADDRESS_ORDINAL = {
    1: 'перв', 2: 'втор', 3: 'треть', 4: 'четвёрт', 5: 'пят', 6: 'шест',
    7: 'седьм', 8: 'восьм', 9: 'девят', 10: 'десят', 11: 'одиннадцат',
    12: 'двенадцат', 13: 'тринадцат', 14: 'четырнадцат', 15: 'пятнадцат',
    16: 'шестнадцат', 17: 'семнадцат', 18: 'восемнадцат', 19: 'девятнадцат',
    20: 'двадцат', 30: 'тридцат', 40: 'сороков', 50: 'пятидесят',
    60: 'шестидесят', 70: 'семидесят', 80: 'восьмидесят', 90: 'девяност',
}


def address_for_speech(text: str) -> str:
    """Spell supported address numbers, rejecting ambiguous numeric formats."""
    if re.search(r'(?<!\w)[-−]\s*\d', text):
        raise ValueError('unsupported address number')
    def replace(match: re.Match) -> str:
        token = match.group()
        ordinal = re.fullmatch(r'(\d+)-(й|я|е|го|му|м|ю)', token, re.IGNORECASE)
        if ordinal:
            n = int(ordinal[1])
            suffix = ordinal[2].lower()
            last = n if n <= 20 or n % 10 == 0 else n % 10
            if n > 99 or last not in _ADDRESS_ORDINAL:
                raise ValueError('unsupported address ordinal')
            stem = _ADDRESS_ORDINAL[last]
            endings = {'й': 'ий' if last == 3 else 'ой' if last == 2 else 'ый',
                       'я': 'я' if last == 3 else 'ая', 'е': 'е' if last == 3 else 'ое',
                       'го': 'его' if last == 3 else 'ого', 'му': 'ему' if last == 3 else 'ому',
                       'м': 'ем' if last == 3 else 'ом', 'ю': 'ю' if last == 3 else 'ую'}
            prefix = _number(n - last) + ' ' if n != last else ''
            return prefix + stem + endings[suffix]
        house = re.fullmatch(r'(\d+)(?:([/-])(\d+))?([а-яёa-z])?', token, re.IGNORECASE)
        if not house:
            raise ValueError('unsupported address number')
        result = _number(int(house[1]))
        if house[2]:
            result += (' дробь ' if house[2] == '/' else ' дефис ') + _number(int(house[3]))
        if house[4]:
            try:
                result += ' ' + _ADDRESS_LETTERS[house[4].lower()]
            except KeyError:
                raise ValueError('unsupported address letter') from None
        return result

    converted = re.sub(r'\d[\w/:–—-]*(?:\.\d[\w./:–—-]*)?', replace, text, flags=re.UNICODE)
    if re.search(r'\d', converted):
        raise ValueError('unsupported address number')
    return for_speech(converted)


def interview_for_speech(text: str, location: str | None) -> str:
    """Render a reply without interpreting address punctuation as dates or ranges."""
    if not location or location not in text:
        return for_speech(text)
    return address_for_speech(location).join(
        for_speech(part).replace('СМС-сообщением', 'эсэмэс-сообщением')
        for part in text.split(location)
    )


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
