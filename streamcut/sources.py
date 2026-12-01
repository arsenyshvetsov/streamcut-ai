import http.client
import ipaddress
import json
import os
import re
import select
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

MAX_BYTES = 1_000_000_000
MAX_DURATION = 7_200
PLATFORMS = {
    'VK Видео': ('vkvideo.ru', 'vk.com'),
    'Rutube': ('rutube.ru',),
    'YouTube': ('youtube.com', 'youtu.be'),
    'Twitch': ('twitch.tv',),
    'Kick': ('kick.com',),
    'Vimeo': ('vimeo.com',),
    'Dailymotion': ('dailymotion.com', 'dai.ly'),
    'Bilibili': ('bilibili.com', 'b23.tv'),
    'TikTok': ('tiktok.com',),
}
MEDIA_EXTENSIONS = {'.mp4', '.mov', '.m4v', '.webm', '.mkv'}
BLOCKED_HOSTS = {'localhost', 'metadata', 'metadata.google.internal'}
TRANSLATED_NETWORKS = tuple(ipaddress.ip_network(mask) for mask in ('64:ff9b::/96', '64:ff9b:1::/48', '2002::/16', '2001::/32'))


class SourceError(ValueError):
    pass


def public_host(host, port):
    if not host or host.lower().rstrip('.') in BLOCKED_HOSTS or '.' not in host and ':' not in host:
        raise SourceError('Нужна публичная ссылка на видео.')
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for *_, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast or ip.is_reserved or any(ip in network for network in TRANSLATED_NETWORKS):
            raise SourceError('Ссылки на внутренние адреса недоступны.')
    return addresses


def open_public(host, port, timeout=16):
    # Optional owner-configured egress for exact public origins in restricted hosting networks.
    proxy = os.getenv('STREAMCUT_EGRESS_PROXY', '')
    approved = os.getenv('STREAMCUT_EGRESS_HOSTS', '').lower().split(',')
    if proxy and port == 443 and host.lower() in approved:
        address = urlsplit(proxy)
        if address.scheme == 'http' and address.hostname and address.port:
            upstream = http.client.HTTPConnection(address.hostname, address.port, timeout=timeout)
            upstream.set_tunnel(host, port)
            upstream.connect()
            return upstream.sock
    error = None
    for family, kind, proto, _, address in public_host(host, port):
        sock = socket.socket(family, kind, proto)
        sock.settimeout(timeout)
        try:
            sock.connect(address)
            return sock
        except OSError as exc:
            sock.close()
            error = exc
    raise error or OSError('No public address')


def split_url(url):
    if not url or len(url) > 4000 or any(ord(char) < 33 or ord(char) == 127 for char in url) or '\\' in url:
        raise SourceError('Вставьте полную ссылку на отдельное видео.')
    try:
        parsed = urlsplit(url)
        expected = 443 if parsed.scheme == 'https' else 80
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.port not in {None, expected}:
            raise ValueError
        host = parsed.hostname.rstrip('.').encode('idna').decode('ascii')
    except (ValueError, UnicodeError) as exc:
        raise SourceError('Вставьте ссылку HTTP или HTTPS без логина и пароля.') from exc
    if host in BLOCKED_HOSTS or host.endswith(('.local', '.internal', '.localhost', '.home.arpa')) or '.' not in host and ':' not in host:
        raise SourceError('Ссылки на внутренние адреса недоступны.')
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return parsed
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise SourceError('Ссылки на внутренние адреса недоступны.')
    return parsed


def source_url(url):
    parsed = split_url(url.strip())
    host = parsed.hostname.rstrip('.').lower()
    name = next((name for name, domains in PLATFORMS.items() if any(host == domain or host.endswith('.' + domain) for domain in domains)), None)
    path = parsed.path
    query = parsed.query
    if name == 'VK Видео':
        match = re.search(r'(?:video|clip)(-?\d+_\d+)', path + ' ' + ' '.join(parse_qs(query).get('z', [])))
        if path == '/video_ext.php':
            args = parse_qs(query)
            oid, vid = args.get('oid', [''])[0], args.get('id', [''])[0]
            if re.fullmatch(r'-?\d+', oid) and vid.isdigit():
                match = re.search(r'video(-?\d+_\d+)', f'video{oid}_{vid}')
        if match and not any(k in parse_qs(query) for k in ('hash', 'access_key')):
            prefix = 'clip' if '/clip' in path else 'video'
            return f'https://vkvideo.ru/{prefix}{match[1]}', name
    if name == 'YouTube' and re.fullmatch(r'/live/[\w-]{11}/?', path):
        return 'https://www.youtube.com/watch?v=' + path.split('/')[2], name
    if name == 'Twitch' and path.rstrip('/').count('/') <= 1 and host != 'clips.twitch.tv':
        raise SourceError('Для Twitch вставьте ссылку на запись /videos/… или клип.')
    if name == 'Kick' and path.rstrip('/').count('/') <= 1:
        raise SourceError('Для Kick вставьте ссылку на запись или клип, открытый без входа.')
    if name and path in {'', '/'}:
        raise SourceError('Откройте само видео и скопируйте его ссылку.')
    if Path(path).suffix.lower() in MEDIA_EXTENSIONS:
        name = None
    return urlunsplit(parsed._replace(fragment='', scheme='https' if name else parsed.scheme)), name or 'Прямая ссылка'


def connection(parsed):
    port = 443 if parsed.scheme == 'https' else 80
    host = parsed.hostname.encode('idna').decode('ascii')
    client = http.client.HTTPConnection(host, port, timeout=20)
    sock = open_public(host, port, timeout=20)
    try:
        client.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host) if port == 443 else sock
    except BaseException:
        sock.close()
        raise
    return client


def direct_download(url, target, progress):
    for attempt in range(3):
        try:
            return direct_request(url, target, progress)
        except (OSError, http.client.HTTPException) as exc:
            target.unlink(missing_ok=True)
            if attempt == 2:
                raise SourceError('Не удалось получить видео. Проверьте ссылку и доступ к файлу.') from exc
            time.sleep(1 + attempt)
    return target


def direct_request(url, target, progress):
    started = time.monotonic()
    for _ in range(6):
        parsed = split_url(url)
        path = urlunsplit(('', '', parsed.path or '/', parsed.query, ''))
        client = connection(parsed)
        try:
            client.request('GET', path, headers={'User-Agent': 'StreamCut/1.0', 'Accept-Encoding': 'identity'})
            reply = client.getresponse()
            if reply.status in {301, 302, 303, 307, 308} and reply.getheader('Location'):
                url = urljoin(url, reply.getheader('Location'))
                continue
            if reply.status in {408, 425, 429} or reply.status >= 500:
                raise OSError(f'HTTP {reply.status}')
            if reply.status != 200:
                raise SourceError('Файл недоступен. Проверьте, что ссылка открывается без входа.')
            length = reply.getheader('Content-Length', '')
            length = int(length) if length.isdigit() else None
            content_type = reply.getheader('Content-Type', '').split(';')[0].lower()
            if content_type and not (content_type.startswith('video/') or content_type == 'application/octet-stream'):
                raise SourceError('Ссылка открывает страницу или плейлист. Для этого адреса нужна прямая ссылка на видеофайл.')
            if length and length > MAX_BYTES:
                raise SourceError('Размер видео больше 1 ГБ. Выберите более короткую запись или меньшее разрешение исходника.')
            received, last = 0, started
            with target.open('wb') as file:
                while block := reply.read(256 * 1024):
                    received += len(block)
                    now = time.monotonic()
                    if received > MAX_BYTES or now - started > 900:
                        raise SourceError('Достигнут предел размера или времени загрузки.')
                    file.write(block)
                    if now - last >= .35:
                        speed = received / max(now - started, .01)
                        progress(received, length, speed, max(0, length - received) / speed if length else None)
                        last = now
            if length and received != length or not received:
                raise OSError('Incomplete download')
            progress(received, length, received / max(time.monotonic() - started, .01), 0)
            return target
        finally:
            client.close()
    raise SourceError('Слишком много перенаправлений.')


class GuardedTunnel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_CONNECT(self):
        try:
            parsed = split_url('https://' + self.path)
            if parsed.port != 443 or parsed.path or parsed.query or parsed.fragment:
                raise SourceError('Invalid tunnel target')
            upstream = open_public(parsed.hostname, 443)
        except (OSError, ValueError):
            self.send_error(403)
            return
        self.send_response(200)
        self.end_headers()
        with upstream:
            sockets = [self.connection, upstream]
            self.connection.settimeout(20)
            try:
                while True:
                    ready, _, _ = select.select(sockets, [], [], 35)
                    if not ready:
                        return
                    for current in ready:
                        block = current.recv(65536)
                        if not block:
                            return
                        (upstream if current is self.connection else self.connection).sendall(block)
            except OSError:
                return


class DownloadProxy(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def platform_download(url, folder, progress):
    # The downloader can only open HTTPS tunnels to resolved public addresses.
    with DownloadProxy(('127.0.0.1', 0), GuardedTunnel) as proxy:
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        try:
            port = proxy.server_address[1]
            return platform_worker(url, folder, progress, port)
        finally:
            proxy.shutdown()


def platform_worker(url, folder, progress, port):
    import yt_dlp

    def report(event):
        seen = sum(file.stat().st_size for file in folder.glob('download*') if file.is_file())
        if seen > MAX_BYTES:
            raise SourceError('Видео превышает лимит загрузки 1 ГБ.')
        if event.get('status') == 'downloading':
            progress(event.get('downloaded_bytes', 0), event.get('total_bytes') or event.get('total_bytes_estimate'), event.get('speed'), event.get('eta'))

    def metadata(info, *, incomplete=False):
        if info.get('is_live') or info.get('live_status') in {'is_live', 'is_upcoming'}:
            return 'STREAMCUT_LIVE'
        if (info.get('duration') or 0) > MAX_DURATION:
            return 'STREAMCUT_DURATION'
        if info.get('has_drm'):
            return 'STREAMCUT_DRM'
        return None

    options = {
        'format': 'bv*[height<=1080][protocol^=http]+ba[protocol^=http]/b[height<=1080][protocol^=http]/b[height<=1080][protocol=m3u8_native]/b[height<=1080][protocol=http_dash_segments]',
        'allowed_extractors': ['VK.*', 'Youtube', 'YoutubeTab', 'YoutubeYtBe', 'Twitch.*', 'Kick.*', 'Rutube.*', 'Vimeo.*', 'Dailymotion.*', 'Bili.*', 'TikTok.*'],
        'outtmpl': str(folder / 'download.%(ext)s'), 'noplaylist': True,
        'socket_timeout': 18, 'retries': 2, 'fragment_retries': 2,
        'extractor_retries': 1, 'concurrent_fragment_downloads': 5,
        'skip_unavailable_fragments': False, 'max_filesize': MAX_BYTES,
        'progress_hooks': [report], 'match_filter': metadata,
        'proxy': f'http://127.0.0.1:{port}', 'quiet': True, 'no_warnings': True,
        'hls_prefer_native': True, 'fixup': 'never', 'color': {'stdout': 'never', 'stderr': 'never'},
        'postprocessor_args': {'Merger+ffmpeg_i': ['-protocol_whitelist', 'file,pipe', '-format_whitelist', 'mov,matroska,webm,mpegts,flv,aac,mp3,ogg']},
    }
    if node := shutil.which('node'):
        options['js_runtimes'] = {'node': {'path': node}, 'deno': {}}
    with yt_dlp.YoutubeDL(options) as client:
        info = client.extract_info(url, download=False)
        if not info or info.get('_type') in {'playlist', 'multi_video'}:
            raise SourceError('Нужна ссылка на одно видео или завершённую запись трансляции.')
        reason = metadata(info)
        if reason == 'STREAMCUT_LIVE':
            raise SourceError('Трансляция ещё идёт. Вставьте ссылку на завершённую запись.')
        if reason == 'STREAMCUT_DURATION':
            raise SourceError('Длина записи превышает 2 часа.')
        if reason == 'STREAMCUT_DRM':
            raise SourceError('Источник использует DRM. Нужен разрешённый файл от правообладателя.')
        client.process_info(info)
    found = [file for file in folder.glob('download.*') if file.suffix.lower() in MEDIA_EXTENSIONS | {'.ts'}]
    if not found:
        raise SourceError('Не удалось получить видео. Проверьте, что запись публичная, завершённая и до 2 часов.')
    source = max(found, key=lambda file: file.stat().st_size)
    if source.stat().st_size > MAX_BYTES:
        raise SourceError('Видео превышает лимит загрузки 1 ГБ.')
    return source


def friendly_error(exc, platform):
    if isinstance(exc, SourceError):
        return str(exc)
    message = str(exc).casefold()
    if any(token in message for token in ('sign in', 'login', 'confirm you', 'cookies', '403', '429', 'captcha', 'restricted')):
        return f'{platform} ограничивает доступ с этого сервера. Попробуйте публичную запись или прямую ссылку на разрешённый файл.'
    if any(token in message for token in ('private', 'not available', 'unavailable', '404', '404 not found', 'geo')):
        return f'Запись на {platform} недоступна с этого сервера. Проверьте, открывается ли она без входа.'
    return f'Получить видео с {platform} не удалось. Проверьте, что ссылка ведёт на публичную завершённую запись.'


if __name__ == '__main__':
    # The URL arrives over stdin so signed links do not appear in command-line listings.
    request = json.load(sys.stdin)
    folder = Path(request['folder'])
    url, platform = request['url'], request['platform']
    last_update = 0.0

    def notify(received, total, speed, eta):
        global last_update
        now = time.monotonic()
        if now - last_update >= .35 or eta == 0:
            print(json.dumps({'progress': [received, total, speed, eta]}), flush=True)
            last_update = now

    try:
        result = direct_download(url, folder / 'download.mp4', notify) if platform == 'Прямая ссылка' else platform_download(url, folder, notify)
        print(json.dumps({'file': result.name}), flush=True)
    except Exception as error:
        print(json.dumps({'error': friendly_error(error, platform)}), flush=True)
        sys.exit(1)
