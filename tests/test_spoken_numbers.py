import pytest

from sip_audio_service.spoken_numbers import address_for_speech, for_speech, interview_for_speech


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


@pytest.mark.parametrize(('text', 'expected'), [
    ('улица Братьев Кашириных, дом 99б', 'улица Братьев Кашириных, дом девяносто девять бэ'),
    ('дом 99, корпус 2, строение 3', 'дом девяносто девять, корпус два, строение три'),
    ('дом 99/2', 'дом девяносто девять дробь два'),
    ('дом 99-2', 'дом девяносто девять дефис два'),
    ('улица 40 лет Победы', 'улица сорок лет Победы'),
    ('1-я улица', 'первая улица'),
    ('дом 99.', 'дом девяносто девять.'),
])
def test_address_numbers(text, expected):
    assert address_for_speech(text) == expected


@pytest.mark.parametrize('text', ['дом 1.2.3', 'дом 10000', 'дом 1:30', 'дом 1/2/3', 'дом -3'])
def test_unsupported_address_numbers(text):
    with pytest.raises(ValueError):
        address_for_speech(text)


def test_address_in_reply_is_converted_only_for_speech():
    address = 'улица Мира, дом 99/2'
    reply = f'Адрес: {address}. Время: 15:30.'
    assert interview_for_speech(reply, address) == (
        'Адрес: улица Мира, дом девяносто девять дробь два. '
        'Время: пятнадцать часов тридцать минут.')
    assert address in reply


def test_sms_is_spoken_phonetically_without_changing_dialogue():
    location = 'улица Мира, дом 99б'
    text = f'Адрес: {location}. Отправлю СМС-сообщением. Спасибо, до свидания!'
    assert interview_for_speech(text, location) == (
        'Адрес: улица Мира, дом девяносто девять бэ. '
        'Отправлю эсэмэс-сообщением. Спасибо, до свидания!')
    assert 'СМС-сообщением' in text
