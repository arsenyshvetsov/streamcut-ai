"""Run against a StreamCut process on localhost. No third-party test framework needed."""
import io
import json
import os
import subprocess
import tempfile
import time
import zipfile
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

BASE = os.getenv('STREAMCUT_TEST_BASE', 'http://127.0.0.1:7860')
PASSWORD = os.environ['STREAMCUT_PASSWORD']
BROWSER = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
ANON = build_opener(ProxyHandler({}))


def request(path, data=None, expected=200, browser=BROWSER, headers=None, raw=False):
    body = json.dumps(data).encode() if data is not None else None
    if headers is None:
        headers = {'Content-Type': 'application/json', 'X-StreamCut': 'studio'} if body else {}
    try:
        result = browser.open(Request(BASE + path, data=body, headers=headers), timeout=12)
    except HTTPError as exc:
        result = exc
    with result:
        assert expected == result.status, (path, expected, result.status, result.read(200))
        data = result.read()
        return data if raw else json.loads(data)


def wait(job_id, max_seconds=190):
    started = time.monotonic()
    stages = set()
    while time.monotonic() - started < max_seconds:
        job = request(f'/api/jobs/{job_id}')
        stages.add(job['stage'])
        if job['state'] in {'done', 'error'}:
            print(json.dumps({'platform': job['platform'], 'state': job['state'], 'stages': sorted(stages), 'metrics': job['metrics'], 'clips': len(job['results']), 'error': job['error']}, ensure_ascii=False), flush=True)
            return job
        time.sleep(.45)
    raise AssertionError(f'Job {job_id} did not finish in time')


def start(**options):
    return request('/api/jobs', options, expected=201)['id']


def check_clips(job, size, number, srt=False):
    assert job['state'] == 'done' and len(job['results']) >= number, job
    root = f"/api/jobs/{job['id']}/files/"
    request(root + 'StreamCut.zip', expected=401, browser=ANON)
    package = request(root + 'StreamCut.zip?download=true', raw=True)
    subtitle_count = 0
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        assert archive.testzip() is None
        assert 'metadata.json' in archive.namelist()
        for clip in job['results']:
            filename = clip['file']
            assert request(root + filename, raw=True, headers={'Range': 'bytes=0-63'}, expected=206) == archive.read(filename)[:64]
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / filename
                path.write_bytes(archive.read(filename))
                output = subprocess.check_output(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(path)])
                video = next(row for row in json.loads(output)['streams'] if row['codec_type'] == 'video')
                assert (video['width'], video['height']) == size and video['codec_name'] == 'h264' and video['pix_fmt'] == 'yuv420p', video
            if clip['has_srt']:
                assert '-->' in archive.read(filename.replace('.mp4', '.srt')).decode(), clip
                subtitle_count += 1
            if clip['has_poster']:
                assert request(root + filename.replace('.mp4', '.jpg'), raw=True).startswith(b'\xff\xd8')
    assert not srt or subtitle_count, job


def main():
    request('/healthz')
    request('/api/jobs', expected=401, browser=ANON)
    request('/api/login', {'password': PASSWORD}, expected=403, headers={'Content-Type': 'application/json'})
    request('/api/login', {'password': 'wrong'}, expected=401)
    request('/api/login', {'password': PASSWORD})
    for url in ('file:///etc/passwd', 'http://127.0.0.1/a.mp4', 'http://169.254.169.254/a.mp4', 'http://localhost/a.mp4', 'https://anyuser@example.com/a.mp4', 'https://twitch.tv/streamer/'):
        request('/api/jobs', {'url': url, 'consent': True}, expected=400)
    request('/api/jobs', {'url': 'https://example.com/video.mp4', 'consent': False}, expected=400)
    check_clips(wait(start(demo='video', mode='fast', count=2, duration=15, quality=480, framing='fit')), (480, 854), 2)
    check_clips(wait(start(demo='speech', mode='pro', count=1, duration=22, quality=720, language='en')), (720, 1280), 1, srt=True)
    sample = os.getenv('STREAMCUT_TEST_MEDIA')
    if sample:
        job = wait(start(url=sample, consent=True, mode='pro', count=2, duration=15, quality=720, language='en'))
        check_clips(job, (720, 1280), 2, srt=True)
        second = wait(start(url=sample, consent=True, mode='fast', count=1, duration=15, quality=1080))
        check_clips(second, (1080, 1920), 1)
        assert second['metrics']['cached_source'], second
    print('Smoke test passed', flush=True)


if __name__ == '__main__':
    main()
