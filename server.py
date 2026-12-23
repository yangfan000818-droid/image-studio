import asyncio
import base64
import fcntl
import io
import json
import logging
import os
import re
import secrets
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import warnings
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from script.render_admission import DRAFT_ID, PROTOCOL

ROOT = Path(__file__).resolve().parent
DEFAULT_MODEL = 'z-image-turbo'
MODEL = dict(name='Z-Image-Turbo', precision='BF16', quantization=None, steps=9, cli='mflux-generate-z-image-turbo')
OUTPUT = Path.home() / 'Pictures/Z-Image'
OMLX = Path.home() / '.omlx'
ID_PATTERN = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{8}')
PORT = 7860
MAX_SOURCE_BYTES = 12 * 1024 * 1024
MAX_SOURCE_PIXELS = 16_777_216
MAX_REQUEST_BYTES = 18 * 1024 * 1024
MODEL_WAIT_SECONDS = 360
HANDOFF_TTL = 10
TTL_WRITE_TIMEOUT = 5
CLIENT_ID_PATTERN = re.compile(r'[0-9a-fA-F-]{16,64}')
CLIENT_CANCEL_TTL = 30
MAX_PENDING_CANCELLATIONS = 256
TERMINAL_JOB_TTL = 600
MAX_TERMINAL_JOBS = 256


class Prompt(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, strict=True)
    model: Literal['z-image-turbo'] = DEFAULT_MODEL
    prompt: str = Field(min_length=1, max_length=3000)


class Settings(Prompt):
    width: int = Field(default=768, ge=512, le=1536, multiple_of=16)
    height: int = Field(default=1024, ge=512, le=1536, multiple_of=16)
    steps: int = Field(default=MODEL['steps'], ge=1, le=20)
    seed: int | None = Field(default=None, ge=0, le=4294967295)
    image_data: str | None = Field(default=None, max_length=16_777_280)
    image_strength: float = Field(default=0.75, ge=0, le=1)
    client_id: str | None = Field(default=None, min_length=16, max_length=64,
                                  pattern=r'^[0-9a-fA-F-]+$')


class ClearHistory(BaseModel):
    ids: list[str] = Field(min_length=1)


def omlx_client(timeout):
    config = json.loads((OMLX / 'settings.json').read_text())
    headers = {'Authorization': 'Bearer ' + config['auth']['api_key']}
    return httpx.AsyncClient(base_url='http://127.0.0.1:8000', headers=headers,
                             trust_env=False, timeout=timeout)


def render_lock_file(name='render.lock'):
    path = OMLX / name
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise OSError('Model lock is not a regular file')
    return os.fdopen(descriptor, 'a+')


def check_splash_config(model_id):
    settings = json.loads((OMLX / 'settings.json').read_text())
    guard = OMLX / 'bin/splash-guard'
    if (settings['model']['single_model_mode'] is not True
            or settings['integrations']['splash_path'] != str(guard)
            or not guard.is_file() or not os.access(guard, os.X_OK)):
        raise RuntimeError('oMLX single-model Splash guard is unavailable')
    models = json.loads((OMLX / 'model_settings.json').read_text())['models']
    model = models[model_id]
    draft = model['dflash_draft_model']
    if (not re.fullmatch(r'Qwen4-[\w.-]+', model_id, re.I)
            or model['external_engine'] != 'splash' or draft != DRAFT_ID):
        raise RuntimeError('oMLX model is outside the guarded Splash path')
    return draft


class AdmissionUnavailable(RuntimeError):
    pass


async def guarded_pool_status(client):
    response = await client.get('/v1/models/status')
    pool = response.raise_for_status().json()
    if type(pool.get('render_admission')) is not int or pool['render_admission'] != PROTOCOL:
        raise AdmissionUnavailable('oMLX render admission is inactive')
    return pool


async def guarded_pool_empty(client, status):
    # The reader lock belongs to the Splash server. Its native child may
    # briefly outlive the server after a crash, so check that process too.
    model_id = status['default_model']
    draft = check_splash_config(model_id)
    pool = await guarded_pool_status(client)
    entries = pool['models']
    if (not isinstance(entries, list) or len(entries) != 2
            or type(pool['model_count']) is not int or type(status['models_discovered']) is not int
            or pool['model_count'] != len(entries) or status['models_discovered'] != len(entries)
            or {entry['id'] for entry in entries} != {model_id, draft}
            or any(entry['is_helper'] is not (entry['id'] == draft) for entry in entries)):
        raise RuntimeError('Unexpected oMLX model or helper outside the guarded pair')
    if any(entry['loaded'] is not False or entry['is_loading'] is not False for entry in entries):
        return False
    if any(type(pool[key]) is not int or pool[key] != 0 for key in ('loaded_count', 'current_model_memory')):
        raise RuntimeError('Inconsistent oMLX pool memory')
    native = await asyncio.to_thread(subprocess.run, ['/usr/bin/pgrep', '-x', 'splash'],
                                     stdout=subprocess.DEVNULL, timeout=2)
    if native.returncode not in (0, 1):
        raise RuntimeError('Cannot verify Splash process exit')
    return native.returncode == 1


async def model_settings(client, model_id):
    response = await client.get('/admin/api/models')
    entries = response.raise_for_status().json()['models']
    for entry in entries:
        if entry['id'] == model_id:
            return entry['settings']
    raise RuntimeError('oMLX model settings unavailable')


async def set_idle_ttl(client, model_id, seconds):
    # Updating only TTL lets oMLX check its active leases under its own lock.
    # Manual unload can abort a request admitted between our two status calls.
    response = await client.put(f'/admin/api/models/{model_id}/settings',
                                json={'ttl_seconds': seconds}, timeout=TTL_WRITE_TIMEOUT)
    result = response.raise_for_status().json()
    if (result['success'] is not True or result['model_id'] != model_id
            or type(result['settings']['ttl_seconds']) is not int
            or result['settings']['ttl_seconds'] != seconds):
        raise RuntimeError('oMLX did not confirm the idle timeout')


async def restore_idle_ttl(client, *, write_uncertain=False):
    pending = OMLX / 'render-ttl.json'
    if not pending.exists():
        return
    record = json.loads(pending.read_text())
    model_id, seconds = record['model'], record['ttl_seconds']
    if (not re.fullmatch(r'Qwen4-[\w.-]+', model_id, re.I)
            or type(seconds) is not int or seconds <= HANDOFF_TTL):
        raise RuntimeError('Invalid pending oMLX idle timeout')
    deadline = time.monotonic() + TTL_WRITE_TIMEOUT
    for attempt in range(3):
        try:
            current = await model_settings(client, model_id)
            # A timed-out PUT can take effect after the first recovery GET.
            # Recheck on this attempt and keep the journal for the next one
            # if we never observed the change after an ambiguous write.
            while current['ttl_seconds'] == seconds and time.monotonic() < deadline:
                await asyncio.sleep(0.5)
                current = await model_settings(client, model_id)
            if write_uncertain and current['ttl_seconds'] == seconds:
                return
            # Respect a different value saved by the user while we were waiting.
            if current['ttl_seconds'] == HANDOFF_TTL:
                await set_idle_ttl(client, model_id, seconds)
            break
        except httpx.TransportError:
            if attempt == 2:
                raise
            await asyncio.sleep(0.5)
    pending.unlink()


async def shorten_idle_ttl(client, model_id):
    draft = check_splash_config(model_id)
    settings = await model_settings(client, model_id)
    seconds = settings.get('ttl_seconds')
    if settings['external_engine'] != 'splash' or settings['dflash_draft_model'] != draft:
        raise RuntimeError('Unexpected live oMLX model settings')
    if settings['is_pinned'] is not False or type(seconds) is not int or seconds <= HANDOFF_TTL:
        return
    # The settings API persists changes. Publish recovery data before the PUT.
    with tempfile.NamedTemporaryFile(mode='w', dir=OMLX) as record:
        json.dump({'model': model_id, 'ttl_seconds': seconds}, record)
        record.flush()
        os.fsync(record.fileno())
        os.link(record.name, OMLX / 'render-ttl.json')
    await set_idle_ttl(client, model_id, HANDOFF_TTL)


async def finish_ttl_change(operation):
    # A cancelled HTTP write may otherwise land after its compensating write.
    _, cancelled = await await_task_with_cancel(asyncio.create_task(operation))
    if cancelled:
        raise asyncio.CancelledError


@asynccontextmanager
async def handoff_client(job=None):
    # A second server can run startup recovery before it tries to bind 7860.
    # Keep ownership of the journal even while Splash holds the render lock.
    with render_lock_file('render-ttl.lock') as guard:
        while True:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if job is None:
                    raise
                job['state'] = 'waiting_model'
                await asyncio.sleep(0.1)
        async with omlx_client(timeout=3) as client:
            yield client


async def acquire_render_lock(lock, job):
    async with asyncio.timeout(MODEL_WAIT_SECONDS), handoff_client(job) as client:
        await finish_ttl_change(restore_idle_ttl(client))
        await guarded_pool_status(client)
        requested = False
        write_uncertain = False
        try:
            while True:
                status = await omlx_status(client)
                loaded = loaded_model_ids(status)
                idle = idle_pool(status)
                if idle and not requested and loaded == [status['default_model']]:
                    job['state'] = 'waiting_model'
                    requested = True
                    write_uncertain = True
                    await finish_ttl_change(shorten_idle_ttl(client, loaded[0]))
                    write_uncertain = False
                if idle and not loaded and await try_render_lock(client, lock):
                    return
                job['state'] = 'waiting_model'
                await asyncio.sleep(0.5)
        finally:
            if requested:
                await finish_ttl_change(restore_idle_ttl(client, write_uncertain=write_uncertain))


async def try_render_lock(client, lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    status = await omlx_status(client)
    loaded = loaded_model_ids(status)
    if idle_pool(status) and not loaded and await guarded_pool_empty(client, status):
        return True
    # Let a concurrent Splash start finish before polling again.
    fcntl.flock(lock, fcntl.LOCK_UN)
    return False


def loaded_model_ids(status):
    loaded = status.get('loaded_models')
    if not isinstance(loaded, list) or any(not isinstance(item, str) for item in loaded):
        raise RuntimeError('oMLX model residency status is unavailable')
    model_count = status.get('models_loaded')
    memory_used = status.get('model_memory_used')
    if not isinstance(model_count, int) or isinstance(model_count, bool) or model_count < 0:
        raise RuntimeError('oMLX model count is unavailable')
    if not isinstance(memory_used, int) or isinstance(memory_used, bool) or memory_used < 0:
        raise RuntimeError('oMLX memory status is unavailable')
    if len(set(loaded)) != len(loaded):
        raise RuntimeError('oMLX model residency status contains duplicate models')
    if len(loaded) != model_count or bool(loaded) != (memory_used > 0):
        raise RuntimeError('oMLX model residency status is inconsistent')
    return loaded


def decode_source_image(data_url, folder):
    match = re.fullmatch(r'data:image/(?:png|jpeg|webp);base64,([A-Za-z0-9+/]+={0,2})', data_url)
    if not match:
        raise ValueError('源图必须是 PNG、JPEG 或 WebP data URL')
    declared_format = {'png': 'PNG', 'jpeg': 'JPEG', 'webp': 'WEBP'}[data_url[11:data_url.index(';')]]
    try:
        raw = base64.b64decode(match[1], validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ValueError('源图编码无效') from exc
    if not raw or len(raw) > MAX_SOURCE_BYTES:
        raise ValueError('源图文件超过 12 MiB 或为空')
    width, height = header_dimensions(raw, declared_format)
    if width < 1 or height < 1 or width * height > MAX_SOURCE_PIXELS:
        raise ValueError('源图像素数超过 16,777,216')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw), formats=(declared_format,)) as source:
                if source.format != declared_format:
                    raise ValueError('源图格式不受支持')
                initial_width, initial_height = source.size
                if initial_width < 1 or initial_height < 1 or initial_width * initial_height > MAX_SOURCE_PIXELS:
                    raise ValueError('源图像素数超过 16,777,216')
                source = ImageOps.exif_transpose(source)
                width, height = source.size
                if width < 1 or height < 1 or width * height > MAX_SOURCE_PIXELS:
                    raise ValueError('源图像素数超过 16,777,216')
                source.load()
                has_alpha = source.mode in ('RGBA', 'LA') or 'transparency' in source.info
                source.convert('RGBA' if has_alpha else 'RGB').save(folder / 'source.png', format='PNG')
    except (OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError('无法安全解码源图') from exc
    return width, height


def header_dimensions(raw, declared_format):
    if declared_format == 'PNG':
        if raw[:8] != b'\x89PNG\r\n\x1a\n' or raw[12:16] != b'IHDR' or len(raw) < 24:
            raise ValueError('源图尺寸无法安全解析')
        return struct.unpack('>II', raw[16:24])
    if declared_format == 'WEBP':
        if raw[:4] != b'RIFF' or raw[8:12] != b'WEBP' or len(raw) < 30:
            raise ValueError('源图尺寸无法安全解析')
        riff_size = struct.unpack('<I', raw[4:8])[0] + 8
        if riff_size > len(raw):
            raise ValueError('源图尺寸无法安全解析')
        offset = 12
        while offset + 8 <= riff_size:
            chunk = raw[offset:offset + 4]
            size = struct.unpack('<I', raw[offset + 4:offset + 8])[0]
            data = offset + 8
            end = data + size
            if end > riff_size:
                raise ValueError('源图尺寸无法安全解析')
            if chunk == b'VP8 ' and size >= 10 and raw[data + 3:data + 6] == b'\x9d\x01\x2a':
                width, height = struct.unpack('<HH', raw[data + 6:data + 10])
                return width & 0x3fff, height & 0x3fff
            if chunk == b'VP8X' and size >= 10:
                return (int.from_bytes(raw[data + 4:data + 7] + b'\0', 'little') + 1,
                        int.from_bytes(raw[data + 7:data + 10] + b'\0', 'little') + 1)
            if chunk == b'VP8L' and size >= 5 and raw[data] == 0x2f:
                bits = int.from_bytes(raw[data + 1:data + 5], 'little')
                return (bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1
            offset = end + (size & 1)
        raise ValueError('源图尺寸无法安全解析')
    if raw[:2] != b'\xff\xd8':
        raise ValueError('源图尺寸无法安全解析')
    sof_markers = (set(range(0xc0, 0xc4)) | set(range(0xc5, 0xc8)) |
                   set(range(0xc9, 0xcc)) | set(range(0xcd, 0xd0)))
    offset = 2
    while offset + 3 < len(raw):
        if raw[offset] != 0xff:
            offset += 1
            continue
        while offset < len(raw) and raw[offset] == 0xff:
            offset += 1
        if offset >= len(raw):
            break
        marker = raw[offset]
        offset += 1
        if marker in (0xd8, 0xd9):
            continue
        if offset + 2 > len(raw):
            break
        length = struct.unpack('>H', raw[offset:offset + 2])[0]
        if length < 2 or offset + length > len(raw):
            break
        if marker in sof_markers and length >= 7:
            height, width = struct.unpack('>HH', raw[offset + 3:offset + 7])
            return width, height
        if marker == 0xda:
            break
        offset += length
    raise ValueError('源图尺寸无法安全解析')


def save_image(folder, job):
    with Image.open(folder / 'image.png') as image:
        if image.size != (job['width'], job['height']):
            raise ValueError('Unexpected image dimensions')
        image.thumbnail((320, 320))
        image.convert('RGB').save(folder / 'thumb.jpg', quality=90)
    (folder / 'source.png').unlink(missing_ok=True)
    record = {key: value for key, value in job.items() if key not in ('progress_step', 'progress_steps')}
    record.update(state='done', step=job['steps'])
    (folder / 'params.json').write_text(json.dumps(record, ensure_ascii=False, indent=2))
    folder.rename(OUTPUT / job['id'])
    job.update(record)
    job.pop('progress_step', None)
    job.pop('progress_steps', None)


async def render(job, folder, lock):
    model_id = job['model']
    cli = Path(sys.executable).parent / MODEL['cli']
    weights = ROOT / 'models' / f"{model_id}-mflux-{MODEL['precision'].lower()}"
    args = [str(cli), '--model', str(weights), '--base-model', model_id,
            '--low-ram', '--no-exif', '--prompt', '-', '--output', str(folder / 'image.png')]
    if job.get('mode') == 'image-to-image':
        args.extend(['--image', str(folder / 'source.png'), str(job['image_strength'])])
    for name in ('seed', 'width', 'height', 'steps'):
        args.extend(['--' + name, str(job[name])])
    env = dict(os.environ, HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1',
               HF_HUB_DISABLE_TELEMETRY='1', PYTHONUNBUFFERED='1', PYTHONUTF8='1')
    start = time.monotonic()
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, env=env, cwd=ROOT, pass_fds=(lock.fileno(),),
        start_new_session=True))
    proc, spawn_cancelled = await await_task_with_cancel(spawn)
    process_group = proc.pid
    completed = False
    tail = ''
    try:
        if spawn_cancelled:
            raise asyncio.CancelledError
        proc.stdin.write(job['prompt'].encode())
        await proc.stdin.drain()
        proc.stdin.close()
        while chunk := await proc.stdout.read(2048):
            tail = (tail + chunk.decode(errors='replace'))[-4096:]
            progress = re.findall(r'(\d+)/(\d+)\s*\[', tail)
            if progress:
                step, steps = map(int, progress[-1])
                if steps > 0:
                    job['progress_step'] = min(step, steps)
                    job['progress_steps'] = steps
                    job['state'] = 'generating' if step < steps else 'saving'
        if await proc.wait() or not (folder / 'image.png').is_file():
            logging.error('MFLUX exited %s: %s', proc.returncode, tail[-1200:])
            raise RuntimeError('MFLUX failed')
        completed = True
    finally:
        cleanup = asyncio.create_task(cleanup_process_group(proc, process_group, completed))
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        await cleanup
        if cancelled:
            raise asyncio.CancelledError
    job['seconds'] = round(time.monotonic() - start, 2)
    memory = re.search(r'Peak MLX memory: ([\d.]+) GB', tail)
    job['peak_gb'] = float(memory[1]) if memory else None
    if completed:
        job['step'] = job['steps']


async def wait_for_process_group(process_group, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.killpg(process_group, 0)
        except (ProcessLookupError, PermissionError):
            return True
        await asyncio.sleep(0.1)
    try:
        os.killpg(process_group, 0)
    except (ProcessLookupError, PermissionError):
        return True
    return False


async def cleanup_process_group(proc, process_group, completed):
    group_exited = completed and await wait_for_process_group(process_group, 2)
    if not group_exited:
        try:
            os.killpg(process_group, signal.SIGTERM)
        except ProcessLookupError:
            pass
        if not await wait_for_process_group(process_group, 12):
            while not await wait_for_process_group(process_group, 2):
                try:
                    os.killpg(process_group, signal.SIGKILL)
                except ProcessLookupError:
                    break
    if proc.returncode is None:
        await proc.wait()


async def await_task_with_cancel(task):
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except BaseException:
            if cancelled:
                raise asyncio.CancelledError
            raise
    try:
        result = task.result()
    except BaseException:
        if cancelled:
            raise asyncio.CancelledError
        raise
    return result, cancelled


async def generate(job, source_data=None):
    try:
        with tempfile.TemporaryDirectory(dir=OUTPUT, prefix='.generating-') as folder:
            if source_data is not None:
                job['state'] = 'preparing'
                source_task = asyncio.create_task(asyncio.to_thread(
                    decode_source_image, source_data, Path(folder)))
                source_size, source_cancelled = await await_task_with_cancel(source_task)
                if source_cancelled:
                    raise asyncio.CancelledError
                job['source_width'], job['source_height'] = source_size
                job['mode'] = 'image-to-image'
                source_data = None
            else:
                job['mode'] = 'text-to-image'
            with render_lock_file() as lock:
                await acquire_render_lock(lock, job)
                job['state'] = 'loading'
                await render(job, Path(folder), lock)
            save_image(Path(folder), job)
            app.state.history_revision += 1
    except asyncio.CancelledError:
        job['state'] = 'cancelled'
        remember_terminal_job(job)
        raise
    except AdmissionUnavailable:
        job.update(state='error', message='oMLX 交接保护未启用，请通过交接启动脚本重新启动 oMLX。')
        remember_terminal_job(job)
    except Exception:
        logging.exception('Image generation failed')
        job.update(state='error', message='无法安全取得模型内存，或生图失败。请检查 oMLX 状态和运行日志。')
        remember_terminal_job(job)


@asynccontextmanager
async def lifespan(app):
    OUTPUT.mkdir(exist_ok=True, parents=True)
    if (OMLX / 'render-ttl.json').exists():
        try:
            async with handoff_client() as client:
                await finish_ttl_change(restore_idle_ttl(client))
        except BlockingIOError:
            logging.info('Another server owns the active oMLX handoff')
        except Exception:
            logging.exception('Will retry restoring the oMLX idle timeout before generation')
    app.state.worker = None
    app.state.clearing = False
    app.state.history_revision = 0
    app.state.job = None
    app.state.control_lock = asyncio.Lock()
    app.state.pending_cancellations = {}
    app.state.terminal_jobs = {}
    yield
    worker = app.state.worker
    if worker and not worker.done():
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'])


class RequestBodyLimitMiddleware:
    def __init__(self, app, limit):
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send):
        if (scope['type'] != 'http' or not scope['path'].startswith('/api')
                or scope['method'] not in ('POST', 'PUT', 'PATCH')):
            await self.app(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            chunk = message.get('body', b'')
            if len(chunk) > self.limit - len(body):
                response = PlainTextResponse(
                    'Request body is too large', status_code=413,
                    headers={
                        'Cross-Origin-Resource-Policy': 'same-origin',
                        'X-Content-Type-Options': 'nosniff',
                        'Cache-Control': 'no-store',
                    },
                )
                await response(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get('more_body', False):
                break

        pending = True

        async def replay_body():
            nonlocal pending
            if pending:
                pending = False
                return {'type': 'http.request', 'body': bytes(body), 'more_body': False}
            return {'type': 'http.disconnect'}

        await self.app(scope, replay_body, send)


@app.middleware('http')
async def local_only(request: Request, call_next):
    if request.url.path.startswith('/api') and request.method in ('POST', 'PUT', 'PATCH'):
        length = request.headers.get('content-length')
        if length and (not length.isdigit() or int(length) > MAX_REQUEST_BYTES):
            return PlainTextResponse('Request body is too large', status_code=413)
    origin = request.headers.get('origin')
    if origin and origin not in (f'http://127.0.0.1:{PORT}', f'http://localhost:{PORT}'):
        return PlainTextResponse('Local requests only', status_code=403)
    response = await call_next(request)
    response.headers['Cross-Origin-Resource-Policy'] = 'same-origin'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    if request.url.path.startswith('/api'):
        response.headers['Cache-Control'] = 'no-store'
    return response


app.add_middleware(RequestBodyLimitMiddleware, limit=MAX_REQUEST_BYTES)


@app.get('/api/status')
async def status():
    return {'model': MODEL['name'], 'precision': MODEL['precision'], 'quantization': MODEL['quantization'],
            'job': app.state.job,
            'default_model': DEFAULT_MODEL, 'history_revision': app.state.history_revision,
            'models': {DEFAULT_MODEL: MODEL},
            'capabilities': {'image_to_image': True, 'client_cancellation': True, 'history_revision': True}}


@app.get('/api/jobs/{image_id}')
async def job_status(image_id: str):
    if not ID_PATTERN.fullmatch(image_id):
        raise HTTPException(404)
    purge_terminal_jobs()
    job = app.state.job
    if job and job['id'] == image_id:
        return job
    terminal = app.state.terminal_jobs.get(image_id)
    if terminal:
        return terminal['job']
    for record in await asyncio.to_thread(history):
        if record['id'] == image_id:
            return record
    raise HTTPException(404, '找不到该任务')


def require_idle():
    if app.state.clearing:
        raise HTTPException(409, '正在清除历史')
    if app.state.worker and not app.state.worker.done():
        raise HTTPException(409, '已有生成任务正在运行')


async def omlx_status(client):
    response = await client.get('/api/status')
    status = response.raise_for_status().json()
    if not isinstance(status, dict) or status.get('status') != 'ok':
        raise RuntimeError('oMLX health status is unavailable')
    return status


def idle_pool(status):
    values = [status.get(key) for key in ('active_requests', 'waiting_requests', 'models_loading')]
    if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in values):
        raise RuntimeError('oMLX scheduler status is unavailable')
    return all(value == 0 for value in values)


def purge_pending_cancellations():
    now = time.monotonic()
    for client_id, expires_at in list(app.state.pending_cancellations.items()):
        if expires_at <= now:
            del app.state.pending_cancellations[client_id]


def remember_pending_cancellation(client_id):
    if client_id in app.state.pending_cancellations:
        app.state.pending_cancellations[client_id] = time.monotonic() + CLIENT_CANCEL_TTL
        return
    if len(app.state.pending_cancellations) >= MAX_PENDING_CANCELLATIONS:
        oldest = min(app.state.pending_cancellations, key=app.state.pending_cancellations.get)
        del app.state.pending_cancellations[oldest]
    app.state.pending_cancellations[client_id] = time.monotonic() + CLIENT_CANCEL_TTL


def purge_terminal_jobs():
    now = time.monotonic()
    for image_id, entry in list(app.state.terminal_jobs.items()):
        if entry['expires_at'] <= now:
            del app.state.terminal_jobs[image_id]


def remember_terminal_job(job):
    purge_terminal_jobs()
    if len(app.state.terminal_jobs) >= MAX_TERMINAL_JOBS and job['id'] not in app.state.terminal_jobs:
        oldest = min(app.state.terminal_jobs, key=lambda image_id: app.state.terminal_jobs[image_id]['expires_at'])
        del app.state.terminal_jobs[oldest]
    app.state.terminal_jobs[job['id']] = {
        'expires_at': time.monotonic() + TERMINAL_JOB_TTL,
        'job': dict(job),
    }


@app.post('/api/generate', status_code=202)
async def start(settings: Settings):
    if settings.width * settings.height > 1024 * 1536:
        raise HTTPException(422, '图片面积超过 1024 × 1536 像素')
    if settings.seed is None:
        settings.seed = secrets.randbits(32)
    image_id = time.strftime('%Y%m%d-%H%M%S-') + secrets.token_hex(4)
    if settings.image_data is not None and len(settings.image_data) > ((MAX_SOURCE_BYTES + 2) // 3) * 4 + 64:
        raise HTTPException(413, '源图文件超过 12 MiB')
    source_data = settings.image_data
    job = dict(id=image_id, state='queued', step=0, created=int(time.time()),
               **settings.model_dump(exclude={'image_data'}))
    async with app.state.control_lock:
        purge_pending_cancellations()
        if settings.client_id and app.state.pending_cancellations.pop(settings.client_id, None) is not None:
            raise HTTPException(409, '任务已取消')
        require_idle()
        app.state.job = job
        app.state.worker = asyncio.create_task(generate(job, source_data))
    return job


@app.post('/api/cancel/{image_id}')
async def cancel(image_id: str):
    async with app.state.control_lock:
        job = app.state.job
        worker = app.state.worker
        if not job or job['id'] != image_id or not worker or worker.done():
            raise HTTPException(409, '该任务已结束')
        if not worker.cancelling():
            job['state'] = 'stopping'
            worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    if worker.cancelled():
        job['state'] = 'cancelled'
        remember_terminal_job(job)
    return job


@app.post('/api/cancel-by-client/{client_id}')
async def cancel_by_client(client_id: str):
    if not CLIENT_ID_PATTERN.fullmatch(client_id):
        raise HTTPException(404)
    async with app.state.control_lock:
        purge_pending_cancellations()
        job = app.state.job
        worker = app.state.worker
        if not job or job.get('client_id') != client_id or not worker or worker.done():
            remember_pending_cancellation(client_id)
            return {'client_id': client_id, 'state': 'cancelled'}
        if not worker.cancelling():
            job['state'] = 'stopping'
            worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    if worker.cancelled():
        job['state'] = 'cancelled'
        remember_terminal_job(job)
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
    async with app.state.control_lock:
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
