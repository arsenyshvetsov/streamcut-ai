import bisect
import json
import math
import os
import re
import shutil
import subprocess as sp
import sys
import time
import zipfile
from array import array
from pathlib import Path

from sources import MAX_DURATION, SourceError

THREADS = max(1, min(4, os.cpu_count() or 2))
SIZES = {480: (480, 854), 540: (540, 960), 720: (720, 1280), 1080: (1080, 1920)}
LOCAL = ['-protocol_whitelist', 'file,pipe', '-format_whitelist', 'mov,matroska,webm,mpegts,flv']
WORDS = re.compile(r"[\w’'-]+", re.UNICODE)
HOOK = re.compile(r'\b(почему|секрет|впервые|важно|ошиб\w*|представь\w*|внезапно|никогда|зачем|how|why|first|mistake|secret|imagine|never|surpris\w*)\b|[!?]', re.I)
STOP = set('это этот так как что вот или был она все для они где нам вам тебе себя очень есть чтобы если про еще ещё мне the and are was for this that with then you your have not can will from just really'.split())


def command(args, timeout=600, cwd=None):
    return sp.run(args, cwd=cwd, stdin=sp.DEVNULL, capture_output=True, check=True, timeout=timeout).stdout


def ffmpeg(args, timeout=600, cwd=None):
    return command(['ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error', '-y', '-filter_threads', '2', '-filter_complex_threads', '2', *args], timeout, cwd)


def inspect(source):
    try:
        data = json.loads(command(['ffprobe', '-v', 'error', *LOCAL, '-show_streams', '-show_format', '-of', 'json', str(source)], 35))
        video = next(row for row in data['streams'] if row['codec_type'] == 'video' and not row.get('disposition', {}).get('attached_pic'))
        total = float(data['format']['duration'])
        if 'hls' in data['format'].get('format_name', '') or total <= 0 or not math.isfinite(total) or total > MAX_DURATION:
            raise SourceError('Поддерживаются завершённые видео длительностью до 2 часов.')
        if video['width'] * video['height'] > 4096 * 2304:
            raise SourceError('Исходник слишком высокого разрешения. Выберите версию до 4K.')
        index = video['index']
        rotation = int(next((row['rotation'] for row in video.get('side_data_list', []) if 'rotation' in row), 0))
        return {'total': total, 'video': index, 'audio': any(row['codec_type'] == 'audio' for row in data['streams']), 'format': data['format']['format_name'], 'width': video['width'], 'height': video['height'], 'rotation': rotation}
    except (KeyError, ValueError, StopIteration, sp.SubprocessError) as exc:
        if isinstance(exc, SourceError):
            raise
        raise SourceError('По ссылке получен файл, который не удалось открыть как видео.') from exc


def demo(folder, speech=False, language='auto'):
    source = folder / 'demo.mp4'
    picture = ['-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=24']
    english = 'Why do the first seconds of a video matter? Open with a question. Tell one short story and finish with an action the viewer can take today.'
    russian = 'Почему так трудно выбрать лучшие моменты длинного видео? Представьте, что у вас есть два часа записи и всего тридцать секунд, чтобы объяснить главную мысль. Начните с вопроса. Покажите одну идею и закончите конкретным действием. Это простой способ удержать внимание и сделать видео полезнее.'
    if speech:
        audio = folder / 'speech.wav'
        synthesizer = shutil.which('espeak-ng') or shutil.which('espeak')
        if synthesizer:
            command([synthesizer, '-v', 'en' if language == 'en' else 'ru', '-s', '137', '-w', str(audio), english if language == 'en' else russian])
        else:
            ffmpeg(['-f', 'lavfi', '-i', f"flite=voice=slt:text='{english}'", str(audio)], 20)
        sound = ['-stream_loop', '-1', '-i', str(audio)]
    else:
        sound = ['-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=16000']
    ffmpeg([*picture, *sound, '-t', '48', '-c:v', 'libx264', '-threads', '2', '-preset', 'ultrafast', '-c:a', 'aac', str(source)], 75)
    return source


def audio_features(source, folder, total):
    raw = folder / 'levels.pcm'
    ffmpeg([*LOCAL, '-threads', '2', '-i', str(source), '-vn', '-sn', '-dn', '-ac', '1', '-ar', '4000', '-f', 's16le', str(raw)], min(480, 45 + total))
    levels = []
    with raw.open('rb') as file:
        while block := file.read(8000):
            values = array('h', block)
            if sys.byteorder != 'little':
                values.byteswap()
            levels.append(math.sqrt(sum(x * x for x in values) / len(values)))
    raw.unlink(missing_ok=True)
    return levels


def whisper(source, folder, total, language, emit):
    path = folder / 'speech.pcm'
    sample_rate = 16000
    ffmpeg([*LOCAL, '-threads', '2', '-i', str(source), '-vn', '-sn', '-dn', '-ac', '1', '-ar', str(sample_rate), '-f', 's16le', str(path)], min(600, 60 + total))
    try:
        from faster_whisper import WhisperModel
        import ctranslate2
        import numpy as np

        device = 'cuda' if ctranslate2.get_cuda_device_count() else 'cpu'
        model_name = os.getenv('STREAMCUT_WHISPER_MODEL', 'small' if device == 'cuda' else 'base')
        for selected in dict.fromkeys((device, 'cpu')):
            try:
                model = WhisperModel(model_name, device=selected, compute_type='int8_float16' if selected == 'cuda' else 'int8', cpu_threads=THREADS)
                segments = []
                detected = None if language == 'auto' else language
                offset = 0.0
                with path.open('rb') as audio_file:
                    while samples := audio_file.read(sample_rate * 2 * 600):
                        # FFmpeg decodes audio once; Whisper receives PCM without opening a PyAV container.
                        audio = np.frombuffer(samples, dtype='<i2').astype(np.float32)
                        audio *= 1 / 32768
                        stream, info = model.transcribe(audio, language=detected, word_timestamps=True, beam_size=3 if selected == 'cuda' else 1, vad_filter=True, condition_on_previous_text=False)
                        for item in stream:
                            detected = detected or info.language
                            words = [{'start': offset + word.start, 'end': offset + word.end, 'text': word.word.strip()} for word in item.words or [] if word.start < word.end and word.word.strip()]
                            segments.append({'start': offset + item.start, 'end': offset + item.end, 'text': item.text.strip(), 'words': words})
                            emit(min((offset + item.end) / total, 1))
                        offset += audio.size / sample_rate
                        emit(min(offset / total, 1))
                return {'segments': segments, 'language': detected}
            except (RuntimeError, ValueError):
                if selected == 'cpu':
                    raise
    finally:
        path.unlink(missing_ok=True)


def score_clips(segments, levels, total, length, count):
    duration = min(length, total)
    starts = [item['start'] for item in segments]
    peak = max(levels, default=0) or 1
    last_start = max(0., total - duration)
    grid = range(0, max(1, math.ceil(last_start)), max(3, length // 5))
    anchors = sorted({0., last_start, *map(float, grid), *(min(max(0., start - .12), last_start) for start in starts)})
    candidates = []
    for start in anchors:
        end = min(start + duration, total)
        near = segments[max(0, bisect.bisect_left(starts, start) - 1):bisect.bisect_left(starts, end)]
        if near:
            endings = [s['end'] for s in near if start + duration * .76 <= s['end'] <= end]
            if endings:
                end = min(end, max(endings) + .18)
        excerpts = [s for s in near if s['end'] > start and s['start'] < end]
        text = ' '.join(s['text'] for s in excerpts)
        intro = next((s['text'] for s in excerpts if s['start'] >= start - .4), '')
        tokens = WORDS.findall(text.casefold())
        speech = min(1., sum(max(0., min(end, s['end']) - max(start, s['start'])) for s in excerpts) / max(end - start, .1))
        energy = levels[int(start):math.ceil(end)]
        average = sum(energy) / max(len(energy), 1)
        energy_score = min(1., (max(energy, default=0) - average) / peak + .5 * average / peak)
        begins_clean = bool(excerpts and start - .18 <= excerpts[0]['start'] <= start + .75)
        ends_clean = bool(excerpts and end - .8 <= excerpts[-1]['end'] <= end)
        cuts_speech = bool(excerpts and (excerpts[0]['start'] < start - .18 or excerpts[-1]['end'] > end + .18))
        hook = min(1., len(HOOK.findall(intro)) / 2 + (.28 if 3 <= len(WORDS.findall(intro)) <= 14 else 0))
        varied = len(set(tokens)) / max(1, len(tokens))
        if excerpts:
            score = 22 + 25 * hook + 18 * speech + 12 * energy_score + 10 * varied + 7 * begins_clean + 6 * ends_clean - 12 * cuts_speech
            reasons = [f'речь занимает {round(speech * 100)}% отрезка']
            if hook > .24:
                reasons.append('зацепка в начале')
            if begins_clean and ends_clean:
                reasons.append('границы близки к границам фраз')
            if energy_score > .40:
                reasons.append('заметные изменения громкости')
        elif levels:
            score = 25 + 32 * energy_score
            reasons = ['отбор по динамике звука']
        else:
            score = None
            reasons = ['равномерная нарезка по времени']
        keywords = {term for term in tokens if len(term) >= 5 and term not in STOP}
        candidates.append({'start': start, 'end': end, 'text': text, 'intro': intro, 'score': round(score) if score is not None else None, 'reasons': reasons, 'terms': keywords, 'segments': excerpts})

    chosen = []
    for item in sorted(candidates, key=lambda x: (x['score'] or 0, -x['start']), reverse=True):
        conflict = False
        for other in chosen:
            overlap = min(item['end'], other['end']) - max(item['start'], other['start'])
            terms = item['terms'] | other['terms']
            duplicate = len(terms) >= 8 and len(item['terms'] & other['terms']) / len(terms) >= .78
            if overlap > .08 * duration or duplicate:
                conflict = True
                break
        if not conflict:
            chosen.append(item)
        if len(chosen) == count:
            break
    return chosen


def cut_ranges(clip, trim):
    start, end = clip['start'], clip['end']
    if not trim or len(clip['segments']) < 2:
        return [(start, end)]
    cuts = [(max(start, a['end'] + .35), min(end, b['start'] - .25)) for a, b in zip(clip['segments'], clip['segments'][1:]) if b['start'] - a['end'] >= 1.65]
    ranges = []
    for left, right in cuts[:6]:
        if left <= start + 1 or right >= end - 1:
            continue
        ranges.append((start, left))
        start = right
    return [*ranges, (start, end)]


def stamp(sec, ass=False):
    units = round(max(sec, 0) * (100 if ass else 1000))
    factor = 100 if ass else 1000
    hour, rest = divmod(units, 3600 * factor)
    minute, rest = divmod(rest, 60 * factor)
    seconds, fraction = divmod(rest, factor)
    return f'{hour}:{minute:02}:{seconds:02}.{fraction:02}' if ass else f'{hour:02}:{minute:02}:{seconds:02},{fraction:03}'


def safe_caption(text):
    return re.sub(r'[{}\\\r\n\x00-\x1f]', ' ', text).strip()


def ass_color(color):
    return f'&H00{color[5:7]}{color[3:5]}{color[1:3]}&'


def captions(segments, ranges, output, settings):
    groups, offset = [], 0.0
    for left, right in ranges:
        for seg in segments:
            if seg['end'] <= left or seg['start'] >= right:
                continue
            words = [word for word in seg['words'] if left < word['end'] and word['start'] < right]
            if not words and seg['words']:
                continue
            if not words and seg['text']:
                words = [{'start': seg['start'], 'end': seg['end'], 'text': seg['text']}]
            group = []
            for word in words:
                value = safe_caption(word['text'])
                if not value:
                    continue
                start = max(left, word['start']) - left + offset
                end = min(right, word['end']) - left + offset
                if group and (len(group) >= 5 or sum(len(entry[2]) + 1 for entry in group) + len(value) > 31 or start - group[0][0] > 2.5 or start - group[-1][1] > .45):
                    groups.append(group)
                    group = []
                group.append((start, end, value))
            if group:
                groups.append(group)
        offset += right - left
    if not groups:
        return False

    srt, ass = [], []
    style = settings['style']
    highlight = ass_color(settings['color'])
    size = {'small': 40, 'medium': 47, 'large': 54}[settings['caption_size']]
    alignment, margin_v = {'bottom': (2, 150), 'middle': (5, 0), 'top': (8, 118)}[settings['caption_position']]
    header = f'''[Script Info]
ScriptType: v4.00+
PlayResX: 720
PlayResY: 1280
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Clip,DejaVu Sans,{size},{highlight if style == 'karaoke' else '&H00FFFFFF&'},&H00FFFFFF&,&H24000000&,&H8F0D1020&,-1,0,0,0,100,100,0,0,{3 if style == 'card' else 1},{10 if style == 'card' else 4},2,{alignment},48,48,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
'''
    for i, words in enumerate(groups, 1):
        start = words[0][0]
        limit = groups[i][0][0] if i < len(groups) else offset
        end = min(limit, max(start + .35, words[-1][1]) + .13)
        if end - start < .08:
            continue
        plain = ' '.join(word[2] for word in words)
        srt.append(f'{len(srt) + 1}\n{stamp(start)} --> {stamp(end)}\n{plain}\n')
        styled = plain
        if style == 'karaoke':
            styled = ''.join(f'{{\\kf{max(1, round(100 * ((words[j+1][0] if j+1 < len(words) else right) - left)))}}}{word} ' for j, (left, right, word) in enumerate(words)).strip()
            styled = '{\\fad(75,90)}' + styled
        if style == 'focus':
            for index, (word_start, _, _) in enumerate(words):
                word_end = min(end, words[index + 1][0]) if index + 1 < len(words) else end
                if word_end - word_start < .02:
                    continue
                line = ' '.join(f'{{\\1c{highlight}}}{word}{{\\r}}' if j == index else word for j, (_, _, word) in enumerate(words))
                ass.append(f'Dialogue: 0,{stamp(word_start, True)},{stamp(word_end, True)},Clip,,0,0,0,,{line}')
        else:
            ass.append(f'Dialogue: 0,{stamp(start, True)},{stamp(end, True)},Clip,,0,0,0,,{styled}')
    if not srt:
        return False
    output.with_suffix('.srt').write_text('\n'.join(srt), encoding='utf-8')
    output.with_suffix('.ass').write_text(header + '\n'.join(ass) + '\n', encoding='utf-8')
    return True


def visual_track(source, clip, info):
    if info['width'] / info['height'] < .72 or info['rotation']:
        return None
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    detector = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
    if detector.empty():
        return None
    sample_w = 384
    sample_h = max(2, round(sample_w * info['height'] / info['width']))
    raw = command(['ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error', '-threads', '2', *LOCAL, '-ss', str(clip['start']), '-i', str(source), '-t', str(clip['end'] - clip['start']), '-map', f"0:{info['video']}", '-an', '-vf', f'fps=2,scale={sample_w}:{sample_h},format=gray', '-filter_threads', '2', '-threads:v', '1', '-f', 'rawvideo', 'pipe:1'], 75)
    frame_length = sample_w * sample_h
    faces_track, motion_track = [], []
    multiple = 0
    previous = None
    for i in range(len(raw) // frame_length):
        frame = np.frombuffer(raw, dtype=np.uint8, count=frame_length, offset=i * frame_length).reshape(sample_h, sample_w)
        faces = detector.detectMultiScale(frame, scaleFactor=1.15, minNeighbors=5, minSize=(22, 22))
        desired = None
        if len(faces):
            candidates = sorted(((float(x + w / 2) / sample_w, int(w) * int(h)) for x, y, w, h in faces), key=lambda point: point[1], reverse=True)
            desired = candidates[0][0]
            if len(candidates) > 1 and candidates[1][1] > .45 * candidates[0][1]:
                first, second = (row[0] for row in candidates[:2])
                if abs(first - second) > (9 / 16) / (info['width'] / info['height']) * .72:
                    multiple += 1
                desired = (first + second) / 2
        faces_track.append(desired)
        gray = cv2.GaussianBlur(frame, (5, 5), 0)
        motion = None
        if previous is not None:
            changed = cv2.absdiff(gray, previous) > 24
            density = float(changed.mean())
            if .002 <= density <= .18:
                columns = changed.sum(axis=0).cumsum()
                left, right = np.searchsorted(columns, columns[-1] * np.array([.15, .85]))
                if right - left < sample_w * .32:
                    motion = (left + right) / (2 * sample_w)
        motion_track.append(motion)
        previous = gray
    hits = sum(point is not None for point in faces_track)
    minimum = max(2, len(faces_track) // 4)
    if hits >= minimum and multiple > hits / 3:
        return 'fit', None
    if hits >= minimum:
        return 'Лицо в кадре', smooth_track(faces_track)
    if sum(point is not None for point in motion_track) >= minimum:
        return 'Движение в кадре', smooth_track(motion_track)
    return 'fit', None


def smooth_track(samples):
    center = next(point for point in samples if point is not None)
    points = []
    for point in samples:
        if point is not None and abs(point - center) > .022:
            center += max(-.13, min(.13, .52 * (point - center)))
        points.append(center)
    return points


def crop_commands(points, ranges, input_start):
    offset = 0.
    for left, right in ranges:
        for step in range(math.ceil((right - left) * 8)):
            at = step / 8
            position = min((left + at - input_start) * 2, len(points) - 1)
            i = int(position)
            center = points[i] + (points[min(i + 1, len(points) - 1)] - points[i]) * (position - i)
            yield offset + at, center
        offset += right - left


def render(source, folder, index, clip, media, settings):
    out = folder / f'clip-{index:02}.mp4'
    width, height = SIZES[settings['quality']]
    ranges = cut_ranges(clip, settings['mode'] == 'pro' and settings['trim'])
    cropped = settings['framing']
    points, focus_name = None, None
    if cropped == 'auto' and settings['mode'] == 'pro':
        try:
            track = visual_track(source, clip, media)
            if track:
                focus_name, points = track
        except (sp.SubprocessError, RuntimeError, ValueError):
            points = None
        if focus_name == 'fit':
            cropped = 'fit'
    with_captions = settings['style'] != 'off' and captions(clip['segments'], ranges, out, settings)
    start, end = clip['start'], clip['end']
    duration = sum(right - left for left, right in ranges)
    base = f"0:{media['video']}"
    has_audio = media['audio']
    graph = []
    if len(ranges) > 1:
        labels = []
        for idx, (left, right) in enumerate(ranges):
            graph.append(f'[{base}]trim=start={left-start:.4f}:end={right-start:.4f},setpts=PTS-STARTPTS[v{idx}]')
            labels.append(f'[v{idx}]')
            if has_audio:
                graph.append(f'[0:a:0]atrim=start={left-start:.4f}:end={right-start:.4f},asetpts=PTS-STARTPTS[a{idx}]')
                labels.append(f'[a{idx}]')
        graph.append(f'{"".join(labels)}concat=n={len(ranges)}:v=1:a={int(has_audio)}[vc]' + ('[ac]' if has_audio else ''))
        base = 'vc'
    if cropped == 'fit':
        graph.append(f'[{base}]split[back][front]')
        graph.append(f'[back]scale={width}:{height}:force_original_aspect_ratio=increase:force_divisible_by=2,crop={width}:{height},boxblur=16:2,setsar=1[blur]')
        graph.append(f'[front]scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1[fit]')
        graph.append('[blur][fit]overlay=(W-w)/2:(H-h)/2[framed]')
    else:
        crop = f'crop@focus={width}:{height}'
        send = ''
        if points:
            plan = folder / f'crop-{index:02}.txt'
            plan.write_text('\n'.join(f'{at:.4f} crop@focus x max(0,min(iw-ow,iw*{center:.4f}-ow/2));'.replace(',', r'\,') for at, center in crop_commands(points, ranges, start)), encoding='ascii')
            send = f'sendcmd=f={plan.name},'
            crop += f':x=max(0\\,min(iw-ow\\,iw*{points[0]:.4f}-ow/2))'
        graph.append(f'[{base}]scale={width}:{height}:force_original_aspect_ratio=increase:force_divisible_by=2,{send}{crop},setsar=1[framed]')
    graph.append(f'[framed]fps=30,format=yuv420p' + (f',ass={out.with_suffix(".ass").name}' if with_captions else '') + '[vout]')
    mapping = ['-map', '[vout]']
    if has_audio:
        audio = 'ac' if len(ranges) > 1 else '0:a:0'
        if settings['mode'] == 'pro':
            chain = 'highpass=f=70,loudnorm=I=-16:LRA=11:TP=-1.5,aresample=48000'
        else:
            chain = 'aresample=48000'
        graph.append(f'[{audio}]{chain}[aout]')
        mapping += ['-map', '[aout]']
    args = [*LOCAL, '-threads', '2', '-ss', f'{start:.4f}', '-t', f'{end-start:.4f}', '-i', str(source), '-filter_complex', ';'.join(graph), *mapping, '-t', f'{duration:.4f}', '-c:v', 'libx264', '-threads', str(THREADS), '-preset', 'veryfast' if settings['mode'] == 'fast' else 'fast', '-crf', '24' if settings['mode'] == 'fast' else '21', '-c:a', 'aac', '-b:a', '128k', '-movflags', '+faststart', str(out)]
    try:
        ffmpeg(args, 480, folder)
    except sp.CalledProcessError:
        if not points:
            raise
        return render(source, folder, index, clip, media, {**settings, 'framing': 'center'})
    try:
        ffmpeg([*LOCAL, '-ss', f'{min(2, duration / 3):.3f}', '-i', str(out), '-frames:v', '1', '-vf', 'scale=270:-2', '-q:v', '4', str(out.with_suffix('.jpg'))], 15)
    except sp.SubprocessError:
        out.with_suffix('.jpg').unlink(missing_ok=True)
    return out, with_captions, duration, focus_name if points else ('Размытый фон' if cropped == 'fit' else 'По центру')


def metadata(clip, index, out, has_srt, length, framing):
    intro = clip['intro'].strip()
    terms = [term for term in WORDS.findall(clip['text'].casefold()) if term in clip['terms']]
    ranked = sorted(dict.fromkeys(terms), key=lambda term: (-terms.count(term), terms.index(term)))
    title = intro if 8 <= len(intro) <= 72 else ' '.join(WORDS.findall(intro)[:10]).strip() or f'Фрагмент {index:02}'
    return {'index': index, 'file': out.name, 'has_srt': has_srt, 'has_poster': out.with_suffix('.jpg').is_file(), 'start': round(clip['start'], 2), 'end': round(clip['end'], 2), 'duration': round(length, 2), 'score': clip['score'], 'reasons': clip['reasons'], 'title': title[:92], 'description': clip['text'][:320].strip(), 'hashtags': [f'#{term}' for term in ranked[:4]], 'hooks': list(dict.fromkeys(filter(None, [intro[:140], ' '.join(WORDS.findall(intro)[:7])]))), 'tip': 'Проверьте, понятна ли первая фраза без контекста.' if intro else 'Добавьте краткий заголовок, который объясняет происходящее в кадре.', 'framing': framing}


def archive(folder, results):
    with zipfile.ZipFile(folder / 'StreamCut.zip', 'w') as package:
        for clip in results:
            path = folder / clip['file']
            package.write(path, path.name)
            if clip['has_srt']:
                package.write(path.with_suffix('.srt'), path.with_suffix('.srt').name)
        package.writestr('metadata.json', json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    task = json.load(sys.stdin)
    try:
        def emit(value):
            print(json.dumps({'progress': value}), flush=True)

        result = whisper(Path(task['source']), Path(task['folder']), task['total'], task['language'], emit)
        (Path(task['folder']) / 'transcript.json').write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
    except Exception:
        sys.exit(1)
