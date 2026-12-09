import pytest

from sip_audio_service.spoken_numbers import for_speech


@pytest.mark.parametrize(('text', 'expected'), [
    ('1,3,5', 'один,три,пять'),
    ('в 1 час и в 3 часа', 'в один час и в три часа'),
    ('после 3', 'после трёх'),
    ('с 2 до 5', 'с двух до пяти'),
    ('5 декабря', 'пятого декабря'),
    ('21 декабря', 'двадцать первого декабря'),
    ('31 мая', 'тридцать первого мая'),
    ('в 15:30', 'в пятнадцать часов тридцать минут'),
    ('в 01:01', 'в один час одна минута'),
    ('после 15:30', 'после пятнадцати часов тридцати минут'),
    ('после 01:01', 'после одного часа одной минуты'),
    ('в 2026', 'в две тысячи двадцать шесть'),
    ('без цифр', 'без цифр'),
])
def test_spoken_numbers(text, expected):
    assert for_speech(text) == expected


@pytest.mark.parametrize('text', [
    '31.12.2026', '3-5', '-3', '25:00', '12:75', '10000', '32 мая',
    '2026-12-10T10:00:00+05:00', '2026 12 10', '2026, 12, 10',
    '10:00:00', '10:00Z', '10:00+05:00',
])
def test_ambiguous_or_invalid_numbers_are_not_spoken_as_something_else(text):
    with pytest.raises(ValueError):
        for_speech(text)
