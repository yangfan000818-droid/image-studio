import asyncio
import fcntl
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

ROOT = Path(__file__).resolve().parent
DEFAULT_MODEL = 'z-image-turbo'
MODEL = dict(name='Z-Image-Turbo', precision='BF16', quantization=None, steps=9, cli='mflux-generate-z-image-turbo')
OUTPUT = Path.home() / 'Pictures/Z-Image'
OMLX = Path.home() / '.omlx'
ID_PATTERN = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{8}')
PORT = 7860


class Prompt(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, strict=True)
    model: Literal['z-image-turbo'] = DEFAULT_MODEL
    prompt: str = Field(min_length=1, max_length=3000)


class Settings(Prompt):
    width: int = Field(default=768, ge=512, le=1536, multiple_of=16)
    height: int = Field(default=1024, ge=512, le=1536, multiple_of=16)
    steps: int = Field(default=MODEL['steps'], ge=1, le=20)
    seed: int | None = Field(default=None, ge=0, le=4294967295)


class Rewrite(Prompt):
    # Older tabs send an explicit mode when clicking AI optimization.
    mode: Literal['describe', 'auto'] = 'auto'


class ClearHistory(BaseModel):
    ids: list[str] = Field(min_length=1)


def omlx_client(timeout):
    config = json.loads((OMLX / 'settings.json').read_text())
    headers = {'Authorization': 'Bearer ' + config['auth']['api_key']}
    return httpx.AsyncClient(base_url='http://127.0.0.1:8000', headers=headers,
                             trust_env=False, timeout=timeout)


async def acquire_render_lock(lock):
    # Wait for active, loading and resident models, including pre-existing sessions.
    try:
        async with omlx_client(timeout=2) as client:
            status = await omlx_status(client)
            if not idle_pool(status) or status['models_loaded'] or status['model_memory_used']:
                return False
    except httpx.ConnectError:
        # Offline rendering still takes the lock in case oMLX starts later.
        pass
    except (httpx.HTTPError, OSError, ValueError, KeyError):
        return False
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def save_image(folder, job):
    with Image.open(folder / 'image.png') as image:
        if image.size != (job['width'], job['height']):
            raise ValueError('Unexpected image dimensions')
        image.thumbnail((320, 320))
        image.convert('RGB').save(folder / 'thumb.jpg', quality=90)
    record = {**job, 'state': 'done', 'step': job['steps']}
    (folder / 'params.json').write_text(json.dumps(record, ensure_ascii=False, indent=2))
    folder.rename(OUTPUT / job['id'])
    job.update(record)


async def render(job, folder, lock):
    model_id = job['model']
    cli = Path(sys.executable).parent / MODEL['cli']
    weights = ROOT / 'models' / f"{model_id}-mflux-{MODEL['precision'].lower()}"
    args = [str(cli), '--model', str(weights), '--base-model', model_id,
            '--low-ram', '--no-exif', '--prompt', '-', '--output', str(folder / 'image.png')]
    for name in ('seed', 'width', 'height', 'steps'):
        args.extend(['--' + name, str(job[name])])
    env = dict(os.environ, HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1',
               HF_HUB_DISABLE_TELEMETRY='1', PYTHONUNBUFFERED='1', PYTHONUTF8='1')
    start = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, env=env, cwd=ROOT, pass_fds=(lock.fileno(),))
    tail = ''
    try:
        proc.stdin.write(job['prompt'].encode())
        await proc.stdin.drain()
        proc.stdin.close()
        while chunk := await proc.stdout.read(2048):
            tail = (tail + chunk.decode(errors='replace'))[-4096:]
            steps = re.findall(r'(\d+)/' + str(job['steps']) + r'\s*\[', tail)
            if steps:
                job['step'] = int(steps[-1])
                job['state'] = 'generating' if job['step'] < job['steps'] else 'saving'
        if await proc.wait() or not (folder / 'image.png').is_file():
            logging.error('MFLUX exited %s: %s', proc.returncode, tail[-1200:])
            raise RuntimeError('MFLUX failed')
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=12)
            except TimeoutError:
                proc.kill()
                await proc.wait()
    job['seconds'] = round(time.monotonic() - start, 2)
    memory = re.search(r'Peak MLX memory: ([\d.]+) GB', tail)
    job['peak_gb'] = float(memory[1]) if memory else None


async def generate(job):
    try:
        with tempfile.TemporaryDirectory(dir=OUTPUT, prefix='.generating-') as folder:
            with (OMLX / 'render.lock').open('a+') as lock:
                while not await acquire_render_lock(lock):
                    job['state'] = 'waiting'
                    await asyncio.sleep(2)
                job['state'] = 'loading'
                await render(job, Path(folder), lock)
            save_image(Path(folder), job)
    except asyncio.CancelledError:
        job['state'] = 'cancelled'
        raise
    except Exception:
        logging.exception('Image generation failed')
        job.update(state='error', message='生成失败，请查看运行日志或降低分辨率后重试。')


@asynccontextmanager
async def lifespan(app):
    OUTPUT.mkdir(exist_ok=True, parents=True)
    app.state.worker = None
    app.state.optimizing = False
    app.state.clearing = False
    app.state.history_revision = 0
    app.state.job = None
    yield
    worker = app.state.worker
    if worker and not worker.done():
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'])


@app.middleware('http')
async def local_only(request: Request, call_next):
    origin = request.headers.get('origin')
    if origin and origin not in (f'http://127.0.0.1:{PORT}', f'http://localhost:{PORT}'):
        return PlainTextResponse('Local requests only', status_code=403)
    response = await call_next(request)
    response.headers['Cross-Origin-Resource-Policy'] = 'same-origin'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    if request.url.path.startswith('/api'):
        response.headers['Cache-Control'] = 'no-store'
    return response


@app.get('/api/status')
async def status():
    return {'model': MODEL['name'], 'precision': MODEL['precision'], 'quantization': MODEL['quantization'],
            'job': app.state.job,
            'default_model': DEFAULT_MODEL, 'history_revision': app.state.history_revision,
            'models': {DEFAULT_MODEL: MODEL}, 'optimizing': app.state.optimizing}


def require_idle():
    if app.state.clearing:
        raise HTTPException(409, '正在清除历史')
    if app.state.optimizing:
        raise HTTPException(409, '正在优化提示词')
    if app.state.worker and not app.state.worker.done():
        raise HTTPException(409, '已有生成任务正在运行')


REWRITE_INSTRUCTION = (
    '为 Z-Image-Turbo 写一段流畅的中文画面描述。直接从具体的人物、物体或场景写起。'
    '结合原文补充动作、环境、构图、光影和配色。只保留用户明确指定的画风或媒介，'
    '原文没有指定风格时，只描写可见内容。避免套话和独立的风格开场白。'
    '忠实保留主体、年龄、数量、位置、时间和色彩。画面中的文字逐字保留。'
    '不要增加人物、作者、作品名或相互矛盾的描述。只输出最终提示词，不加解释、标题或 Markdown。'
)


async def omlx_status(client):
    response = await client.get('/api/status')
    return response.raise_for_status().json()


def idle_pool(status):
    return all(status.get(key) == 0 for key in ('active_requests', 'waiting_requests', 'models_loading'))


async def rewrite_prompt(settings):
    async with omlx_client(timeout=120) as client:
        before = await omlx_status(client)
        model = before['default_model']
        response = await client.post('/v1/chat/completions', json={
            'model': model, 'temperature': 0.3, 'max_tokens': 384, 'stream': False,
            'chat_template_kwargs': {'enable_thinking': False},
            'messages': [{'role': 'system', 'content': REWRITE_INSTRUCTION},
                         {'role': 'user', 'content': settings.prompt}],
        })
        choice = response.raise_for_status().json()['choices'][0]
        # A previous client may have left the default model resident but idle.
        # Skip manual unload if another request was running or arrived during the rewrite.
        if idle_pool(before) and before['loaded_models'] in ([], [model]):
            try:
                after = await omlx_status(client)
                if (idle_pool(after) and after['default_model'] == model
                        and after['loaded_models'] == [model]
                        and after['total_requests'] == before['total_requests'] + 1):
                    unload = await client.post('/v1/models/' + quote(model, safe='') + '/unload',
                                               json={}, timeout=10)
                    unload.raise_for_status()
            except (httpx.HTTPError, KeyError, ValueError):
                logging.info('Leaving model release to the oMLX idle timer')
    prompt = (choice['message']['content'] or '').strip()
    if not prompt or len(prompt) > 3000 or choice.get('finish_reason') == 'length':
        raise HTTPException(502, '提示词输出不完整，请精简描述后重试。')
    return prompt


@app.post('/api/optimize')
async def optimize(settings: Rewrite):
    require_idle()
    app.state.optimizing = True
    try:
        return {'prompt': await rewrite_prompt(settings)}
    except (OSError, httpx.HTTPError, KeyError, ValueError, IndexError, TypeError, AttributeError):
        raise HTTPException(503, '本地 oMLX 暂时无法优化提示词，可以直接生成或稍后重试。') from None
    finally:
        app.state.optimizing = False


@app.post('/api/generate', status_code=202)
async def start(settings: Settings):
    require_idle()
    if settings.width * settings.height > 1024 * 1536:
        raise HTTPException(422, '图片面积超过 1024 × 1536 像素')
    if settings.seed is None:
        settings.seed = secrets.randbits(32)
    image_id = time.strftime('%Y%m%d-%H%M%S-') + secrets.token_hex(4)
    job = dict(id=image_id, state='queued', step=0, created=int(time.time()), **settings.model_dump())
    app.state.job = job
    app.state.worker = asyncio.create_task(generate(job))
    return job


@app.post('/api/cancel/{image_id}')
async def cancel(image_id: str):
    job = app.state.job
    worker = app.state.worker
    if not job or job['id'] != image_id or worker.done():
        raise HTTPException(409, '该任务已结束')
    if not worker.cancelling():
        job['state'] = 'stopping'
        worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    if worker.cancelled():
        job['state'] = 'cancelled'
    return job


@app.get('/api/history')
def history():
    records = []
    for folder in sorted(OUTPUT.iterdir(), reverse=True):
        if folder.is_symlink() or not ID_PATTERN.fullmatch(folder.name):
            continue
        image = folder / 'image.png'
        params = folder / 'params.json'
        if not image.is_file() or image.is_symlink() or params.is_symlink():
            continue
        try:
            record = json.loads(params.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get('id') == folder.name:
            records.append(record)
    return records


def trash_history(ids):
    available = {record['id'] for record in history()}
    requested = set(ids)
    if len(requested) != len(ids) or not requested.issubset(available):
        raise HTTPException(409, '历史记录已更新，请核对后再删除。')
    folders = [OUTPUT / image_id for image_id in ids]
    allowed = {'image.png', 'thumb.jpg', 'params.json', '.DS_Store'}
    for folder in folders:
        if any(item.name not in allowed or item.is_symlink() or not item.is_file()
               for item in folder.iterdir()):
            raise HTTPException(409, f'{folder.name} 中有其他文件，请先检查该目录。')
    for start in range(0, len(folders), 100):
        subprocess.run(['/usr/bin/trash', *folders[start:start + 100]], check=True, timeout=60)
    if any(folder.exists() for folder in folders):
        raise OSError('Some history folders could not be moved to Trash')


@app.post('/api/history/clear')
async def clear_history(request: ClearHistory):
    require_idle()
    app.state.clearing = True
    try:
        await asyncio.to_thread(trash_history, request.ids)
        return {'cleared': len(request.ids)}
    except (OSError, subprocess.SubprocessError):
        raise HTTPException(500, '部分记录未能移到废纸篓，请检查剩余记录后重试。') from None
    finally:
        job = app.state.job
        if job and not (OUTPUT / job['id']).exists():
            app.state.job = None
        app.state.history_revision += 1
        app.state.clearing = False


@app.get('/images/{image_id}/{filename}')
def image_file(image_id: str, filename: str):
    if not ID_PATTERN.fullmatch(image_id) or filename not in ('image.png', 'thumb.jpg'):
        raise HTTPException(404)
    path = OUTPUT / image_id / filename
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path)


app.mount('/', StaticFiles(directory=ROOT / 'web', html=True))

if __name__ == '__main__':
    uvicorn.run(app, host='127.0.0.1', port=PORT, access_log=False)
