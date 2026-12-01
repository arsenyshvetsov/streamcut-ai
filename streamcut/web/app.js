'use strict';

const $ = id => document.getElementById(id);
const form = $('form');
const dialog = $('login');
const onRun = ['queued', 'running'];
let selected = '';
let pollTimer;
let accountReady = false;

function el(type, options = {}) {
  const node = document.createElement(type);
  for (const [key, value] of Object.entries(options)) node[key] = value;
  return node;
}

function message(id, text = '') {
  $(id).textContent = text;
  $(id).hidden = !text;
}

function themeName() {
  try { return localStorage.getItem('streamcut-theme') || 'dark'; }
  catch { return 'dark'; }
}

function theme(name) {
  document.documentElement.dataset.theme = name;
  $('theme').setAttribute('aria-label', name === 'dark' ? 'Включить светлую тему' : 'Включить тёмную тему');
  $('theme').querySelector('use').setAttribute('href', name === 'dark' ? '#sun' : '#moon');
  document.querySelector('meta[name="theme-color"]').content = name === 'dark' ? '#101114' : '#f4f5f2';
  try { localStorage.setItem('streamcut-theme', name); } catch { /* The studio works without local storage. */ }
}

theme(themeName());
$('theme').addEventListener('click', () => theme(themeName() === 'dark' ? 'light' : 'dark'));

async function api(path, body) {
  const response = await fetch('/api/' + path, body === undefined ? {cache: 'no-store'} : {
    method: 'POST', headers: {'Content-Type': 'application/json', 'X-StreamCut': 'studio'}, body: JSON.stringify(body),
  });
  if (response.status === 401 && path !== 'login') {
    accountReady = false;
    if (!dialog.open) dialog.showModal();
  }
  let data;
  try { data = await response.json(); } catch { throw new Error('Среда недоступна. Проверьте подключение и повторите попытку.'); }
  if (!response.ok) throw new Error(data.error || 'Проверьте параметры и повторите попытку.');
  return data;
}

function fileURL(job, file, download = false) {
  return `/api/jobs/${encodeURIComponent(job.id)}/files/${encodeURIComponent(file)}${download ? '?download=true' : ''}`;
}

function minuteCount(value) {
  const seconds = Math.max(0, Math.round(value));
  return Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0');
}

function clipCard(job, clip) {
  const card = el('article', {className: 'clip'});
  const video = el('video', {controls: true, playsInline: true, preload: 'none', src: fileURL(job, clip.file)});
  if (clip.has_poster) video.poster = fileURL(job, clip.file.replace(/\.mp4$/, '.jpg'));
  video.setAttribute('aria-label', 'Предпросмотр клипа ' + clip.index);
  video.addEventListener('play', () => {
    for (const other of $('results').querySelectorAll('video')) if (other !== video) other.pause();
  });
  const content = el('div', {className: 'clip-details'});
  content.append(el('small', {textContent: `${minuteCount(clip.start)}–${minuteCount(clip.end)} · ${Math.round(clip.duration)} сек.`}));
  content.append(el('h3', {textContent: clip.title}));
  if (clip.score !== null) {
    const score = el('p');
    score.append(el('span', {className: 'score', textContent: `${clip.score}/100`}), ' · оценка отрезка');
    content.append(score);
  }
  const links = el('div', {className: 'clip-links'});
  links.append(el('a', {textContent: 'Скачать MP4', href: fileURL(job, clip.file, true), download: clip.file}));
  if (clip.has_srt) {
    const srt = clip.file.replace(/\.mp4$/, '.srt');
    links.append(el('a', {textContent: 'SRT', href: fileURL(job, srt, true), download: srt}));
  }
  content.append(links);
  const details = el('details');
  details.append(el('summary', {textContent: 'Почему выбран и как опубликовать'}));
  const copyText = [clip.title, clip.description, clip.hashtags.join(' ')].filter(Boolean).join('\n\n');
  for (const value of [clip.reasons.join(', '), clip.framing, clip.description, clip.hashtags.join(' '), clip.hooks.length ? `Вступление: ${clip.hooks.join(' / ')}` : '', clip.tip]) {
    if (value) details.append(el('p', {textContent: value}));
  }
  if (clip.description) {
    const copy = el('button', {className: 'copy', type: 'button', textContent: 'Копировать подпись'});
    copy.addEventListener('click', async () => {
      try { await navigator.clipboard.writeText(copyText); copy.textContent = 'Скопировано'; }
      catch { copy.textContent = 'Выделите текст карточки'; }
    });
    details.append(copy);
  }
  content.append(details);
  card.append(video, content);
  return card;
}

function show(job) {
  $('empty').hidden = Boolean(job);
  $('progress-area').hidden = !job || !onRun.includes(job.state);
  $('result-footer').hidden = !job || job.state !== 'done';
  $('status-pill').hidden = !job;
  message('job-error', job?.error || '');
  if (!job) {
    $('results').replaceChildren();
    return;
  }
  $('activity-subtitle').textContent = job.platform;
  const states = {queued: 'В очереди', running: 'В работе', done: 'Готово', error: 'Ошибка'};
  $('status-pill').textContent = states[job.state];
  if (onRun.includes(job.state)) {
    $('stage').textContent = job.stage;
    $('progress').value = Math.round(job.progress * 100);
    $('progress-num').textContent = `${$('progress').value}%`;
    const {speed, eta, received} = job.metrics;
    const info = [];
    if (speed > 0) info.push(`${(speed / 1e6).toFixed(1)} МБ/с`);
    if (received > 0) info.push(`${(received / 1e6).toFixed(1)} МБ получено`);
    if (eta > 0) info.push(`ещё ≈ ${minuteCount(eta)}`);
    $('progress-detail').textContent = info.join(' · ') || (job.stage === 'Распознаём речь' ? 'При первом запуске загрузится модель Whisper.' : '');
  }
  if (job.state === 'done') {
    $('archive').href = fileURL(job, 'StreamCut.zip', true);
    $('job-summary').textContent = [`${job.results.length} клип(а) · ${job.metrics.elapsed} сек.`, ...job.metrics.warnings || []].join(' ');
    if ($('results').dataset.job !== job.id) {
      $('results').replaceChildren(...job.results.map(clip => clipCard(job, clip)));
      $('results').dataset.job = job.id;
    }
  } else {
    $('results').replaceChildren();
    delete $('results').dataset.job;
  }
}

async function history(openLatest = false) {
  const jobs = await api('jobs');
  const historyList = el('div', {className: 'history-list'});
  if (!jobs.length) historyList.append(el('p', {className: 'history-empty', textContent: 'История пока пуста.'}));
  for (const job of jobs) {
    const row = el('button', {type: 'button', className: 'history-row'});
    const date = new Intl.DateTimeFormat('ru', {day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'}).format(new Date(job.created * 1000));
    row.append(el('span', {textContent: `${job.platform} · ${job.stage}`}), el('span', {textContent: date}));
    row.addEventListener('click', () => {
      openJob(job.id);
      $('activity-title').scrollIntoView({block: 'start'});
    });
    historyList.append(row);
  }
  $('history-rows').replaceChildren(historyList);
  if (openLatest && jobs.length) openJob(jobs[0].id);
}

async function openJob(id) {
  clearTimeout(pollTimer);
  selected = id;
  try {
    const job = await api(`jobs/${id}`);
    if (selected !== id) return;
    show(job);
    if (onRun.includes(job.state)) pollTimer = setTimeout(() => openJob(id), 950);
    else history().catch(() => {});
  } catch (error) {
    if (selected !== id) return;
    message('job-error', error.message);
    if (accountReady) pollTimer = setTimeout(() => openJob(id), 4000);
  }
}

function options() {
  const data = Object.fromEntries(new FormData(form));
  return {...data, count: Number(data.count), duration: Number(data.duration), quality: Number(data.quality), consent: Boolean(data.consent), trim: Boolean(data.trim)};
}

async function create(payload) {
  message('form-error');
  $('submit').disabled = true;
  $('demo').disabled = true;
  try {
    const {id} = await api('jobs', payload);
    openJob(id);
    if (window.matchMedia('(max-width:600px)').matches) $('activity-title').scrollIntoView({block: 'start'});
  } catch (error) {
    message('form-error', error.message);
  } finally {
    $('submit').disabled = false;
    $('demo').disabled = false;
  }
}

form.addEventListener('submit', event => { event.preventDefault(); create(options()); });
$('demo').addEventListener('click', () => {
  const config = options();
  create({...config, demo: config.mode === 'pro' ? 'speech' : 'video', count: 2, duration: 18});
});
$('paste').addEventListener('click', async () => {
  try { $('source').value = (await navigator.clipboard.readText()).trim(); }
  catch { $('source').focus(); message('form-error', 'Нажмите и удерживайте поле, затем выберите «Вставить».'); }
});
dialog.addEventListener('cancel', event => event.preventDefault());
$('login-form').addEventListener('submit', async event => {
  event.preventDefault();
  message('login-error');
  try {
    await api('login', {password: $('password').value});
    $('password').value = '';
    accountReady = true;
    dialog.close();
    await history(true);
  } catch (error) { message('login-error', error.message); }
});

history(true).then(() => { accountReady = true; }).catch(error => {
  if (!dialog.open) message('form-error', error.message);
});
