"""Render a listening catalogue without changing the live TTS service."""
import html
import json
from pathlib import Path
import subprocess
import sys

import numpy as np
import soundfile as sf
import torch

ROOT = Path(sys.argv[1])
OUT = Path(sys.argv[2])
TEXT = 'Здравствуйте! Рада вас слышать. Скажите, вам удобно сейчас говорить? Ждём вас завтра в половине четвёртого.'
STRESSED = 'Здр+авствуйте! Р+ада вас сл+ышать. Скаж+ите, вам уд+обно сейч+ас говор+ить? Ждём вас з+автра в полов+ине четвёртого.'
CIS = ('aigul', 'albina', 'alfia', 'alfia2', 'ekaterina', 'vika', 'karina', 'kejilgan', 'kermen', 'miyau', 'nurgul', 'oksana', 'onaoy', 'ramilia', 'saida', 'sibday', 'zara', 'zhadyra', 'zhazira', 'zinaida')
OUT.mkdir(parents=True, exist_ok=True)
torch.set_num_threads(4)
rows = []


def render(model, family, speaker, text, rate=24000):
    kwargs = dict(text=text, sample_rate=rate)
    if speaker is not None:
        kwargs['speaker'] = speaker
    with torch.inference_mode():
        audio = model.apply_tts(texts=[text], sample_rate=rate)[0] if speaker is None else model.apply_tts(**kwargs)
    audio = np.asarray(audio, dtype=np.float32).squeeze()
    if audio.ndim != 1 or not audio.size or not np.isfinite(audio).all() or np.max(np.abs(audio)) < .005:
        raise ValueError(f'Invalid audio: {family}/{speaker}')
    name = f'{family}-{speaker or family}'
    sf.write(OUT / f'{name}.wav', audio, rate, subtype='PCM_16')
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(OUT / f'{name}.wav'), '-ar', '8000', '-ac', '1', '-c:a', 'pcm_alaw', str(OUT / f'{name}-phone.wav')], check=True)
    rows.append(dict(name=name, model=family, speaker=speaker, seconds=round(len(audio)/rate, 2), rate=rate))
    print(name, flush=True)


def load(name):
    model = torch.package.PackageImporter(str(ROOT / 'weights' / f'{name}.pt')).load_pickle('tts_models', 'model')
    model.to(torch.device('cpu'))
    return model


model = load('v5_6_ru')
for speaker in ('baya', 'kseniya', 'xenia'):
    render(model, 'v5_6_ru', speaker, TEXT)
del model
model = load('v5_cis_base_nostress')
(OUT / 'cis-speakers.json').write_text(json.dumps(model.speakers, ensure_ascii=False, indent=2))
for voice in CIS:
    speaker = f'ru_{voice}'
    if speaker not in model.speakers:
        raise ValueError(f'Missing documented candidate: {speaker}')
    render(model, 'cis', speaker, STRESSED)
# The model has no ru_larisa; keep this separately labelled rather than inventing an ID.
render(model, 'cis-belarusian-experiment', 'bel_larisa', STRESSED)
del model
for voice in ('irina', 'natasha'):
    model = load(f'v2_{voice}')
    render(model, f'v2_{voice}', None, STRESSED, 16000)
    del model
(OUT / 'manifest.json').write_text(json.dumps(dict(text=TEXT, stressed_text=STRESSED, voices=rows), ensure_ascii=False, indent=2))
parts = ['<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Женские голоса Silero</title><main><h1>Женские голоса Silero</h1><p>Текущий голос телефонного стенда: <strong>baya (v5_6_ru)</strong>. Сервис не переключён.</p>', f'<p>Одинаковый текст: {html.escape(TEXT)}</p>', '<p>Слева — телефонный G.711 A-law 8 кГц, справа — оригинал (24 кГц; v2 — 16 кГц). CIS и v2 получают вручную расставленные ударения. Это не запись звонка.</p><p>CIS: кандидаты по именам; пол и акцент отдельных дикторов требуют прослушивания. bel_larisa — отдельно помеченная проба белорусского диктора на русском тексте, не штатный ru-голос.</p><table><thead><tr><th>Голос / модель</th><th>Телефон 8 кГц</th><th>Оригинал</th></tr></thead><tbody>']
for row in rows:
    name = row['name']
    parts.append(f'<tr><th scope="row">{html.escape(name)}</th><td><audio controls preload="none" src="{name}-phone.wav"></audio></td><td><audio controls preload="none" src="{name}.wav"></audio></td></tr>')
parts.append('</tbody></table></main></html>')
(OUT / 'index.html').write_text('\n'.join(parts), encoding='utf-8')
print(f'COMPLETE: {len(rows)} voices', flush=True)
