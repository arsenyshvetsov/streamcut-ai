"""Run the same processing pipeline from a notebook cell without a public server."""
import json
import sys
import threading

from server import DATA, Settings, create, initialize, lookup, prune, run_job, view


def run(options, report=print):
    initialize()
    prune()
    request = Settings.model_validate(options)
    response = create(request)
    payload = json.loads(response.body)
    if response.status_code != 201:
        raise ValueError(payload['error'])
    job_id = payload['id']
    worker = threading.Thread(target=run_job, args=(lookup(job_id),))
    worker.start()
    last_stage, last_step = '', -1
    while worker.is_alive():
        current = view(lookup(job_id))
        stage = current['stage']
        step = int(current['progress'] * 10)
        if stage != last_stage or step != last_step:
            rate = current['metrics'].get('speed') or 0
            details = f' · {rate / 1e6:.1f} МБ/с' if rate else ''
            report(f'{int(current["progress"] * 100):>3}% · {stage}{details}', flush=True)
            last_stage, last_step = stage, step
        worker.join(timeout=.9)
    finished = view(lookup(job_id))
    if finished['state'] != 'done':
        raise ValueError(finished['error'] or 'Среда прервала обработку.')
    print(f'Готово за {finished["metrics"]["elapsed"]:.1f} сек. · Клипов: {len(finished["results"])}', flush=True)
    for warning in finished['metrics'].get('warnings', []):
        print(warning, flush=True)
    return {'directory': str(DATA / job_id), **finished}


if __name__ == '__main__':
    try:
        result = run(json.load(sys.stdin))
        print('STREAMCUT_RESULT ' + json.dumps(result, ensure_ascii=False), flush=True)
    except ValueError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        sys.exit(1)
