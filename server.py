import asyncio
import base64
import fcntl
import hashlib
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from contextlib import asynccontextmanager
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from typing import Annotated, Literal

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from PIL import ExifTags, Image, ImageChops, ImageCms, ImageMath, ImageOps
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from script import controlnet, lora_compat, prompt_budget, vision
from script.render_admission import DRAFT_ID, PROTOCOL

ROOT = Path(__file__).resolve().parent
Z_IMAGE_MODEL = 'z-image-turbo'
MODEL = dict(name='Z-Image-Turbo', precision='BF16', quantization=None, steps=9, cli='mflux-generate-z-image-turbo')
KREA_MODEL = 'krea-2'
KREA_STYLE = {'lumia-2-5d': 0.5, 'auroral-nostalgia': 0.5}
LORA_FIELDS = ('lora', 'lora2')
MODELS = {
    Z_IMAGE_MODEL: MODEL,
    KREA_MODEL: dict(name='Krea 2 Turbo', precision='Q4', quantization=4, steps=10, cli='mflux-generate-krea2'),
}
CONTROLNET_WEIGHTS = ROOT / 'models' / controlnet.MODEL
BASE_WEIGHTS = ROOT / 'models' / f"{Z_IMAGE_MODEL}-mflux-{MODEL['precision'].lower()}"
KREA_WEIGHTS = ROOT / 'models' / 'krea-2-turbo-mflux-q4'
# Byte sizes from mflux-community/krea-2-turbo-mflux-q4 at fa0ba74dc2e50c4288a81216e05487c343196bf7.
KREA_FILES = {
    'model.safetensors.index.json': 49163,
    '0.safetensors': 2142209936,
    '1.safetensors': 2141976393,
    '2.safetensors': 2141976439,
    '3.safetensors': 787372770,
    'text_encoder/model.safetensors.index.json': 22944,
    'text_encoder/0.safetensors': 2141144740,
    'text_encoder/1.safetensors': 2120876171,
    'text_encoder/2.safetensors': 2118243237,
    'text_encoder/3.safetensors': 1664715647,
    'tokenizer/tokenizer.json': 11422650,
    'tokenizer/tokenizer_config.json': 664,
    'vae/model.safetensors.index.json': 13512,
    'vae/0.safetensors': 507149539,
}
OUTPUT = Path.home() / 'Pictures/Z-Image'
OMLX = Path.home() / '.omlx'
ID_PATTERN = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{8}')
PORT = 7860
MAX_OUTPUT_SIDE = 2048
MAX_OUTPUT_PIXELS = MAX_OUTPUT_SIDE ** 2
MAX_SOURCE_BYTES = 12 * 1024 * 1024
MAX_SOURCE_PIXELS = 16_777_216
MAX_JPEG_PIXELS = 2 * MAX_SOURCE_PIXELS
MAX_REQUEST_BYTES = 18 * 1024 * 1024
MODEL_WAIT_SECONDS = 360
OMLX_START_WAIT_SECONDS = 20
OMLX_SERVER_ARGS_PATTERN = re.compile(
    r'(?:^|\s)(?:(?:\S*/)?omlx_handoff\.py|-m\s+omlx(?:\.[a-zA-Z0-9_]+)?|\S*/omlx/(?:cli|server)\.py)(?:\s|$)'
)
HANDOFF_TTL = 10
TTL_WRITE_TIMEOUT = 5
RENDER_STALL_TIMEOUT = 600
RENDER_EXIT_TIMEOUT = 30
CLIENT_ID_PATTERN = re.compile(r'[0-9a-fA-F-]{16,64}')
CLIENT_CANCEL_TTL = 30
MAX_PENDING_CANCELLATIONS = 256
TERMINAL_JOB_TTL = 600
MAX_TERMINAL_JOBS = 256
LORA_IDS = ('xianxia', 'detail', 'character', 'anime', 'lyara', 'ink-style',
            'cg-portrait', 'dark-gothic', 'aw-portrait', 'pixel-art',
            'gothic-lines', 'ob-portrait', 'impasto', 'auroral-nostalgia', 'lumia-2-5d')
LORA_DIR = ROOT / 'models' / 'loras'
LORA_MANIFEST = ROOT / 'script' / 'loras.json'
LORA_MAX_SCALE = 1.5
PROMPT_LIMIT = 3000
LORA_SHA256_PATTERN = re.compile(r'[0-9a-f]{64}')
_LORA_HASH_CACHE = {}
OutputSide = Annotated[int, Field(ge=512, le=MAX_OUTPUT_SIDE, multiple_of=16)]
GroupName = Annotated[str, Field(min_length=1, max_length=64, pattern=r'^[^\x00-\x1f\x7f]+$')]
HistoryId = Annotated[str, Field(pattern=f'^{ID_PATTERN.pattern}$')]


def default_model():
    return KREA_MODEL if krea_available() else Z_IMAGE_MODEL


def default_loras(model, loras):
    if model != KREA_MODEL:
        return []
    available = {item['id']: item for item in loras if item['model'] == model and item['available']}
    selected = [available[ident] for ident in KREA_STYLE if ident in available]
    return [{'id': item['id'], 'scale': KREA_STYLE[item['id']] if len(selected) == 2 else item['scale']}
            for item in selected]


def model_for_prompt(data):
    if data['control']:
        return Z_IMAGE_MODEL
    if data['lora'] is not None:
        entry = load_lora_manifest().get(data['lora'])
        return entry['model'] if entry else Z_IMAGE_MODEL
    return default_model()


class TokenRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, strict=True)
    prompt: str = Field(min_length=1, max_length=PROMPT_LIMIT)
    control: Literal['canny'] | None = None
    lora: str | None = Field(default=None, max_length=64)
    lora2: str | None = Field(default=None, min_length=1, max_length=64)
    model: Literal['z-image-turbo', 'krea-2'] = Field(default_factory=model_for_prompt)

    @model_validator(mode='after')
    def resolve_style(self):
        if self.control and self.model != Z_IMAGE_MODEL:
            raise ValueError('Canny 控轮廓仅支持 Z-Image-Turbo')
        # Selecting a model alone requests its original weights, including on template replay.
        if self.model == KREA_MODEL and self.model_fields_set.isdisjoint(
                {'model', 'lora', 'lora_scale', 'lora2', 'lora2_scale'}):
            styles = default_loras(self.model, lora_status_entries())
            for field, style in zip(LORA_FIELDS, styles):
                setattr(self, field, style['id'])
        if self.lora2 is not None:
            if not self.lora:
                raise ValueError('指定 lora2 时必须同时指定 lora')
            if self.lora == self.lora2:
                raise ValueError('两项 LoRA 不能重复')
            if self.model != KREA_MODEL:
                raise ValueError('双 LoRA 叠加仅支持 Krea 2')
        return self


class ImageInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, strict=True)
    image_data: str | None = Field(default=None, max_length=16_777_280)
    client_id: str | None = Field(default=None, min_length=16, max_length=64,
                                  pattern=r'^[0-9a-fA-F-]+$')


class VisionRequest(ImageInput):
    image_id: str | None = Field(default=None, pattern=f'^{ID_PATTERN.pattern}$')
    question: str = Field(min_length=1, max_length=PROMPT_LIMIT)
    review: bool = False

    @model_validator(mode='after')
    def one_source(self):
        if (self.image_data is None) == (self.image_id is None):
            raise ValueError('请提供一张图片或一个历史图片 ID')
        return self


class Batch(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    field: Literal['seed', 'steps', 'lora_scale', 'control_strength', 'image_strength']
    values: list[int | float] = Field(min_length=2, max_length=8)

    @model_validator(mode='after')
    def valid_values(self):
        if len(set(self.values)) != len(self.values):
            raise ValueError('对照参数不能重复')
        for value in self.values:
            if self.field == 'seed':
                valid = isinstance(value, int) and 0 <= value <= 4294967295
            elif self.field == 'steps':
                valid = isinstance(value, int) and 1 <= value <= 20
            elif self.field == 'lora_scale':
                valid = 0 < value <= LORA_MAX_SCALE
            else:
                valid = 0 <= value <= 1
            if not valid:
                raise ValueError('对照参数取值无效')
        return self


class Settings(TokenRequest, ImageInput):
    width: OutputSide = 768
    height: OutputSide = 1024
    steps: int = Field(default_factory=lambda data: MODELS[data['model']]['steps'], ge=1, le=20)
    seed: int | None = Field(default=None, ge=0, le=4294967295)
    image_strength: float = Field(default=0.75, ge=0, le=1)
    control_strength: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    lora_scale: float | None = Field(default=None, ge=0, le=LORA_MAX_SCALE, allow_inf_nan=False)
    lora2_scale: float | None = Field(default=None, gt=0, le=LORA_MAX_SCALE, allow_inf_nan=False)
    review_prompt: str | None = Field(default=None, min_length=1, max_length=PROMPT_LIMIT)
    retry_prompt: str | None = Field(default=None, min_length=1, max_length=PROMPT_LIMIT)
    check_color: str | None = Field(default=None, pattern='^[红橙金黄绿青蓝紫粉]$')
    check_box: list[int] | None = Field(default=None, min_length=4, max_length=4)
    group: GroupName | None = None
    hidden: bool = False
    batch: Batch | None = None

    @model_validator(mode='after')
    def resolve_lora_scales(self):
        if self.lora2_scale is not None and not self.lora2:
            raise ValueError('指定 lora2_scale 时必须同时指定 lora2')
        if self.lora2:
            if self.lora_scale is None:
                self.lora_scale = KREA_STYLE.get(self.lora)
            if self.lora2_scale is None:
                self.lora2_scale = KREA_STYLE.get(self.lora2)
        return self

    @model_validator(mode='after')
    def check_batch(self):
        if not self.batch:
            return self
        if self.retry_prompt:
            raise ValueError('批量对照与自动补画请分开提交')
        field = self.batch.field
        if field == 'lora_scale' and not self.lora:
            raise ValueError('对照风格强度需要选择 LoRA')
        if field == 'control_strength' and not self.control:
            raise ValueError('对照轮廓强度需要使用 Canny')
        if field == 'image_strength':
            if self.control or self.image_data is None:
                raise ValueError('对照原图保留度需要使用普通图生图')
            # mflux Config.init_time_step only distinguishes these integer steps.
            starts = {max(1, int(self.steps * value)) if value else 0 for value in self.batch.values}
            if len(starts) != len(self.batch.values):
                raise ValueError('当前步数下部分保留度对应相同的重绘起点，请拉开数值或提高步数')
        return self

    @model_validator(mode='after')
    def check_control(self):
        if self.control is None:
            if self.control_strength is not None:
                raise ValueError('指定 control_strength 时必须同时指定 control')
        elif self.image_data is None:
            raise ValueError('Canny 控制需要提供参考图')
        elif 'image_strength' in self.model_fields_set:
            raise ValueError('Canny 控制不使用原图保留度，请指定 control_strength')
        elif self.lora is not None or self.lora_scale is not None:
            raise ValueError('Canny 控制模式暂不支持 LoRA')
        return self

    @model_validator(mode='after')
    def check_review(self):
        if self.retry_prompt and (self.retry_prompt == self.prompt or not (self.review_prompt or self.check_color)):
            raise ValueError('补画需要复核条件和不同的提示词')
        if self.check_box:
            left, top, right, bottom = self.check_box
            if not (0 <= left < right <= 100 and 0 <= top < bottom <= 100):
                raise ValueError('复核区域无效')
        return self


class Verdict(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, strict=True)
    evidence: str = Field(min_length=1, max_length=2000)
    verdict: Literal['pass', 'fail', 'uncertain']
    fix: str = Field(max_length=1500)


class HistoryPage(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    ids: list[HistoryId] = Field(min_length=1, max_length=48)
    show_hidden: bool = False


class ClearHistory(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, strict=True)
    ids: list[HistoryId] = Field(min_length=1)


class UpdateHistory(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, strict=True)
    ids: list[HistoryId] = Field(min_length=1)
    group: GroupName | None = None
    hidden: bool | None = None

    @model_validator(mode='after')
    def check_update(self):
        if 'hidden' in self.model_fields_set and self.hidden is None:
            raise ValueError('hidden 必须为布尔值')
        if not self.model_fields_set & {'group', 'hidden'}:
            raise ValueError('请指定分组或隐藏状态')
        return self


class CannyPreviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, strict=True)
    image_data: str = Field(max_length=16_777_280)
    width: OutputSide
    height: OutputSide


class LoraError(RuntimeError):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def load_lora_manifest():
    try:
        raw = LORA_MANIFEST.read_text(encoding='utf-8')
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        logging.warning('Cannot read LoRA manifest: %s', exc)
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        logging.warning('Invalid LoRA manifest: %s', exc)
        return {}
    if not isinstance(data, list):
        logging.warning('Invalid LoRA manifest: expected a JSON array')
        return {}
    expected = {'id', 'name', 'file', 'scale', 'trigger', 'hint', 'url', 'sha256', 'size'}
    entries = {}
    for item in data:
        if not isinstance(item, dict) or set(item) - {'model'} != expected:
            logging.warning('Skipping malformed LoRA manifest entry')
            continue
        model = item.get('model', Z_IMAGE_MODEL)
        if not isinstance(model, str) or model not in MODELS:
            logging.warning('Skipping LoRA with unknown model: %r', model)
            continue
        ident = item['id']
        if ident not in LORA_IDS or ident in entries:
            logging.warning('Skipping unknown or duplicate LoRA id: %r', ident)
            continue
        name, file = item['name'], item['file']
        trigger, hint, url = item['trigger'], item['hint'], item['url']
        scale, sha256, size = item['scale'], item['sha256'], item['size']
        if (not isinstance(name, str) or not name.strip() or len(name) > 200
                or not isinstance(file, str) or file != f'{ident}.safetensors'
                or not isinstance(trigger, str) or len(trigger.strip()) > PROMPT_LIMIT
                or not isinstance(hint, str) or len(hint) > 2000
                or not isinstance(url, str) or len(url) > 2048
                or type(scale) not in (int, float)
                or not (0 < scale <= LORA_MAX_SCALE)
                or not isinstance(sha256, str) or not LORA_SHA256_PATTERN.fullmatch(sha256)
                or type(size) is not int or size <= 0):
            logging.warning('Skipping invalid LoRA manifest entry for %r', ident)
            continue
        entries[ident] = {
            'id': ident, 'model': model, 'name': name.strip(), 'file': file, 'scale': float(scale),
            'trigger': trigger.strip(), 'hint': hint.strip(), 'url': url,
            'sha256': sha256, 'size': size,
        }
    return {ident: entries[ident] for ident in LORA_IDS if ident in entries}


def lora_file_stat(entry):
    for directory in (LORA_DIR.parent, LORA_DIR):
        try:
            if stat.S_ISLNK(directory.lstat().st_mode):
                raise LoraError(f'LoRA 权重不可用：{entry["name"]} 路径包含符号链接', 409)
        except FileNotFoundError:
            raise LoraError(f'LoRA 权重不可用：{entry["name"]} 未安装', 409) from None
        except OSError as exc:
            raise LoraError(f'LoRA 权重不可用：{entry["name"]} 无法读取', 409) from exc
    path = LORA_DIR / entry['file']
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise LoraError(f'LoRA 权重不可用：{entry["name"]} 未安装', 409) from None
    except OSError as exc:
        raise LoraError(f'LoRA 权重不可用：{entry["name"]} 无法读取', 409) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise LoraError(f'LoRA 权重不可用：{entry["name"]} 不是普通本地文件', 409)
    try:
        resolved = path.resolve(strict=True)
        if resolved.parent != LORA_DIR.resolve(strict=True):
            raise LoraError(f'LoRA 权重不可用：{entry["name"]} 路径异常', 409)
    except OSError as exc:
        raise LoraError(f'LoRA 权重不可用：{entry["name"]} 无法读取', 409) from exc
    return resolved, info


def lora_available(entry):
    # Status polling only stats the file; SHA-256 is verified asynchronously before generation.
    try:
        _, info = lora_file_stat(entry)
    except LoraError:
        return False
    return info.st_size == entry['size']


def lora_status_entries():
    return [
        {
            'id': entry['id'], 'model': entry['model'], 'name': entry['name'], 'scale': entry['scale'],
            'trigger': entry['trigger'], 'hint': entry['hint'],
            'available': lora_available(entry),
        }
        for entry in load_lora_manifest().values()
    ]


def _sha256_file(path, expected_size):
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size != expected_size:
            raise LoraError('LoRA 权重大小与清单不符', 409)
        while chunk := os.read(descriptor, 1024 * 1024):
            digest.update(chunk)
    finally:
        os.close(descriptor)
    return digest.hexdigest()


async def verify_lora(entry):
    path, info = lora_file_stat(entry)
    if info.st_size != entry['size']:
        raise LoraError(f'LoRA 权重大小与清单不符：{entry["name"]}', 409)
    signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    cached = _LORA_HASH_CACHE.get(str(path))
    if cached and cached[0] == signature and cached[1] == entry['sha256']:
        return path
    try:
        digest = await asyncio.to_thread(_sha256_file, path, entry['size'])
    except LoraError as exc:
        raise LoraError(f'{exc}：{entry["name"]}', exc.status) from exc
    except OSError as exc:
        raise LoraError(f'LoRA 权重不可用：{entry["name"]} 读取失败', 409) from exc
    _, after = lora_file_stat(entry)
    if ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            != signature):
        raise LoraError(f'LoRA 权重在校验时发生变化：{entry["name"]}', 409)
    if digest != entry['sha256']:
        _LORA_HASH_CACHE.pop(str(path), None)
        raise LoraError(f'LoRA 权重 SHA-256 与清单不符：{entry["name"]}', 409)
    _LORA_HASH_CACHE[str(path)] = (signature, digest)
    return path


def lora_entry(ident, model):
    entry = load_lora_manifest().get(ident)
    if entry is None:
        if not LORA_MANIFEST.is_file():
            raise LoraError('尚未配置 LoRA 清单，无法使用画面风格', 422)
        raise LoraError(f'未知或未注册的 LoRA：{ident}', 422)
    if entry['model'] != model:
        raise LoraError(f'{entry["name"]} 仅适用于 {MODELS[entry["model"]]["name"]}', 422)
    return entry


def requested_loras(request):
    entries = {}
    for field in LORA_FIELDS:
        ident = getattr(request, field)
        if ident is None:
            continue
        if not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}', ident):
            raise LoraError('LoRA 必须使用已注册的 ID，不能填写本地路径或 URL', 422)
        entries[field] = lora_entry(ident, request.model)
    return entries


def effective_prompt(prompt, entries):
    for entry in reversed(entries.values()):
        if entry['trigger'] and entry['trigger'] not in prompt:
            prompt = f'{entry["trigger"]} {prompt}'
    return prompt


async def prepare_lora_request(settings, prompt):
    if settings.lora is None and settings.lora_scale is not None:
        raise LoraError('指定 lora_scale 时必须同时指定 lora', 422)
    entries = requested_loras(settings)
    effective = effective_prompt(prompt, entries)
    if len(effective) > PROMPT_LIMIT:
        raise LoraError('添加 LoRA 触发词后提示词超过 3000 字符，请缩短提示词', 422)
    fields = {}
    for field, entry in entries.items():
        scale = getattr(settings, field + '_scale')
        if scale is not None and not (0 < scale <= LORA_MAX_SCALE):
            raise LoraError('LoRA 强度必须大于 0 且不超过 1.5', 422)
        await verify_lora(entry)
        fields[field] = entry['id']
        fields[field + '_scale'] = entry['scale'] if scale is None else scale
    if effective != prompt:
        fields['effective_prompt'] = effective
    return fields


def snapshot_lora(entry, folder):
    source, _ = lora_file_stat(entry)
    snapshot = folder / entry['file']
    try:
        # macOS clones the file on APFS. Verify the private copy mflux will actually read.
        subprocess.run(['/bin/cp', '-cP', source, snapshot], check=True, timeout=30)
        if _sha256_file(snapshot, entry['size']) != entry['sha256']:
            raise LoraError(f'LoRA 权重 SHA-256 与清单不符：{entry["name"]}', 409)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LoraError(f'无法创建 LoRA 权重快照：{entry["name"]}', 409) from exc
    try:
        if entry.get('model', Z_IMAGE_MODEL) == Z_IMAGE_MODEL:
            lora_compat.normalize_safetensors_snapshot(snapshot)
    except ValueError as exc:
        raise LoraError(f'LoRA 权重格式不兼容：{entry["name"]}', 409) from exc
    except OSError as exc:
        raise LoraError(f'无法创建 LoRA 权重快照：{entry["name"]}', 409) from exc
    return snapshot


async def prepare_lora_job(job, folder, *, field='lora', reuse=False):
    entry = lora_entry(job[field], job['model'])
    scale = job.get(field + '_scale')
    if (isinstance(scale, bool) or not isinstance(scale, (int, float))
            or not math.isfinite(scale) or not (0 < scale <= LORA_MAX_SCALE)):
        raise LoraError('任务中的 LoRA 强度无效', 409)
    if reuse and (folder / entry['file']).is_file():
        return folder / entry['file'], float(scale)
    task = asyncio.create_task(asyncio.to_thread(snapshot_lora, entry, folder))
    path, cancelled = await await_task_with_cancel(task)
    if cancelled:
        raise asyncio.CancelledError
    return path, float(scale)


def controlnet_cli():
    return Path(sys.executable).parent / controlnet.CLI


def model_weights(model):
    return KREA_WEIGHTS if model == KREA_MODEL else BASE_WEIGHTS


def krea_available():
    cli = Path(sys.executable).parent / MODELS[KREA_MODEL]['cli']
    if not os.access(cli, os.X_OK):
        return False
    try:
        for name, size in KREA_FILES.items():
            info = (KREA_WEIGHTS / name).stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                return False
    except OSError:
        return False
    return True


def canny_available():
    return (os.access(controlnet_cli(), os.X_OK) and find_spec('cv2') is not None
            and controlnet.installed(CONTROLNET_WEIGHTS))


def canny_preview_available():
    try:
        return find_spec('cv2') is not None
    except (ImportError, ValueError):
        return False


def build_render_args(job, folder, cli, weights, loras=()):
    base_model = controlnet.BASE_MODEL if job.get('control') == 'canny' else job['model']
    args = [str(cli), '--model', str(weights), '--base-model', base_model,
            '--low-ram', '--no-exif', '--prompt', '-', '--output', str(folder / 'image.png')]
    if base_model == KREA_MODEL:
        args.extend(['--scheduler', 'euler', '--guidance', '1.0'])
    for path, scale in loras:
        args.extend(['--lora', str(path), str(scale)])
    if loras:
        # Apply the low-rank matrices at runtime instead of merging a second set of dense weights.
        args.append('--no-bake-lora')
    if job.get('control') == 'canny':
        args.extend(['--control', f"canny:{folder / 'source.png'}:{job['control_strength']}"])
    elif job.get('mode') == 'image-to-image':
        args.extend(['--image', str(folder / 'source.png'), str(job['image_strength'])])
    for name in ('seed', 'width', 'height', 'steps'):
        args.extend(['--' + name, str(job[name])])
    return args


def omlx_client(timeout):
    headers = {}
    try:
        config = json.loads((OMLX / 'settings.json').read_text())
    except FileNotFoundError:
        config = None
    if config is not None:
        headers['Authorization'] = 'Bearer ' + config['auth']['api_key']
    return httpx.AsyncClient(base_url='http://127.0.0.1:8000', headers=headers,
                             trust_env=False, timeout=timeout)


def render_lock_file(name='render.lock'):
    if OMLX.is_symlink():
        raise OSError('Model lock directory is a symlink')
    OMLX.mkdir(mode=0o700, exist_ok=True)
    if OMLX.is_symlink() or not OMLX.is_dir():
        raise OSError('Model lock directory is invalid')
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


class HandoffConfigError(RuntimeError):
    pass


async def guarded_pool_status(client):
    response = await client.get('/v1/models/status')
    pool = response.raise_for_status().json()
    if type(pool.get('render_admission')) is not int or pool['render_admission'] != PROTOCOL:
        raise AdmissionUnavailable('oMLX render admission is inactive')
    return pool


async def splash_process_absent():
    native = await asyncio.to_thread(subprocess.run, ['/usr/bin/pgrep', '-x', 'splash'],
                                     stdout=subprocess.DEVNULL, timeout=2)
    if native.returncode not in (0, 1):
        raise RuntimeError('Cannot verify Splash process exit')
    return native.returncode == 1


def _list_ps(field):
    result = subprocess.run(
        ['/bin/ps', '-ww', '-axo', f'pid=,{field}='],
        capture_output=True, text=True, timeout=2,
    )
    if result.returncode != 0:
        raise RuntimeError('Cannot verify oMLX process exit')
    entries = {}
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            entries[int(parts[0])] = parts[1]
    return entries


def _is_omlx_server_command(comm, args):
    name = Path(comm).name
    if 'oMLX.app/Contents/Resources/Python/' in comm:
        return True
    if name in ('omlx', 'omlx-cli'):
        return True
    if re.fullmatch(r'python(?:\d+(?:\.\d+)*)?', name, re.I):
        tail = args[len(comm):] if args.startswith(comm) else args
        if OMLX_SERVER_ARGS_PATTERN.search(tail):
            return True
    return False


async def omlx_server_process_absent():
    def check():
        comms = _list_ps('comm')
        args_map = _list_ps('args')
        self_pid = os.getpid()
        for pid in set(comms) | set(args_map):
            if pid == self_pid:
                continue
            args = args_map.get(pid, '')
            comm = comms.get(pid) or (args.split(None, 1)[0] if args else '')
            if _is_omlx_server_command(comm, args):
                return False
        return True
    return await asyncio.to_thread(check)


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
    return await splash_process_absent()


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
            while write_uncertain and current['ttl_seconds'] == seconds and time.monotonic() < deadline:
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
    if settings['external_engine'] != 'splash' or settings['dflash_draft_model'] != draft:
        raise RuntimeError('Unexpected live oMLX model settings')
    if settings.get('is_pinned') is True:
        raise HandoffConfigError('oMLX 中的默认 Qwen4 已被固定（is_pinned），无法自动释放内存，请先取消固定后重试。')
    seconds = settings.get('ttl_seconds')
    if seconds is None:
        raise HandoffConfigError('oMLX 中的默认 Qwen4 未配置空闲卸载时间（ttl_seconds），无法自动释放内存，请先设置空闲超时后重试。')
    if settings.get('is_pinned') is not False or type(seconds) is not int:
        raise RuntimeError('Unexpected live oMLX model settings')
    if seconds <= HANDOFF_TTL:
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


async def try_standalone_render_lock(client, lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 'busy'
    try:
        try:
            await guarded_pool_status(client)
        except httpx.ConnectError:
            pass
        else:
            fcntl.flock(lock, fcntl.LOCK_UN)
            return 'online'
        if not await splash_process_absent():
            fcntl.flock(lock, fcntl.LOCK_UN)
            return 'busy'
        if not await omlx_server_process_absent():
            fcntl.flock(lock, fcntl.LOCK_UN)
            return 'omlx_process'
    except BaseException:
        fcntl.flock(lock, fcntl.LOCK_UN)
        raise
    return 'locked'


async def acquire_render_lock(lock, job):
    async with asyncio.timeout(MODEL_WAIT_SECONDS), handoff_client(job) as client:
        omlx_process_since = None
        try:
            while True:
                try:
                    await guarded_pool_status(client)
                    break
                except httpx.ConnectError:
                    state = await try_standalone_render_lock(client, lock)
                    if state == 'locked':
                        if (OMLX / 'render-ttl.json').exists():
                            logging.warning('Local oMLX is offline; keeping pending render-ttl.json for later recovery')
                        logging.info('Local oMLX is not running; acquired standalone render lock')
                        return
                    if state == 'online':
                        break
                    if state == 'omlx_process':
                        now = time.monotonic()
                        if omlx_process_since is None:
                            omlx_process_since = now
                        elif now - omlx_process_since >= OMLX_START_WAIT_SECONDS:
                            raise HandoffConfigError(
                                '检测到本机 oMLX 进程正在运行，但无法连接 127.0.0.1:8000，请检查 oMLX 服务状态与交接配置。')
                    else:
                        omlx_process_since = None
                    job['state'] = 'waiting_model'
                    await asyncio.sleep(0.5)
        except AdmissionUnavailable:
            if (OMLX / 'render-ttl.json').exists():
                try:
                    await finish_ttl_change(restore_idle_ttl(client))
                except Exception:
                    logging.warning('Could not restore pending oMLX idle timeout while admission is inactive')
            raise
        await finish_ttl_change(restore_idle_ttl(client))
        requested = False
        write_uncertain = False
        failures = 0
        try:
            while True:
                try:
                    status = await omlx_status(client)
                    loaded = loaded_model_ids(status)
                    idle = idle_pool(status)
                except httpx.TransportError:
                    failures += 1
                    if failures > 3:
                        raise
                    await asyncio.sleep(0.5)
                    continue
                if idle and not requested and loaded == [status['default_model']]:
                    job['state'] = 'waiting_model'
                    requested = True
                    write_uncertain = True
                    await finish_ttl_change(shorten_idle_ttl(client, loaded[0]))
                    write_uncertain = False
                if idle and not loaded:
                    try:
                        locked = await try_render_lock(client, lock)
                    except httpx.TransportError:
                        failures += 1
                        if failures > 3:
                            raise
                        await asyncio.sleep(0.5)
                        continue
                    if locked:
                        return
                failures = 0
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


class SourceImageError(ValueError):
    pass


def check_source_size(size, limit):
    width, height = size
    if width < 1 or height < 1:
        raise SourceImageError('源图尺寸无效')
    if width * height > limit:
        raise SourceImageError(f'源图像素数超过 {limit:,}，请缩小参考图后重试。')


def normalize_source_image(data_url, control_size=None, save_path=None):
    match = re.fullmatch(r'data:image/(?:png|jpeg|webp);base64,([A-Za-z0-9+/]+={0,2})', data_url)
    if not match:
        raise SourceImageError('源图必须是 PNG、JPEG 或 WebP data URL')
    declared_format = {'png': 'PNG', 'jpeg': 'JPEG', 'webp': 'WEBP'}[data_url[11:data_url.index(';')]]
    try:
        raw = base64.b64decode(match[1], validate=True)
    except ValueError as exc:
        raise SourceImageError('源图编码无效') from exc
    if not raw or len(raw) > MAX_SOURCE_BYTES:
        raise SourceImageError('源图文件超过 12 MiB 或为空')
    limit = MAX_JPEG_PIXELS if declared_format == 'JPEG' else MAX_SOURCE_PIXELS
    try:
        check_source_size(header_dimensions(raw, declared_format), limit)
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw), formats=(declared_format,)) as source:
                if source.format != declared_format:
                    raise SourceImageError('源图格式不受支持')
                width, height = source.size
                check_source_size(source.size, limit)
                reduced = width * height > MAX_SOURCE_PIXELS
                if reduced:
                    # Reduce in the JPEG decoder before exif_transpose loads pixels.
                    source.draft(None, (max(1, width // 2), max(1, height // 2)))
                    check_source_size(source.size, MAX_SOURCE_PIXELS)
                    if source.getexif().get(ExifTags.Base.Orientation) in (5, 6, 7, 8):
                        width, height = height, width
                source = ImageOps.exif_transpose(source)
                check_source_size(source.size, MAX_SOURCE_PIXELS)
                if not reduced:
                    width, height = source.size
                icc_profile = source.info.get('icc_profile')
                # Pillow clips 16-bit grayscale on a direct RGB conversion.
                if source.mode.startswith('I;16'):
                    grey = source.convert('I')
                    transparent = source.info.get('transparency')
                    source = grey.point(lambda value: value * (255 / 65535)).convert('L')
                    if isinstance(transparent, int):
                        source.putalpha(ImageMath.lambda_eval(
                            lambda p: (p['grey'] != p['key']) * 255,
                            grey=grey, key=transparent).convert('L'))
                if source.mode == 'La':
                    source = source.convert('LA')
                has_alpha = source.has_transparency_data
                source = source.convert('RGBA' if has_alpha else 'RGB')
                if icc_profile:
                    try:
                        source = ImageCms.profileToProfile(
                            source,
                            ImageCms.ImageCmsProfile(io.BytesIO(icc_profile)),
                            ImageCms.createProfile('sRGB'),
                            outputMode=source.mode,
                        )
                    except (OSError, ValueError, ImageCms.PyCMSError):
                        pass
                if control_size is not None:
                    # Crop to the output aspect ratio rather than letting mflux stretch the image.
                    source = ImageOps.fit(source, control_size, Image.Resampling.LANCZOS)
                if has_alpha:
                    source = Image.alpha_composite(
                        Image.new('RGBA', source.size, 'white'), source).convert('RGB')
                if save_path is not None:
                    source.save(save_path, format='PNG')
    except SourceImageError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise SourceImageError('无法安全解码源图，请重新导出为 PNG、JPEG 或 WebP。') from exc
    return source, width, height


def decode_source_image(data_url, folder, control_size=None):
    _, width, height = normalize_source_image(data_url, control_size, folder / 'source.png')
    return width, height


class PreviewUnavailable(RuntimeError):
    pass


class PreviewCancelled(Exception):
    pass


def canny_preview_frames(data_url, width, height, stop):
    if stop.is_set():
        raise PreviewCancelled()
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise PreviewUnavailable('OpenCV is unavailable') from exc
    source, _, _ = normalize_source_image(data_url, (width, height))
    if stop.is_set():
        raise PreviewCancelled()
    # Match mflux 0.25.0 ZImageControlnetUtil._preprocess(control_type=canny).
    gray = np.array(source.convert('L'), dtype=np.uint8)
    edges = cv2.Canny(gray, 100, 200)
    if stop.is_set():
        raise PreviewCancelled()
    edge_buffer = io.BytesIO()
    Image.fromarray(edges).save(edge_buffer, format='PNG')
    if stop.is_set():
        raise PreviewCancelled()
    crop_buffer = io.BytesIO()
    source.save(crop_buffer, format='JPEG', quality=90)
    if stop.is_set():
        raise PreviewCancelled()
    return {
        'crop': 'data:image/jpeg;base64,' + base64.b64encode(crop_buffer.getvalue()).decode('ascii'),
        'edges': 'data:image/png;base64,' + base64.b64encode(edge_buffer.getvalue()).decode('ascii'),
    }


def header_dimensions(raw, declared_format):
    if declared_format == 'PNG':
        if raw[:8] != b'\x89PNG\r\n\x1a\n' or raw[12:16] != b'IHDR' or len(raw) < 24:
            raise SourceImageError('源图尺寸无法安全解析，请确认文件格式或重新导出。')
        return struct.unpack('>II', raw[16:24])
    if declared_format == 'WEBP':
        if raw[:4] != b'RIFF' or raw[8:12] != b'WEBP' or len(raw) < 30:
            raise SourceImageError('源图尺寸无法安全解析，请确认文件格式或重新导出。')
        riff_size = struct.unpack('<I', raw[4:8])[0] + 8
        if riff_size > len(raw):
            raise SourceImageError('源图尺寸无法安全解析，请确认文件格式或重新导出。')
        offset = 12
        while offset + 8 <= riff_size:
            chunk = raw[offset:offset + 4]
            size = struct.unpack('<I', raw[offset + 4:offset + 8])[0]
            data = offset + 8
            end = data + size
            if end > riff_size:
                raise SourceImageError('源图尺寸无法安全解析，请确认文件格式或重新导出。')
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
        raise SourceImageError('源图尺寸无法安全解析，请确认文件格式或重新导出。')
    if raw[:2] != b'\xff\xd8':
        raise SourceImageError('源图尺寸无法安全解析，请确认文件格式或重新导出。')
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
    raise SourceImageError('源图尺寸无法安全解析，请确认文件格式或重新导出。')


def save_image(folder, job):
    started = time.monotonic()
    with Image.open(folder / 'image.png') as image:
        if image.size != (job['width'], job['height']):
            raise ValueError('Unexpected image dimensions')
        image.thumbnail((320, 320))
        image.convert('RGB').save(folder / 'thumb.jpg', quality=90)
    (folder / 'source.png').unlink(missing_ok=True)
    active = getattr(app.state, 'active_source', None)
    if active and active[1] == folder / 'source.png':
        app.state.active_source = None
        job.pop('has_source', None)
    if 'timings' in job:
        timings = job['timings']
        timings['save'] = round(time.monotonic() - started, 3)
        timings['total'] = round(sum(timings.values()), 3)
    record = {key: value for key, value in job.items()
              if key not in ('progress_step', 'progress_steps', 'first', 'result_id', 'has_source', 'batch_ids')}
    record.update(state='done', step=job['steps'], id=job.get('result_id', job['id']))
    (folder / 'params.json').write_text(json.dumps(record, ensure_ascii=False, indent=2))
    folder.rename(OUTPUT / record['id'])
    job.update(state='done', step=job['steps'])
    job.pop('progress_step', None)
    job.pop('progress_steps', None)


VISION_ERROR_MESSAGES = {
    'memory_pressure': '系统内存压力较高，请稍后重试看图。',
    'truncated': '视觉模型输出过长被截断，请精简问题或改用更具体的描述后重试。',
    'weights': '本地视觉模型权重校验失败，请重新核对模型。',
    'oversized_image': '源图像素数超过限制，请缩小图片后重试。',
    'invalid_json': '视觉模型返回了无效结果，请稍后重试。',
    'empty_answer': '视觉模型返回了无效结果，请稍后重试。',
    'invalid_output': '视觉模型返回了无效结果，请稍后重试。',
}
VISION_ERROR_DEFAULT = '看图失败，请检查视觉模型和内存交接状态。'


class VisionError(RuntimeError):
    def __init__(self, code, user_message):
        super().__init__(user_message)
        self.code = code
        self.user_message = user_message


def _vision_secrets(question, stdout_text):
    secrets = set()
    if question:
        secrets.add(question)
        collapsed = ' '.join(question.split())
        if collapsed:
            secrets.add(collapsed)
    stripped = stdout_text.strip()
    if stripped:
        secrets.add(stripped)
        secrets.update(line.strip() for line in stripped.splitlines() if line.strip())
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
            lines = stripped.splitlines()
            if lines:
                try:
                    parsed = json.loads(lines[-1])
                except ValueError:
                    parsed = None
        if isinstance(parsed, dict):
            for value in parsed.values():
                if isinstance(value, str) and value.strip():
                    secrets.add(value)
                    secrets.add(value.strip())
                    secrets.add(' '.join(value.split()))
    return sorted((secret for secret in secrets if secret), key=len, reverse=True)


@asynccontextmanager
async def model_process(args, lock, *, separate_stderr=False):
    # No next model may start until the previous process group is gone.
    env = dict(os.environ, HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1',
               HF_HUB_DISABLE_TELEMETRY='1', PYTHONUNBUFFERED='1', PYTHONUTF8='1',
               TOKENIZERS_PARALLELISM='false')
    stderr = asyncio.subprocess.PIPE if separate_stderr else asyncio.subprocess.STDOUT
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=stderr, env=env, cwd=ROOT, pass_fds=(lock.fileno(),),
        start_new_session=True))
    proc, spawn_cancelled = await await_task_with_cancel(spawn)
    completed = False
    try:
        if spawn_cancelled:
            raise asyncio.CancelledError
        yield proc
        completed = True
    finally:
        cleanup = asyncio.create_task(cleanup_process_group(proc, proc.pid, completed))
        _, cancelled = await await_task_with_cancel(cleanup)
        if cancelled:
            raise asyncio.CancelledError


async def run_vision(path, question, review, lock):
    if not vision.installed():
        raise RuntimeError('Vision model unavailable')
    args = [str(vision.PYTHON), '-I', '-B', str(ROOT / 'script/vision.py'), str(lock.fileno()), str(path)]
    request = json.dumps({'question': question, 'review': review}).encode()
    started = time.monotonic()
    async with asyncio.timeout(90), model_process(args, lock, separate_stderr=True) as proc:
        stdout, stderr = await proc.communicate(request)
    stdout_text = (stdout or b'').decode(errors='replace')
    stderr_text = (stderr or b'').decode(errors='replace')
    match = re.search(r'VISION_ERROR:([a-z0-9_]+)', stderr_text)
    code = match.group(1) if match else 'worker_failed'
    user_message = VISION_ERROR_MESSAGES.get(code, VISION_ERROR_DEFAULT)
    safe_tail = ' '.join(stderr_text.split())
    for secret in _vision_secrets(question, stdout_text):
        safe_tail = safe_tail.replace(secret, '[redacted]')
    safe_tail = safe_tail[-300:]
    if proc.returncode:
        logging.error('Vision worker exited %s (code=%s): %s', proc.returncode, code, safe_tail)
        raise VisionError(code, user_message)
    text = stdout_text.strip()
    if not text:
        raise VisionError('invalid_output', VISION_ERROR_MESSAGES['invalid_output'])
    try:
        result = json.loads(text)
    except ValueError:
        result = None
        lines = text.splitlines()
        if len(lines) > 1:
            try:
                result = json.loads(lines[-1])
            except ValueError:
                result = None
    try:
        if review:
            result = Verdict.model_validate(result).model_dump()
        elif not (isinstance(result, dict) and isinstance(result.get('answer'), str)
                  and 0 < len(result['answer'].strip()) <= 5000):
            raise ValueError('Invalid vision answer')
    except ValueError:
        raise VisionError('invalid_output', VISION_ERROR_MESSAGES['invalid_output']) from None
    return {**result, 'model': vision.MODEL, 'seconds': round(time.monotonic() - started, 2)}


async def render(job, folder, lock, *, shared=None):
    preparing = time.monotonic()
    private = shared or folder
    is_canny = job.get('control') == 'canny'
    if is_canny:
        cli, weights = controlnet_cli(), private / 'union'
    else:
        cli = Path(sys.executable).parent / MODELS[job['model']]['cli']
        weights = model_weights(job['model'])
    if is_canny and not (shared and weights.is_dir()):
        stop = threading.Event()
        check = asyncio.create_task(asyncio.to_thread(controlnet.snapshot, CONTROLNET_WEIGHTS, weights, stop))
        try:
            await asyncio.shield(check)
        except asyncio.CancelledError:
            stop.set()
            try:
                await await_task_with_cancel(check)
            except controlnet.WeightsError:
                pass  # The request was cancelled while checking the snapshot.
            raise
    prompt = job.get('effective_prompt', job['prompt'])
    if not isinstance(prompt, str) or not (1 <= len(prompt) <= PROMPT_LIMIT):
        raise LoraError('任务中的实际提示词无效', 409)
    loras = []
    for field in LORA_FIELDS:
        if field in job:
            loras.append(await prepare_lora_job(job, private, field=field, reuse=shared is not None))
        elif field + '_scale' in job:
            raise LoraError(f'任务缺少 {field} 但带有 {field}_scale', 409)
    args = build_render_args(job, folder, cli, weights, loras)
    start = time.monotonic()
    timings = job.setdefault('timings', {})
    timings['weights'] = round(start - preparing, 3)
    sampling_started = None
    sampling_finished = None
    tail = ''
    async with model_process(args, lock) as proc:
        try:
            proc.stdin.write(prompt.encode())
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass
        while True:
            try:
                chunk = await asyncio.wait_for(proc.stdout.read(2048), timeout=RENDER_STALL_TIMEOUT)
            except TimeoutError:
                logging.error('MFLUX stalled for %ss without output: %s', RENDER_STALL_TIMEOUT, tail[-1200:])
                raise RuntimeError('MFLUX stalled') from None
            if not chunk:
                break
            tail = (tail + chunk.decode(errors='replace'))[-4096:]
            progress = re.findall(r'(\d+)/(\d+)\s*\[', tail)
            if progress:
                step, steps = map(int, progress[-1])
                if steps > 0:
                    if sampling_started is None:
                        sampling_started = time.monotonic()
                    if step >= steps and sampling_finished is None:
                        sampling_finished = time.monotonic()
                    job['progress_step'] = min(step, steps)
                    job['progress_steps'] = steps
                    job['state'] = 'generating' if step < steps else 'saving'
        try:
            exit_code = await asyncio.wait_for(proc.wait(), timeout=RENDER_EXIT_TIMEOUT)
        except TimeoutError:
            logging.error('MFLUX did not exit within %ss after EOF', RENDER_EXIT_TIMEOUT)
            raise RuntimeError('MFLUX exit timed out') from None
        if exit_code or not (folder / 'image.png').is_file():
            logging.error('MFLUX exited %s: %s', proc.returncode, tail[-1200:])
            raise RuntimeError('MFLUX failed')
        if loras and 'unmatched keys in LoRA file' in tail:
            summary = ' | '.join(
                line.strip() for line in tail.splitlines()
                if 'keys matched' in line or 'unmatched keys in LoRA file' in line
            )
            for secret in {job.get('prompt'), job.get('effective_prompt')}:
                if secret:
                    summary = summary.replace(secret, '[prompt]')
            styles = ', '.join(job[field] for field in LORA_FIELDS if field in job)
            logging.warning('LoRA %s loaded with unmatched keys: %s', styles, summary)
    finished = time.monotonic()
    job['seconds'] = round(finished - start, 2)
    if sampling_started is None:
        timings['render'] = job['seconds']
    else:
        timings['load'] = round(sampling_started - start, 3)
        timings['sample'] = round((sampling_finished or finished) - sampling_started, 3)
        timings['decode'] = round(finished - (sampling_finished or finished), 3)
    memory = re.search(r'Peak MLX memory: ([\d.]+) GB', tail)
    job['peak_gb'] = float(memory[1]) if memory else None
    job['step'] = job['steps']
    if not shared:
        for path, _ in loras:
            path.unlink()
    if not shared and is_canny:
        shutil.rmtree(weights)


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
    try:
        group_exited = completed and await wait_for_process_group(process_group, 2)
        if not group_exited:
            try:
                os.killpg(process_group, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            if not await wait_for_process_group(process_group, 12):
                kill_attempts = 0
                while True:
                    kill_attempts += 1
                    try:
                        os.killpg(process_group, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    if await wait_for_process_group(process_group, 2):
                        break
                    if kill_attempts % 5 == 0:
                        logging.critical(
                            'Process group %s (pid=%s) still alive after %d SIGKILL attempts',
                            process_group, proc.pid, kill_attempts)
    finally:
        if proc.returncode is None:
            await proc.wait()


async def await_task_with_cancel(task, on_cancel=None):
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
            if on_cancel is not None:
                on_cancel()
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


def new_job_id():
    return time.strftime('%Y%m%d-%H%M%S-') + secrets.token_hex(4)


async def inspect_render(job, folder, lock):
    if job.get('review_prompt'):
        job['state'] = 'reviewing'
        try:
            job['vision'] = await run_vision(folder / 'image.png', job['review_prompt'], True, lock)
        except Exception as exc:
            if isinstance(exc, VisionError):
                logging.warning('Vision review failed (job=%s, type=%s, code=%s)',
                                job.get('id'), type(exc).__name__, exc.code)
            else:
                logging.warning('Vision review failed (job=%s, type=%s)',
                                job.get('id'), type(exc).__name__)
            job['vision'] = {'verdict': 'unavailable', 'evidence': '视觉复核未完成，请看图确认。'}
    if job.get('check_color'):
        with Image.open(folder / 'image.png') as image:
            coverage = region_colors(image, *(job.get('check_box') or (0, 0, 100, 100)))
        job['color_percent'] = coverage[job['check_color']]


def needs_retry(job):
    verdict = job.get('vision', {}).get('verdict')
    if verdict in ('uncertain', 'unavailable'):
        return False
    return verdict == 'fail' or job.get('color_percent', 100) < 0.1


async def render_attempt(job, folder, lock, shared=None):
    job['state'] = 'loading'
    if shared is None:
        await render(job, folder, lock)
    else:
        await render(job, folder, lock, shared=shared)
    started = time.monotonic()
    await inspect_render(job, folder, lock)
    if job.get('review_prompt') or job.get('check_color'):
        job['timings']['review'] = round(time.monotonic() - started, 3)
    save_image(folder, job)
    app.state.history_revision += 1


def _clear_active_source(job_id):
    active = getattr(app.state, 'active_source', None)
    if active and active[0] == job_id:
        app.state.active_source = None


def _finish_job(job):
    _clear_active_source(job['id'])
    job.pop('has_source', None)
    remember_terminal_job(job)
    if job.get('batch_ids'):
        # The first image is also the job ID. Its own state always stays done.
        keys = ('state', 'message', 'batch_ids', 'batch_index', 'elapsed_seconds')
        outcome = {key: job[key] for key in keys if key in job}
        try:
            update_history_records([job['id']], {'batch_outcome': outcome})
            app.state.history_revision += 1
        except (HTTPException, OSError):
            logging.exception('Cannot persist batch outcome for %s', job['id'])


async def render_series(job, workspace, lock, retry):
    # Only a completed image directory leaves this private workspace. The source
    # and verified model files live until the last process has been reaped.
    batch = job.get('batch')
    base = dict(job)
    values = batch['values'] if batch else (None, None)
    for index, value in enumerate(values, 1):
        if index > 1:
            if retry:
                if not needs_retry(job):
                    return
                base['first'] = {key: job[key] for key in ('id', 'vision', 'color_percent') if key in job}
                base.pop('effective_prompt', None)
                base.update(retry, attempt=2, retry_of=job['id'])
            job.clear()
            job.update(base, result_id=new_job_id(), timings={}, step=0)
        if batch:
            job.update(batch_index=index, **{batch['field']: value})
        try:
            folder = workspace / f'image-{index}'
            folder.mkdir()
            if job.get('has_source'):
                os.link(workspace / 'source.png', folder / 'source.png')
            await render_attempt(job, folder, lock, shared=workspace)
        except Exception:
            if not (retry and index == 2):
                raise
            logging.exception('Second attempt failed')
            job.update(state='error', message=f'首图 {job["id"]} 已保存，补画失败。')
            return
        finally:
            if job['state'] != 'done':
                job.pop('result_id', None)
        if batch:
            job['batch_ids'].append(job.get('result_id', job['id']))
            # Give cancellation a chance between items even with fast workers.
            if index < len(values):
                job.pop('result_id', None)
                job['state'] = 'preparing'
                await asyncio.sleep(0)


async def generate(job, source_data=None, retry=None):
    try:
        started = time.monotonic()
        job['timings'] = {}
        with tempfile.TemporaryDirectory(dir=OUTPUT, prefix='.generating-') as folder:
            folder = Path(folder)
            if source_data is not None:
                job['state'] = 'preparing'
                control_size = (job['width'], job['height']) if job.get('control') == 'canny' else None
                source_task = asyncio.create_task(asyncio.to_thread(
                    decode_source_image, source_data, folder, control_size))
                source_size, source_cancelled = await await_task_with_cancel(source_task)
                if source_cancelled:
                    raise asyncio.CancelledError
                job['source_width'], job['source_height'] = source_size
                job['mode'] = 'controlnet' if control_size is not None else 'image-to-image'
                job['has_source'] = True
                app.state.active_source = (job['id'], folder / 'source.png')
                source_data = None
                job['timings']['source'] = round(time.monotonic() - started, 3)
            else:
                job['mode'] = 'text-to-image'
            with render_lock_file() as lock:
                waiting = time.monotonic()
                await acquire_render_lock(lock, job)
                job['timings']['wait'] = round(time.monotonic() - waiting, 3)
                if retry or job.get('batch'):
                    await render_series(job, folder, lock, retry)
                else:
                    await render_attempt(job, folder, lock)
    except asyncio.CancelledError:
        job['state'] = 'cancelled'
        raise
    except SourceImageError as exc:
        job.update(state='error', message=str(exc))
    except AdmissionUnavailable:
        job.update(state='error', message='oMLX 交接保护未启用，请通过交接启动脚本重新启动 oMLX。')
    except HandoffConfigError as exc:
        job.update(state='error', message=str(exc))
    except LoraError as exc:
        logging.error('LoRA preparation failed: %s', exc)
        job.update(state='error', message=str(exc))
    except controlnet.WeightsError as exc:
        logging.warning('ControlNet weight check failed: %s', exc)
        job.update(state='error', message='Canny ControlNet 权重校验失败，请重新核对本地模型。')
    except Exception:
        logging.exception('Image generation failed')
        job.update(state='error', message='无法安全取得模型内存，或生图失败。请检查 oMLX 状态和运行日志。')
    finally:
        job['elapsed_seconds'] = round(time.monotonic() - started, 3)
        _finish_job(job)


async def analyze(job, request):
    try:
        with tempfile.TemporaryDirectory(prefix='z-image-vision-') as folder:
            if request.image_data is not None:
                job['state'] = 'preparing'
                decode = asyncio.create_task(asyncio.to_thread(
                    decode_source_image, request.image_data, Path(folder)))
                source_size, cancelled = await await_task_with_cancel(decode)
                if cancelled:
                    raise asyncio.CancelledError
                job['source_width'], job['source_height'] = source_size
                path = Path(folder) / 'source.png'
                job['has_source'] = True
                app.state.active_source = (job['id'], path)
            else:
                path = image_path(request.image_id, 'image.png')
                job['has_source'] = True
                app.state.active_source = (job['id'], path)
            with render_lock_file() as lock:
                await acquire_render_lock(lock, job)
                job['state'] = 'reviewing'
                result = await run_vision(path, request.question, request.review, lock)
            job.update(state='done', vision=result)
    except asyncio.CancelledError:
        job['state'] = 'cancelled'
        raise
    except SourceImageError as exc:
        job.update(state='error', message=str(exc))
    except AdmissionUnavailable:
        job.update(state='error', message='oMLX 交接保护未启用，请通过交接启动脚本重新启动 oMLX。')
    except HandoffConfigError as exc:
        job.update(state='error', message=str(exc))
    except TimeoutError:
        job.update(state='error', message='看图超时，请稍后重试。')
    except VisionError as exc:
        logging.warning('Vision task failed (job=%s, code=%s)', job.get('id'), exc.code)
        job.update(state='error', message=exc.user_message)
    except Exception as exc:
        logging.warning('Vision task failed (job=%s, type=%s)', job.get('id'), type(exc).__name__)
        job.update(state='error', message='看图失败，请检查视觉模型和内存交接状态。')
    finally:
        _clear_active_source(job['id'])
        job.pop('has_source', None)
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
        except httpx.ConnectError:
            logging.info('Local oMLX is not running; will retry restoring idle timeout when oMLX starts')
        except Exception:
            logging.exception('Will retry restoring the oMLX idle timeout before generation')
    app.state.worker = None
    app.state.submission = None
    app.state.clearing = False
    app.state.history_updating = False
    app.state.history_revision = 0
    app.state.job = None
    app.state.active_source = None
    app.state.control_lock = asyncio.Lock()
    app.state.preview_running = False
    app.state.pending_cancellations = {}
    app.state.terminal_jobs = {}
    yield
    worker = app.state.worker
    if worker and not worker.done():
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # Raw inputs may include non-JSON floats (e.g. 1e309) or an entire uploaded image.
    errors = [{key: error[key] for key in ('loc', 'type', 'msg')} for error in exc.errors()]
    return JSONResponse(status_code=422, content={'detail': errors})


class RequestBodyLimitMiddleware:
    def __init__(self, app, limit):
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send):
        if (scope['type'] != 'http' or not scope['path'].startswith('/api')
                or scope['method'] not in ('POST', 'PUT', 'PATCH')):
            await self.app(scope, receive, send)
            return

        length = None
        for name, value in scope.get('headers', []):
            if name.lower() == b'content-length':
                length = value.decode('latin-1')
        if length is not None and (not length.isdigit() or int(length) > self.limit):
            response = PlainTextResponse('Request body is too large', status_code=413)
            await response(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            chunk = message.get('body', b'')
            if len(chunk) > self.limit - len(body):
                response = PlainTextResponse('Request body is too large', status_code=413)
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
            return await receive()

        await self.app(scope, replay_body, send)


class LocalOnlyMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        path = scope.get('path', '')
        origin = None
        for name, value in scope.get('headers', []):
            if name.lower() == b'origin':
                origin = value.decode('latin-1')
        if origin and origin not in (f'http://127.0.0.1:{PORT}', f'http://localhost:{PORT}'):
            headers = {
                'Cross-Origin-Resource-Policy': 'same-origin',
                'X-Content-Type-Options': 'nosniff',
            }
            if path.startswith('/api'):
                headers['Cache-Control'] = 'no-store'
            response = PlainTextResponse('Local requests only', status_code=403, headers=headers)
            await response(scope, receive, send)
            return

        async def send_with_headers(message):
            if message['type'] == 'http.response.start':
                headers = [
                    (name, value) for name, value in message.get('headers', [])
                    if name.lower() not in (b'cross-origin-resource-policy', b'x-content-type-options')
                    and not (path.startswith('/api') and name.lower() == b'cache-control')
                ]
                headers.append((b'cross-origin-resource-policy', b'same-origin'))
                headers.append((b'x-content-type-options', b'nosniff'))
                if path.startswith('/api'):
                    headers.append((b'cache-control', b'no-store'))
                message = {**message, 'headers': headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


app.add_middleware(RequestBodyLimitMiddleware, limit=MAX_REQUEST_BYTES)
app.add_middleware(LocalOnlyMiddleware)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'])


@app.post('/api/canny-preview')
async def canny_preview(request: CannyPreviewRequest):
    if not canny_preview_available():
        raise HTTPException(503, '本地 OpenCV 不可用，无法生成 Canny 预览')
    if app.state.preview_running:
        raise HTTPException(429, '已有 Canny 预览正在处理，请稍后再试')
    app.state.preview_running = True
    stop = threading.Event()
    try:
        worker = asyncio.create_task(asyncio.to_thread(
            canny_preview_frames, request.image_data, request.width, request.height, stop))
        result, cancelled = await await_task_with_cancel(worker, on_cancel=stop.set)
        if cancelled:
            raise asyncio.CancelledError
        return result
    except PreviewUnavailable:
        raise HTTPException(503, '本地 OpenCV 不可用，无法生成 Canny 预览') from None
    except PreviewCancelled:
        raise asyncio.CancelledError
    except SourceImageError as exc:
        raise HTTPException(422, str(exc)) from None
    finally:
        app.state.preview_running = False


@app.get('/api/status')
async def status():
    job = app.state.job
    if job and job.get('mode') == 'vision':
        job = {key: value for key, value in job.items() if key != 'vision'}
    model = default_model()
    config = MODELS[model]
    loras = lora_status_entries()
    styles = default_loras(model, loras)
    return {'model': config['name'], 'precision': config['precision'], 'quantization': config['quantization'],
            'job': job,
            'default_model': model, 'default_lora': styles[0]['id'] if styles else None,
            'default_loras': styles, 'history_revision': app.state.history_revision,
            'models': {Z_IMAGE_MODEL: MODEL, KREA_MODEL: {**MODELS[KREA_MODEL], 'available': model == KREA_MODEL}},
            'loras': loras,
            'capabilities': {'image_to_image': True, 'controlnet_canny': canny_available(),
                             'canny_preview': canny_preview_available(),
                             'client_cancellation': True, 'history_revision': True,
                             'batch': True, 'prompt_tokens': True, 'gallery_index': True,
                             'vision': vision.installed(), 'vision_model': vision.MODEL}}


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
    record = await asyncio.to_thread(history_record, OUTPUT / image_id)
    if record is not None:
        if record.get('batch_id') == image_id:
            return await asyncio.to_thread(saved_batch_status, record)
        return record
    raise HTTPException(404, '找不到该任务')


def saved_batch_status(first):
    outcome = first.get('batch_outcome')
    ids = outcome.get('batch_ids') if isinstance(outcome, dict) else None
    if not isinstance(ids, list) or not ids or ids[0] != first['id'] or len(ids) > 8:
        raise HTTPException(409, '批次未正常结束，请在图库查看已保存的图片。')
    item = first
    for image_id in ids[1:]:
        if not isinstance(image_id, str) or not ID_PATTERN.fullmatch(image_id):
            raise HTTPException(409, '批次记录无效。')
        item = history_record(OUTPUT / image_id)
        if not item or item.get('batch_id') != first['id']:
            raise HTTPException(409, '批次图片已变更，请在图库查看剩余图片。')
    job = dict(item, id=first['id'])
    job.pop('batch_outcome', None)
    job.update(outcome)
    if job['state'] == 'done':
        job['result_id'] = ids[-1]
    return job


@app.get('/api/jobs/{image_id}/source.png')
def active_job_source(image_id: str):
    if not ID_PATTERN.fullmatch(image_id):
        raise HTTPException(404)
    job = app.state.job
    worker = app.state.worker
    active = getattr(app.state, 'active_source', None)
    if worker and not worker.done() and job and job['id'] == image_id and active and active[0] == image_id:
        path = active[1]
        if not path.is_symlink() and not path.parent.is_symlink() and path.is_file():
            return FileResponse(path, media_type='image/png')
    raise HTTPException(404)


def _worker_active():
    worker = app.state.worker
    return bool(worker and not worker.done())


def _active_job_protected_ids():
    if not _worker_active():
        return set()
    protected = set()
    job = app.state.job
    if isinstance(job, dict):
        protected.update(job.get('batch_ids', ()))
        for key in ('id', 'result_id', 'source_image_id'):
            value = job.get(key)
            if isinstance(value, str) and value:
                protected.add(value)
        if isinstance(job.get('first'), dict):
            value = job['first'].get('id')
            if isinstance(value, str) and value:
                protected.add(value)
    active_source = getattr(app.state, 'active_source', None)
    if (isinstance(active_source, tuple) and len(active_source) >= 2
            and isinstance(active_source[1], Path)
            and active_source[1].parent.parent == OUTPUT
            and ID_PATTERN.fullmatch(active_source[1].parent.name)):
        protected.add(active_source[1].parent.name)
    return protected


def require_history_idle():
    if app.state.clearing:
        raise HTTPException(409, '正在清除历史')
    if getattr(app.state, 'history_updating', False):
        raise HTTPException(409, '正在更新历史记录')


def require_idle():
    require_history_idle()
    if app.state.submission or _worker_active():
        raise HTTPException(409, '已有生图或看图任务正在运行')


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


def check_submission(settings):
    if settings.image_data is not None and len(settings.image_data) > ((MAX_SOURCE_BYTES + 2) // 3) * 4 + 64:
        raise HTTPException(413, '源图文件超过 12 MiB')
    purge_pending_cancellations()
    if settings.client_id and app.state.pending_cancellations.pop(settings.client_id, None) is not None:
        raise HTTPException(409, '任务已取消')
    require_idle()


@app.post('/api/vision', status_code=202)
async def start_vision(request: VisionRequest):
    async with app.state.control_lock:
        check_submission(request)
        if not vision.installed():
            raise HTTPException(503, '请先安装本地视觉模型')
        if request.image_id:
            image_path(request.image_id, 'image.png')
        job = dict(id=new_job_id(), state='queued', mode='vision', client_id=request.client_id,
                   created=int(time.time()), model=vision.MODEL,
                   review=request.review, question=request.question)
        if request.image_id:
            job['source_image_id'] = request.image_id
        app.state.job = job
        app.state.worker = asyncio.create_task(analyze(job, request))
        return job


async def prompt_usage(text, request):
    weights = CONTROLNET_WEIGHTS if request.control else model_weights(request.model)
    measure = prompt_budget.measure_krea if request.model == KREA_MODEL else prompt_budget.measure
    try:
        return await asyncio.to_thread(measure, weights, text)
    except FileNotFoundError:
        raise HTTPException(503, '未找到本地分词器，请检查模型文件。') from None
    except Exception:
        logging.exception('Failed to read the local prompt tokenizer')
        raise HTTPException(503, '本地分词器加载失败，请检查模型文件。') from None


@app.post('/api/tokens')
async def count_tokens(request: TokenRequest):
    try:
        entries = requested_loras(request)
    except LoraError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    text = effective_prompt(request.prompt, entries)
    usage = await prompt_usage(text, request)
    return {**usage, 'trigger_added': text != request.prompt}


async def validate_budget(prompt, fields, settings, label):
    usage = await prompt_usage(fields.get('effective_prompt', prompt), settings)
    if usage['remaining'] < 0:
        raise HTTPException(422, f"{label}连同模板共 {usage['tokens']} Token，超过 {usage['limit']} 上限。"
                            f"请缩短至少 {-usage['remaining']} Token，超出部分从「{usage['overflow']}」附近开始。")


@app.post('/api/generate', status_code=202)
async def start(settings: Settings):
    if settings.width * settings.height > MAX_OUTPUT_PIXELS:
        raise HTTPException(422, f'图片面积不能超过 {MAX_OUTPUT_PIXELS:,} 像素')
    # Keep in-flight cancellation distinct from the expiring pre-arrival markers.
    async with app.state.control_lock:
        check_submission(settings)
        if settings.control == 'canny' and not canny_available():
            raise HTTPException(503, 'Canny ControlNet 不可用，请检查本地 Union 2.1 Q4 权重和 mflux 的 OpenCV 支持。')
        submission = {'client_id': settings.client_id, 'cancelled': False}
        app.state.submission = submission
    try:
        lora_fields = await prepare_lora_request(settings, settings.prompt)
        if settings.model == KREA_MODEL and not krea_available():
            raise HTTPException(503, 'Krea 2 Turbo 不可用，请检查本地 Q4 权重和 mflux 命令。')
        await validate_budget(settings.prompt, lora_fields, settings, '提示词')
        retry = None
        if settings.retry_prompt:
            retry = await prepare_lora_request(settings, settings.retry_prompt)
            await validate_budget(settings.retry_prompt, retry, settings, '补画提示词')
            retry['prompt'] = settings.retry_prompt
            if settings.seed is None:
                retry['seed'] = secrets.randbits(32)
    except LoraError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    finally:
        app.state.submission = None
    # No await between releasing the reservation and publishing the worker.
    if submission['cancelled']:
        raise HTTPException(409, '任务已取消')
    private = {'image_data', 'lora', 'lora_scale', 'lora2', 'lora2_scale', 'retry_prompt'}
    if settings.control == 'canny':
        mode = 'controlnet'
    elif settings.image_data is not None:
        mode = 'image-to-image'
    else:
        mode = 'text-to-image'
    job = dict(id=new_job_id(), state='queued', step=0, created=int(time.time()), mode=mode,
               **settings.model_dump(exclude=private, exclude_none=True),
               **lora_fields)
    if settings.control == 'canny':
        job.pop('image_strength', None)
        job['control_model'] = controlnet.MODEL
        if settings.control_strength is None:
            job['control_strength'] = controlnet.STRENGTH
        if 'steps' not in settings.model_fields_set:
            job['steps'] = controlnet.STEPS
    if settings.seed is None:
        job['seed'] = secrets.randbits(32)
    if settings.batch:
        job.update(batch_id=job['id'], batch_index=1, batch_ids=[])
        job[settings.batch.field] = settings.batch.values[0]
    app.state.job = job
    app.state.worker = asyncio.create_task(generate(job, settings.image_data, retry))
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
        submission = app.state.submission
        if submission and submission['client_id'] == client_id:
            submission['cancelled'] = True
            return {'client_id': client_id, 'state': 'cancelled'}
        job = app.state.job
        worker = app.state.worker
        if job and job.get('client_id') == client_id and (not worker or worker.done()):
            return job
        if not job or job.get('client_id') != client_id:
            purge_terminal_jobs()
            for entry in reversed(app.state.terminal_jobs.values()):
                if entry['job'].get('client_id') == client_id:
                    return entry['job']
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


def history_record(folder):
    if folder.is_symlink() or not ID_PATTERN.fullmatch(folder.name):
        return None
    image = folder / 'image.png'
    params = folder / 'params.json'
    if not image.is_file() or image.is_symlink() or params.is_symlink() or not params.is_file():
        return None
    try:
        record = json.loads(params.read_text())
    except (OSError, ValueError):
        return None
    if isinstance(record, dict) and record.get('id') == folder.name:
        return record
    return None


@app.get('/api/templates')
def templates():
    fields = {'prompt', 'review_prompt', 'width', 'height', 'steps', 'seed', 'lora', 'lora_scale', 'lora2', 'lora2_scale'}
    presets = []
    for path in sorted((ROOT / 'script').glob('*/*.json')):
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, dict) or data.get('id') != path.stem:
                continue
            settings = Settings(model=data.get('model', Z_IMAGE_MODEL), **{key: data[key] for key in fields if key in data})
        except (OSError, ValueError):
            continue
        name = data.get('name')
        preset_fields = fields | {'model'} if 'model' in data else fields
        if not settings.lora2:
            preset_fields = preset_fields - {'lora2', 'lora2_scale'}
        presets.append(dict(settings.model_dump(include=preset_fields), mode='text-to-image',
                            name=name if isinstance(name, str) and name else path.stem))
    return presets


@lru_cache(maxsize=8192)
def history_summary(folder, version):
    record = history_record(folder)
    if record is not None:
        return {'id': folder.name, 'version': version, 'group': record.get('group'),
                'hidden': record.get('hidden') is True}


@app.get('/api/gallery')
def gallery(show: str = ''):
    # Keep the full group index small. Edits replace params.json atomically.
    entries = []
    for folder in sorted(OUTPUT.iterdir(), reverse=True):
        if not ID_PATTERN.fullmatch(folder.name) or folder.is_symlink():
            continue
        try:
            params = (folder / 'params.json').lstat()
            if not stat.S_ISREG(params.st_mode) or not stat.S_ISREG((folder / 'image.png').lstat().st_mode):
                continue
        except OSError:
            continue
        summary = history_summary(folder, f'{params.st_ino}-{params.st_ctime_ns}')
        if summary and (show == '1' or not summary['hidden']):
            entries.append(summary)
    return entries


@app.post('/api/history/page')
def history_page(page: HistoryPage):
    entries = (history_record(OUTPUT / image_id) for image_id in page.ids)
    return [item for item in entries if item and (page.show_hidden or item.get('hidden') is not True)]


@app.get('/api/history')
def history(show: str = '', limit: Annotated[int | None, Query(ge=1)] = None):
    records = []
    for folder in sorted(OUTPUT.iterdir(), reverse=True):
        record = history_record(folder)
        if record is not None and (show == '1' or record.get('hidden') is not True):
            records.append(record)
            if limit and len(records) >= limit:
                break
    return records


@app.get('/api/history/{image_id}')
def history_item(image_id: str):
    if not ID_PATTERN.fullmatch(image_id):
        raise HTTPException(404)
    record = history_record(OUTPUT / image_id)
    if record is None:
        raise HTTPException(404, '找不到该图片')
    return record


def update_history_records(ids, updates):
    records = {image_id: history_record(OUTPUT / image_id) for image_id in ids}
    if len(records) != len(ids) or any(record is None for record in records.values()):
        raise HTTPException(409, '历史记录已更新，请核对后再修改。')
    # Stage the batch first; each replacement is atomic for concurrent readers.
    with tempfile.TemporaryDirectory(dir=OUTPUT, prefix='.history-') as staging:
        for image_id, record in records.items():
            record.update(updates)
            if record.get('group') is None:
                record.pop('group', None)
            (Path(staging) / image_id).write_text(json.dumps(record, ensure_ascii=False, indent=2))
        for image_id in records:
            (Path(staging) / image_id).replace(OUTPUT / image_id / 'params.json')
    return records


@app.post('/api/history/update')
async def update_history(request: UpdateHistory):
    updates = request.model_dump(exclude={'ids'}, exclude_unset=True)
    async with app.state.control_lock:
        require_history_idle()
        job = app.state.job
        if _worker_active() and job and job.get('batch') and set(request.ids) & _active_job_protected_ids():
            raise HTTPException(409, '请在本批生成结束后修改图片分组或隐藏状态。')
        app.state.history_updating = True
    try:
        records, cancelled = await await_task_with_cancel(asyncio.create_task(asyncio.to_thread(
            update_history_records, request.ids, updates)))
        active_job = app.state.job if _worker_active() else None
        snapshots = [app.state.job, *(entry['job'] for entry in app.state.terminal_jobs.values())]
        for job in snapshots:
            if (not job or job is active_job or job.get('mode') == 'vision'
                    or job.get('state') != 'done'):
                continue
            record = records.get(job.get('result_id', job['id']))
            if record is None:
                continue
            for key in updates:
                if key in record:
                    job[key] = record[key]
                else:
                    job.pop(key, None)
        if cancelled:
            raise asyncio.CancelledError
        return {'updated': len(records)}
    except OSError:
        raise HTTPException(500, '未能更新全部记录，请刷新图库后重试。') from None
    finally:
        app.state.history_revision += 1
        app.state.history_updating = False


def trash_history(ids):
    records = {image_id: history_record(OUTPUT / image_id) for image_id in ids}
    if len(records) != len(ids) or any(record is None for record in records.values()):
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


def _job_references_deleted(job, deleted):
    if not job or job.get('mode') == 'vision':
        return False
    ids = list(job.get('batch_ids', ()))
    if job.get('state') == 'done':
        ids.extend((job['id'], job.get('result_id')))
    if isinstance(job.get('first'), dict):
        ids.append(job['first'].get('id'))
    return bool({image_id for image_id in ids if image_id} & deleted)


@app.post('/api/history/clear')
async def clear_history(request: ClearHistory):
    async with app.state.control_lock:
        require_history_idle()
        if set(request.ids) & _active_job_protected_ids():
            raise HTTPException(409, '选中的图片正关联当前运行中的任务，请待任务结束后再删除。')
        was_worker_active = _worker_active()
        app.state.clearing = True
    try:
        task = asyncio.create_task(asyncio.to_thread(trash_history, request.ids))
        _, cancelled = await await_task_with_cancel(task)
        if cancelled:
            raise asyncio.CancelledError
        return {'cleared': len(request.ids)}
    except (OSError, subprocess.SubprocessError):
        raise HTTPException(500, '部分记录未能移到废纸篓，请检查剩余记录后重试。') from None
    finally:
        deleted = {image_id for image_id in request.ids if not (OUTPUT / image_id).exists()}
        if not was_worker_active and not _worker_active() and _job_references_deleted(app.state.job, deleted):
            app.state.job = None
        for job_id, entry in list(app.state.terminal_jobs.items()):
            if _job_references_deleted(entry['job'], deleted):
                del app.state.terminal_jobs[job_id]
        app.state.history_revision += 1
        app.state.clearing = False


def image_path(image_id, filename):
    if not ID_PATTERN.fullmatch(image_id) or filename not in ('image.png', 'thumb.jpg'):
        raise HTTPException(404)
    path = OUTPUT / image_id / filename
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise HTTPException(404)
    return path


@app.get('/images/{image_id}/{filename}')
def image_file(image_id: str, filename: str):
    return FileResponse(image_path(image_id, filename))


# Overlap nearby hues deliberately. These are absence checks for vivid colors,
# not object detection or an exclusive partition of the palette.
HUE_BANDS = {
    '红': (243, 13), '橙': (10, 29), '金': (13, 40), '黄': (28, 49),
    '绿': (46, 120), '青': (113, 145), '蓝': (126, 181), '紫': (177, 220),
    '粉': (218, 10),
}


def color_coverage(image):
    hue, saturation, value = image.convert('RGB').convert('HSV').split()
    mask = ImageChops.multiply(
        saturation.point(lambda s: 255 if s >= 36 else 0),
        value.point(lambda v: 255 if v >= 64 else 0),
    )
    histogram = hue.histogram(mask)
    pixels = image.width * image.height
    coverage = {}
    for color, (low, high) in HUE_BANDS.items():
        if color == '粉':
            # Pink shares its hue with red. Exclude dark or fully saturated reds.
            pink = ImageChops.multiply(
                saturation.point(lambda s: 255 if 25 <= s <= 200 else 0),
                value.point(lambda v: 255 if v >= 145 else 0),
            )
            counts = hue.histogram(pink)
        else:
            counts = histogram
        if low > high:
            count = sum(counts[low:]) + sum(counts[:high + 1])
        else:
            count = sum(counts[low:high + 1])
        coverage[color] = round(100 * count / pixels, 3)
    return coverage


def region_colors(image, left, top, right, bottom):
    box = (image.width * left // 100, image.height * top // 100,
           (image.width * right + 99) // 100, (image.height * bottom + 99) // 100)
    return color_coverage(image.crop(box))


@app.get('/api/jobs/{image_id}/colors')
def image_colors(image_id: str, left: int = 0, top: int = 0, right: int = 100, bottom: int = 100):
    if not (0 <= left < right <= 100 and 0 <= top < bottom <= 100):
        raise HTTPException(422, '复核区域必须是 0 到 100 之间的左、上、右、下边界')
    path = image_path(image_id, 'image.png')
    try:
        with Image.open(path) as image:
            if image.width * image.height > MAX_OUTPUT_PIXELS:
                raise HTTPException(413, '复核图片过大')
            return {'id': image_id, 'coverage': region_colors(image, left, top, right, bottom)}
    except FileNotFoundError:
        raise HTTPException(404) from None


app.mount('/', StaticFiles(directory=ROOT / 'web', html=True))

if __name__ == '__main__':
    uvicorn.run(app, host='127.0.0.1', port=PORT, access_log=False)
