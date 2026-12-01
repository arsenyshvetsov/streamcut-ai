import sys, subprocess as sp, pathlib, tempfile, zipfile, re, math, traceback, shutil, bisect, secrets
sp.check_call([sys.executable,'-m','pip','install','-q','gradio>=6,<7','yt-dlp','faster-whisper'])
if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
    sp.check_call(['apt-get','-qq','update'])
    sp.check_call(['apt-get','-qq','install','-y','ffmpeg'])
print('Компоненты готовы. Запускаем интерфейс...',flush=True)
import gradio as gr
import numpy as np
import yt_dlp
from faster_whisper import WhisperModel
model=None
def stamp(t):
    m=round(max(0,t)*1000)
    return f'{m//3600000:02}:{m//60000%60:02}:{m//1000%60:02},{m%1000:03}'
def run(url,count,duration,consent,quality='720p',mode='По речи',progress=gr.Progress()):
    global model
    stage='Проверка'
    try:
        if not consent: raise ValueError('Подтвердите разрешение.')
        url=url.strip()
        if 'colab.research.google.com' in url or '.gradio.live' in url: raise ValueError('Это ссылка на приложение, а не видео. Вставьте адрес исходного видео.')
        if url not in ('demo','speechdemo') and not url.startswith(('https://','http://')): raise ValueError('Введите ссылку.')
        url=re.sub(r'https://(?:www\.)?youtube\.com/live/([^?&/]+).*',r'https://www.youtube.com/watch?v=\1',url)
        p=pathlib.Path(tempfile.mkdtemp())
        stage='Получение видео'; yield None,None,stage
        def download_progress(d):
            if d.get('status')=='downloading':
                total_bytes=d.get('total_bytes') or d.get('total_bytes_estimate')
                if total_bytes: progress(.25*min(1,d.get('downloaded_bytes',0)/total_bytes),desc='Получение видео')
        if url=='speechdemo':
            if not shutil.which('espeak'):
                sp.check_call(['apt-get','-qq','update'])
                sp.check_call(['apt-get','-qq','install','-y','espeak'])
            sp.run(['espeak','-v','ru','-s','135','-w',str(p/'speech.wav'),'Сегодня мы проверяем автоматическую нарезку видео. Это тест распознавания русской речи. Почему важны субтитры? Они помогают зрителям понимать видео без звука.'],check=True,timeout=60)
            sp.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','testsrc2=size=640x360:rate=24','-i',str(p/'speech.wav'),'-shortest','-c:v','libx264','-preset','ultrafast','-c:a','aac',str(p/'source.mp4')],check=True,capture_output=True,timeout=120)
        elif url=='demo':
            sp.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','testsrc2=size=640x360:rate=24','-f','lavfi','-i','sine=frequency=440:sample_rate=16000','-t','32','-c:v','libx264','-preset','ultrafast','-c:a','aac',str(p/'source.mp4')],check=True,capture_output=True,timeout=120)
        else:
            with yt_dlp.YoutubeDL({'format':'bv*[height<=720]+ba/b[height<=720]/b','outtmpl':str(p/'source.%(ext)s'),'merge_output_format':'mp4','noplaylist':True,'socket_timeout':30,'retries':2,'concurrent_fragment_downloads':4,'progress_hooks':[download_progress],'max_filesize':1000000000,'match_filter':lambda info, *, incomplete=False: 'Нужна завершенная запись до двух часов' if info.get('is_live') or (info.get('duration') or 0)>7200 else None}) as y: y.extract_info(url,download=True)
        src=next((x for x in p.glob('source.*') if x.suffix in ('.mp4','.webm','.mkv','.mov','.avi','.m4v','.ts')),None)
        if not src: raise ValueError('Видео не получено.')
        total=float(sp.check_output(['ffprobe','-v','error','-show_entries','format=duration','-of','default=nw=1:nk=1',str(src)]))
        if not 0<total<=7200: raise ValueError('Видео должно быть до двух часов.')
        duration=min(int(duration),total)
        stage='Загрузка нейросети'; yield None,None,stage
        segs=[]
        warning=''
        try:
            if url!='demo' and mode=='По речи' and model is None: model=WhisperModel('base',device='cpu',compute_type='int8',cpu_threads=2)
            stage='Распознавание речи'; yield None,None,stage
            raw=sp.check_output(['ffmpeg','-v','error','-i',str(src),'-vn','-ac','1','-ar','16000','-f','f32le','pipe:1'],stderr=sp.PIPE,timeout=600)
            audio=np.frombuffer(raw,dtype='<f4').copy()
            if audio.size and url!='demo' and mode=='По речи':
                for a in model.transcribe(audio,beam_size=1,vad_filter=True)[0]:
                    segs.append(a)
                    if len(segs)==1 or len(segs)%10==0: yield None,None,f'Распознавание: {min(100,int(a.end/total*100))}%'
        except Exception as exc:
            warning=' Распознавание не удалось; выполнена обычная нарезка без гарантии субтитров.'
            traceback.print_exc()
        if url=='speechdemo' and not segs: raise ValueError('Тест не пройден: речь не распознана.')
        candidates=[]
        starts=[s.start for s in segs]
        for a in segs:
            start=max(0,min(a.start,total-duration))
            txt=' '.join(s.text for s in segs[bisect.bisect_left(starts,start):bisect.bisect_left(starts,start+duration)])
            candidates.append((len(txt.split())/duration+.4*len(re.findall(r'[!?]|почему|секрет|важно',txt.lower())),start))
        candidates.extend((-1,min(i*duration,total-duration)) for i in range(math.ceil(total/duration)))
        chosen=[]
        for _,start in sorted(candidates,reverse=True):
            if all(abs(start-x)>=duration for x in chosen): chosen.append(start)
            if len(chosen)>=int(count): break
        outputs=[]
        for i,start in enumerate(chosen,1):
            stage=f'Создание ролика {i}/{len(chosen)}'; yield None,None,stage
            out=p/f'clip{i}.mp4'; sub=p/f'clip{i}.srt'; lines=[]
            for a in segs:
                if a.end>start and a.start<start+duration:
                    lines.append(f'{len(lines)+1}\n{stamp(a.start-start)} --> {stamp(min(duration,a.end-start))}\n{a.text.strip()}\n')
            sub.write_text('\n'.join(lines),encoding='utf-8')
            w,h=(540,960) if quality=='540p' else (720,1280)
            vf=f'scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1'
            if lines: vf+=f",subtitles={sub.name}:force_style='FontSize=18,MarginV=45,Outline=2'"
            sp.run(['ffmpeg','-v','error','-y','-ss',str(start),'-i',str(src),'-t',str(duration),'-vf',vf,'-c:v','libx264','-threads','2','-preset','veryfast','-crf','23','-pix_fmt','yuv420p','-c:a','aac','-movflags','+faststart',str(out)],cwd=p,check=True,capture_output=True,timeout=600)
            outputs.append(out)
        archive=p/'StreamCut.zip'
        with zipfile.ZipFile(archive,'w') as z:
            for out in outputs:
                z.write(out,out.name)
                sub=out.with_suffix('.srt')
                if sub.stat().st_size: z.write(sub,sub.name)
        src.unlink(missing_ok=True)
        yield str(outputs[0]),str(archive),f'Готово: {len(outputs)} роликов. Распознано фрагментов речи: {len(segs)}.'+warning
    except Exception as e:
        traceback.print_exc()
        msg=str(e)
        if isinstance(e,sp.CalledProcessError): msg=(e.stderr or b'').decode(errors='replace')[-2000:] or msg
        if 'confirm you' in msg.lower() and 'bot' in msg.lower():
            msg='YouTube требует вход и блокирует сервер Colab. Используйте прямую ссылку на разрешённый видеофайл или другую доступную платформу. Не передавайте пароли и cookies.'
        yield None,None,f'Ошибка на этапе {stage}: {msg}'
CSS = """
.gradio-container {max-width: 1000px !important; margin: auto !important;}
#hero {padding: 24px; border-radius: 20px; background: linear-gradient(120deg,#172554,#312e81); color: white;}
#hero h1,#hero p {color:white;}
#go {min-height: 56px; font-weight: 700;}
"""
with gr.Blocks(title='StreamCut AI Studio') as app:
    gr.Markdown('# StreamCut AI · Studio\nИз длинного видео — в короткие вертикальные ролики.',elem_id='hero')
    with gr.Row():
        with gr.Column():
            url=gr.Textbox(label='Ссылка на исходное видео',placeholder='https://vkvideo.ru/video... или прямая ссылка MP4')
            gr.Markdown('VK Видео, Rutube, Vimeo и другие доступные источники. YouTube может блокировать облачный сервер.')
            with gr.Row():
                count=gr.Slider(1,10,value=3,step=1,label='Количество роликов')
                duration=gr.Slider(15,60,value=30,step=5,label='Длительность, секунд')
            with gr.Row():
                quality=gr.Radio(['540p','720p'],value='720p',label='Разрешение')
                mode=gr.Radio(['По речи','Быстрая нарезка'],value='По речи',label='Режим обработки')
            consent=gr.Checkbox(label='У меня есть разрешение на обработку')
            btn=gr.Button('Создать ролики',variant='primary',elem_id='go')
        with gr.Column():
            status=gr.Textbox(label='Ход работы и ошибки',lines=5,interactive=False)
            video=gr.Video(label='Предпросмотр')
            archive=gr.File(label='Скачать все ролики и субтитры')
    btn.click(run,[url,count,duration,consent,quality,mode],[video,archive,status],show_progress='minimal')
    with gr.Accordion('Диагностика',open=False):
        demo=gr.Button('Проверить нарезку')
        speech=gr.Button('Проверить речь и субтитры')
    def test():
        yield from run('demo',1,15,True)
    def speech_test():
        yield from run('speechdemo',1,30,True)
    demo.click(test,[],[video,archive,status])
    speech.click(speech_test,[],[video,archive,status])
# Public sharing is protected by a per-session password printed in Colab.
password=secrets.token_urlsafe(12)
print('Логин: studio | Пароль: '+password,flush=True)
app.queue(default_concurrency_limit=1).launch(share=True,debug=True,show_error=True,auth=('studio',password),css=CSS)
