"""Exercise long/silent input, clip timing and URL classification without a web server."""
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine
from sources import SourceError, source_url


def main():
    links = {
        'VK Видео': 'https://vk.com/video?z=video-123_456%2F123',
        'Rutube': 'https://rutube.ru/video/0123456789abcdef0123456789abcdef/',
        'YouTube': 'https://youtube.com/live/eRsGyueVLvQ?si=example',
        'Twitch': 'https://www.twitch.tv/videos/123456789',
        'Kick': 'https://kick.com/example/videos/98b40371-b8b5-4321-9c11-8c71042fff6d',
        'Vimeo': 'https://vimeo.com/123456789',
        'Dailymotion': 'https://www.dailymotion.com/video/x123456',
        'Bilibili': 'https://www.bilibili.com/video/BV1Uu411q7rs',
        'TikTok': 'https://www.tiktok.com/@studio/video/1234567890123456789',
    }
    for provider, link in links.items():
        resolved, actual = source_url(link)
        assert actual == provider and resolved.startswith('https://'), link
    assert source_url(links['VK Видео'])[0] == 'https://vkvideo.ru/video-123_456'
    assert source_url(links['YouTube'])[0] == 'https://www.youtube.com/watch?v=eRsGyueVLvQ'

    with tempfile.TemporaryDirectory() as working:
        folder = Path(working)
        source = folder / 'source.mp4'
        engine.ffmpeg(['-f', 'lavfi', '-i', 'color=c=0x5D368D:s=320x180:r=8', '-t', '900', '-an', '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '2', str(source)])
        started = time.monotonic()
        media = engine.inspect(source)
        assert round(media['total']) == 900 and not media['audio']
        clips = engine.score_clips([], [], media['total'], 15, 3)
        settings = {'quality': 480, 'framing': 'center', 'style': 'off', 'mode': 'fast', 'trim': False}
        for i, clip in enumerate(clips, 1):
            video, has_srt, seconds, _ = engine.render(source, folder, i, clip, media, settings)
            result = engine.inspect(video)
            assert not has_srt and not result['audio'] and round(seconds) == 15
        assert len(clips) == 3
        print(f'900 s silent source → 3 × 15 s 480p in {time.monotonic() - started:.2f} s (input generation excluded)')

        clip = {'start': 0, 'end': 15, 'segments': [{'start': .1, 'end': 3, 'text': 'Первая фраза', 'words': [{'start': .1, 'end': .7, 'text': 'Первая'}, {'start': .7, 'end': 3, 'text': 'фраза'}]}, {'start': 8, 'end': 13, 'text': 'Вторая фраза', 'words': [{'start': 8, 'end': 9, 'text': 'Вторая'}, {'start': 9, 'end': 13, 'text': 'фраза'}]}]}
        settings.update(mode='pro', style='karaoke', color='#b7ff7c', caption_size='medium', caption_position='bottom', trim=True)
        video, has_srt, seconds, _ = engine.render(source, folder, 4, clip, media, settings)
        assert has_srt and 10 < seconds < 11
        assert abs(engine.inspect(video)['total'] - seconds) < .2
        assert '00:00:03,600' in video.with_suffix('.srt').read_text()
        assert '\\kf' in video.with_suffix('.ass').read_text()
        (folder / 'bad.mp4').write_text('#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\nsource.mp4\n#EXT-X-ENDLIST\n')
        try:
            engine.inspect(folder / 'bad.mp4')
        except SourceError:
            pass
        else:
            raise AssertionError('Manifest passed local-file inspection')
    print('Observed: no-audio exports, pause cutting, rebased SRT, matching duration and file-only demuxers')


if __name__ == '__main__':
    main()
