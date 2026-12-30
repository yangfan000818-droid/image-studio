"""Compatibility helpers for LoRA weight key names and safetensors headers."""

import json
import os
import re
import shutil
import struct
import tempfile
from pathlib import Path


_MAX_HEADER_BYTES = 64 * 1024 * 1024
_QKV_KEY = re.compile(
    r'^lora_unet_(layers|noise_refiner|context_refiner)_(\d+)_attention_qkv\.'
    r'(lora_up\.weight|lora_down\.weight|alpha)$'
)
_OUT_KEY = re.compile(
    r'^lora_unet_(layers|noise_refiner|context_refiner)_(\d+)_attention_out\.'
    r'(lora_up\.weight|lora_down\.weight|alpha)$'
)


def normalize_lora_key(key: str) -> str:
    match = _QKV_KEY.fullmatch(key)
    if match is not None:
        layer, block, suffix = match.groups()
        return f'diffusion_model.{layer}.{block}.attention.qkv.{suffix}'
    match = _OUT_KEY.fullmatch(key)
    if match is not None:
        layer, block, suffix = match.groups()
        return f'lora_unet_{layer}_{block}_attention_to_out_0.{suffix}'
    return key


def read_safetensors_header(path: Path) -> tuple[dict, int] | None:
    path = Path(path)
    try:
        with path.open('rb') as source:
            size = os.fstat(source.fileno()).st_size
            prefix = source.read(8)
            if len(prefix) != 8:
                return None
            (header_len,) = struct.unpack('<Q', prefix)
            if header_len == 0 or header_len > _MAX_HEADER_BYTES or 8 + header_len > size:
                return None
            raw = source.read(header_len)
    except OSError:
        return None
    if len(raw) != header_len:
        return None
    try:
        header = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(header, dict):
        return None
    return header, header_len


def normalize_safetensors_snapshot(path: Path) -> bool:
    path = Path(path)
    loaded = read_safetensors_header(path)
    if loaded is None:
        return False
    header, old_header_len = loaded
    if not any(key != '__metadata__' and normalize_lora_key(key) != key for key in header):
        return False
    new_header = {}
    for key, value in header.items():
        if key == '__metadata__':
            new_header[key] = value
            continue
        new_key = normalize_lora_key(key)
        if new_key in new_header or (new_key != key and new_key in header):
            raise ValueError(f'LoRA key collision: {key} -> {new_key}')
        new_header[new_key] = value
    encoded = json.dumps(new_header, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    encoded += b' ' * ((-len(encoded)) % 8)
    descriptor, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(struct.pack('<Q', len(encoded)))
            output.write(encoded)
            with path.open('rb') as source:
                source.seek(8 + old_header_len)
                shutil.copyfileobj(source, output)
            output.flush()
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
    return True


def unmatched_mflux_keys(path: Path, *, model='z-image-turbo', normalized: bool = True) -> list[str]:
    loaded = read_safetensors_header(path)
    if loaded is None:
        raise ValueError('Not a safetensors file')
    header, _ = loaded
    from mflux.models.common.lora.mapping.lora_loader import LoRALoader
    if model == 'krea-2':
        from mflux.models.krea2.weights.krea2_lora_mapping import Krea2LoRAMapping
        targets = Krea2LoRAMapping.get_mapping()
        normalized = False
    else:
        from mflux.models.z_image.weights.z_image_lora_mapping import ZImageLoRAMapping
        targets = ZImageLoRAMapping.get_mapping()
    pattern_mappings = LoRALoader._build_pattern_mappings(targets)
    unmatched = []
    for key in header:
        if key == '__metadata__':
            continue
        candidate = normalize_lora_key(key) if normalized else key
        if not any(
            LoRALoader._match_pattern(candidate, mapping.source_pattern) is not None
            for mapping in pattern_mappings
        ):
            unmatched.append(key)
    return sorted(unmatched)
