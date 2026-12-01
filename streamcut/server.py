import contextlib
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess as sp
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import engine
from sources import MAX_BYTES, SourceError, source_url

ROOT = Path(__file__).resolve().parent
DATA = Path(os.getenv('STREAMCUT_DATA', ROOT / '.data')).resolve()
PASSWORD = os.getenv('STREAMCUT_PASSWORD', secrets.token_urlsafe(16))
TOKEN = secrets.token_urlsafe(32)
COOKIE = 'streamcut_session'
TTL = 24 * 3600
LOCK = threading.RLock()
WAKE = threading.Event()
STOP = threading.Event()
ACTIVE = set()
ATTEMPTS = []
LOG = logging.getLogger('streamcut')
DATA.mkdir(mode=0o700, parents=True, exist_ok=True)


class Settings(BaseModel):
    url: str = Field(default='', max_length=4000)
    demo: Literal['video', 'speech'] | None = None
    consent: bool = False
    count: int = Field(default=3, ge=1, le=10)
    duration: int = Field(default=30, ge=15, le=60)
    quality: Literal[480, 540, 720, 1080] = 720
    mode: Literal['fast', 'pro'] = 'pro'
    framing: Literal['auto', 'center', 'fit'] = 'auto'
    style: Literal['focus', 'karaoke', 'clean', 'card', 'off'] = 'focus'
    color: str = Field(default='#b7ff7c', pattern=r'^#[a-fA-F0-9]{6}$')
    caption_size: Literal['small', 'medium', 'large'] = 'medium'
    caption_position: Literal['bottom', 'middle', 'top'] = 'bottom'
    language: Literal['auto', 'ru', 'en'] = 'auto'
    trim: bool = True


def sql(statement, args=(), fetch=False):
    with LOCK, contextlib.closing(sqlite3.connect(DATA / 'jobs.sqlite3', timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        cursor = db.execute(statement, args)
        return [dict(row) for row in cursor.fetchall()] if fetch else None


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def update(job_id, **values):
    columns = ', '.join(f'{key}=?' for key in values)
    sql(f'UPDATE jobs SET {columns}, updated=? WHERE id=?', (*values.values(), time.time(), job_id))


def view(job):
    return {key: job[key] for key in ('id', 'state', 'stage', 'progress', 'platform', 'created', 'updated', 'error')} | {
        'metrics': json.loads(job['metrics'] or '{}'), 'results': json.loads(job['results'] or '[]'),
    }


def acquire_worker(script, payload, callback, timeout, folder, size_limit=None):
    events = queue.Queue()
    error_output = sp.DEVNULL
    process = sp.Popen([sys.executable, str(ROOT / script)], stdin=sp.PIPE, stdout=sp.PIPE, stderr=error_output, text=True, start_new_session=True)
    with LOCK:
        ACTIVE.add(process)

    def read():
        for line in process.stdout:
            try:
                events.put(json.loads(line))
            except json.JSONDecodeError:
                continue
        events.put(None)

    threading.Thread(target=read, daemon=True).start()
    started = time.monotonic()
    response = {}
    try:
        process.stdin.write(encode(payload))
        process.stdin.close()
        while not STOP.is_set():
            if time.monotonic() - started > timeout:
                raise TimeoutError('Превышено время обработки. Попробуйте ролик короче или быстрый режим.')
            if size_limit and sum(p.stat().st_size for p in list(folder.glob('download*')) if p.exists()) > size_limit:
                raise SourceError('Видео превышает лимит загрузки 1 ГБ.')
            try:
                event = events.get(timeout=.5)
            except queue.Empty:
                continue
            if event is None:
                break
            if 'progress' in event:
                callback(event['progress'])
            else:
                response.update(event)
        else:
            raise InterruptedError
        status = process.wait(5)
        if 'error' in response:
            raise SourceError(response['error'])
        if status:
            raise RuntimeError(f'{script} failed')
        return response
    finally:
        if process.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(5)
        process.stdout.close()
        with LOCK:
            ACTIVE.discard(process)


def prune():
    now = time.time()
    for job in sql("SELECT id FROM jobs WHERE state IN ('done','error') AND updated < ?", (now-TTL,), True):
        shutil.rmtree(DATA / job['id'], ignore_errors=True)
        sql('DELETE FROM jobs WHERE id=?', (job['id'],))
    cache = DATA / 'cache'
    cache.mkdir(exist_ok=True)
    for item in cache.iterdir():
        if item.is_dir() and now - item.stat().st_mtime > TTL:
            shutil.rmtree(item, ignore_errors=True)


def cached_source(settings, job, folder, emit):
    cache_key = hashlib.sha256(settings['url'].encode()).hexdigest()
    cache = DATA / 'cache' / cache_key
    previous = sorted(cache.glob('source.*'))
    if previous:
        os.utime(cache)
        return previous[0], cache, True
    if shutil.disk_usage(DATA).free < MAX_BYTES * 3:
        raise SourceError('На сервере мало свободного места для видео и экспорта.')
    if settings['demo']:
        return engine.demo(folder, settings['demo'] == 'speech', settings['language']), folder, False
    emit('Получаем видео', .05)

    def report(stats):
        received, total, speed, eta = stats
        number = .05 + .30 * min(received / total, 1) if total else .05
        emit('Получаем видео', number, received=received, bytes_total=total, speed=speed, eta=eta)

    result = acquire_worker('sources.py', {'url': settings['url'], 'platform': job['platform'], 'folder': str(folder)}, report, 900, folder, MAX_BYTES * 2 + 5_000_000)
    src = folder / result['file']
    info = engine.inspect(src)
    entries = sorted((p for p in (DATA / 'cache').iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)
    while len(entries) >= 3:
        shutil.rmtree(entries.pop(0), ignore_errors=True)
    cache.mkdir(exist_ok=True)
    target = cache / ('source' + src.suffix)
    src.replace(target)
    (cache / 'media.json').write_text(encode(info), encoding='utf-8')
    return target, cache, False


def run_job(job):
    job_id = job['id']
    folder = DATA / job_id
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(mode=0o700)
    settings = json.loads(job['settings'])
    metrics = {}
    run_start = time.monotonic()

    def emit(stage, progress, **details):
        data = metrics | details
        update(job_id, stage=stage, progress=round(progress, 4), metrics=encode(data))

    update(job_id, state='running', stage='Проверяем источник', progress=.02)
    try:
        started = time.monotonic()
        src, cache, hit = cached_source(settings, job, folder, emit)
        media_file = cache / 'media.json'
        media = json.loads(media_file.read_text()) if media_file.is_file() else engine.inspect(src)
        total = media['total']
        metrics.update(download_seconds=round(time.monotonic()-started, 2), source_seconds=round(total, 2), cached_source=hit)
        if job['platform'] == 'Прямая ссылка' and not set(media['format'].split(',')) & {'mov', 'mp4', 'matroska', 'webm'}:
            raise SourceError('Поддерживаются прямые ссылки на MP4, MOV и WebM.')
        emit('Анализируем звук', .37)
        levels, segments, warnings = [], [], []
        if media['audio']:
            levels_path = cache / 'levels.json'
            if levels_path.is_file():
                levels = json.loads(levels_path.read_text())
            else:
                levels = engine.audio_features(src, folder, total)
                levels_path.write_text(encode(levels), encoding='utf-8')
        else:
            warnings.append('На исходнике нет звуковой дорожки. Клипы будут без звука и субтитров.')
        started = time.monotonic()
        if media['audio'] and settings['mode'] == 'pro' and max(levels, default=0) > 25:
            transcript = cache / f"transcript-{settings['language']}.json"
            emit('Распознаём речь', .42)
            try:
                if not transcript.is_file():
                    def transcription_progress(value):
                        emit('Распознаём речь', .42 + .23 * value)

                    acquire_worker('engine.py', {'source': str(src), 'folder': str(folder), 'total': total, 'language': settings['language']}, transcription_progress, min(2700, max(240, total * 2)), folder)
                    result_path = folder / 'transcript.json'
                    if result_path != transcript:
                        result_path.replace(transcript)
                detected = json.loads(transcript.read_text())
                segments = detected['segments']
                metrics.update(language=detected['language'], speech_segments=len(segments))
                if not segments:
                    warnings.append('Речь не обнаружена. Клипы выбраны по динамике звука.')
            except (TimeoutError, RuntimeError, FileNotFoundError, json.JSONDecodeError):
                warnings.append('Распознавание речи недоступно. Клипы созданы по динамике звука, без субтитров.')
        elif media['audio'] and settings['mode'] == 'pro':
            warnings.append('На исходнике не обнаружено слышимой речи.')
        metrics['transcription_seconds'] = round(time.monotonic() - started, 2)
        emit('Выбираем фрагменты', .67)
        clips = engine.score_clips(segments, levels, total, settings['duration'], settings['count'])
        if len(clips) < settings['count']:
            warnings.append(f'Нашлось {len(clips)} из {settings["count"]} фрагментов без существенных повторов.')
        results = []
        started = time.monotonic()
        for i, clip in enumerate(clips, 1):
            if STOP.is_set():
                raise InterruptedError
            if shutil.disk_usage(DATA).free < 450_000_000:
                raise SourceError('На сервере недостаточно места для экспорта роликов.')
            emit(f'Монтируем ролик {i} из {len(clips)}', .70 + .25 * (i - 1) / len(clips))
            out, has_srt, length, framing = engine.render(src, folder, i, clip, media, settings)
            results.append(engine.metadata(clip, i, out, has_srt, length, framing))
        emit('Собираем архив', .97)
        engine.archive(folder, results)
        metrics.update(render_seconds=round(time.monotonic()-started, 2), elapsed=round(time.monotonic()-run_start, 2), warnings=warnings)
        keep = {'StreamCut.zip', *(row['file'] for row in results), *(Path(row['file']).with_suffix('.srt').name for row in results if row['has_srt']), *(Path(row['file']).with_suffix('.jpg').name for row in results if row['has_poster'])}
        for path in folder.iterdir():
            if path.name not in keep:
                path.unlink(missing_ok=True)
        update(job_id, state='done', stage='Готово', progress=1, metrics=encode(metrics), results=encode(results), settings='{}')
    except InterruptedError:
        update(job_id, state='queued', stage='В очереди', progress=0)
    except (SourceError, TimeoutError) as exc:
        shutil.rmtree(folder, ignore_errors=True)
        update(job_id, state='error', stage='Обработка остановлена', error=str(exc), settings='{}')
    except Exception:
        LOG.exception('Processing failed for %s', job_id)
        shutil.rmtree(folder, ignore_errors=True)
        update(job_id, state='error', stage='Обработка остановлена', error='Не удалось смонтировать видео. Попробуйте другой исходник, меньшее разрешение или быстрый режим.', settings='{}')


def work():
    while not STOP.is_set():
        prune()
        queued = sql("SELECT * FROM jobs WHERE state='queued' ORDER BY created LIMIT 1", fetch=True)
        if queued:
            run_job(queued[0])
        else:
            WAKE.wait(30)
            WAKE.clear()


def initialize():
    for program in ('ffmpeg', 'ffprobe'):
        if not shutil.which(program):
            raise RuntimeError(f'Install {program} before starting StreamCut')
    sql('''CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, created REAL NOT NULL, updated REAL NOT NULL,
        state TEXT NOT NULL, stage TEXT NOT NULL, progress REAL NOT NULL, platform TEXT NOT NULL,
        settings TEXT NOT NULL, metrics TEXT, results TEXT, error TEXT)''')
    sql("UPDATE jobs SET state='queued', stage='В очереди', progress=0 WHERE state='running'")
    STOP.clear()


@asynccontextmanager
async def lifespan(_):
    initialize()
    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    yield
    STOP.set()
    WAKE.set()
    with LOCK:
        for process in ACTIVE:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
    worker.join(timeout=3)


app = FastAPI(title='StreamCut Studio', docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


def problem(message, status):
    return JSONResponse({'error': message}, status_code=status)


@app.middleware('http')
async def access(request, call_next):
    path, method = request.url.path, request.method
    if path.startswith('/api/'):
        if method != 'GET' and request.headers.get('x-streamcut') != 'studio':
            return problem('Обновите страницу приложения и попробуйте снова.', 403)
        if method == 'POST':
            size = request.headers.get('content-length', '')
            if not size.isdigit() or int(size) > 12000:
                return problem('Запрос слишком большой.', 413)
        if path != '/api/login' and not hmac.compare_digest(request.cookies.get(COOKIE, '').encode(), TOKEN.encode()):
            return problem('Откройте студию под своим паролем.', 401)
    response = await call_next(request)
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['Content-Security-Policy'] = "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; media-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    if not path.startswith('/static/'):
        response.headers['Cache-Control'] = 'private, no-store'
    return response


@app.get('/')
def index():
    return FileResponse(ROOT / 'web' / 'index.html')


@app.get('/healthz')
def health():
    return {'ok': True}


class Login(BaseModel):
    password: str = Field(max_length=250)


@app.post('/api/login')
def login(body: Login, request: Request):
    now = time.monotonic()
    with LOCK:
        ATTEMPTS[:] = [at for at in ATTEMPTS if now - at < 90]
        if len(ATTEMPTS) >= 14:
            return problem('Слишком много попыток. Подождите полторы минуты.', 429)
        if not hmac.compare_digest(body.password.encode(), PASSWORD.encode()):
            ATTEMPTS.append(now)
            return problem('Пароль не подошёл. Скопируйте пароль из окна запуска.', 401)
    response = JSONResponse({'ok': True})
    secure = request.url.scheme == 'https' or os.getenv('STREAMCUT_SECURE_COOKIE') == '1'
    response.set_cookie(COOKIE, TOKEN, httponly=True, secure=secure, samesite='lax', max_age=TTL)
    return response


@app.get('/api/jobs')
def jobs():
    return [view(row) for row in sql('SELECT * FROM jobs ORDER BY created DESC LIMIT 25', fetch=True)]


@app.post('/api/jobs')
def create(body: Settings):
    if body.demo:
        platform = 'Демо с речью' if body.demo == 'speech' else 'Демо'
        body.url = ''
    else:
        if not body.consent:
            return problem('Подтвердите, что у вас есть право обрабатывать видео.', 400)
        try:
            body.url, platform = source_url(body.url)
        except SourceError as exc:
            return problem(str(exc), 400)
    with LOCK:
        if len(sql("SELECT id FROM jobs WHERE state IN ('queued','running')", fetch=True)) >= 3:
            return problem('Очередь занята. Дождитесь завершения одного из заданий.', 429)
        now = time.time()
        job_id = secrets.token_hex(12)
        sql('INSERT INTO jobs (id,created,updated,state,stage,progress,platform,settings) VALUES (?,?,?,?,?,?,?,?)', (job_id, now, now, 'queued', 'В очереди', 0, platform, encode(body.model_dump())))
    WAKE.set()
    return JSONResponse({'id': job_id}, status_code=201)


def lookup(job_id):
    if not re.fullmatch(r'[0-9a-f]{24}', job_id):
        return None
    found = sql('SELECT * FROM jobs WHERE id=?', (job_id,), True)
    return found[0] if found else None


@app.get('/api/jobs/{job_id}')
def get_job(job_id: str):
    job = lookup(job_id)
    return view(job) if job else problem('Задание недоступно или уже удалено.', 404)


@app.get('/api/jobs/{job_id}/files/{filename}')
def file(job_id: str, filename: str, download: bool = False):
    job = lookup(job_id)
    if not job or job['state'] != 'done' or not re.fullmatch(r'(?:clip-\d\d\.(?:mp4|srt|jpg)|StreamCut\.zip)', filename):
        return problem('Файл недоступен.', 404)
    path = DATA / job_id / filename
    if not path.is_file():
        return problem('Файл недоступен или уже удалён.', 404)
    return FileResponse(path, filename=filename, content_disposition_type='attachment' if download or path.suffix in {'.srt', '.zip'} else 'inline')


app.mount('/static', StaticFiles(directory=ROOT / 'web'), name='static')


def main():
    import uvicorn
    if 'STREAMCUT_PASSWORD' not in os.environ:
        print(f'Пароль StreamCut: {PASSWORD}', flush=True)
    uvicorn.run(app, host=os.getenv('STREAMCUT_HOST', '127.0.0.1'), port=int(os.getenv('PORT', '7860')), proxy_headers=False, access_log=False)


if __name__ == '__main__':
    main()
