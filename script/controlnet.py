"""Pinned local MLX bundle for Studio's Canny ControlNet mode."""

import hashlib
import os
import stat
import subprocess
from collections import defaultdict


MODEL = 'z-image-turbo-controlnet-union-2-1-mflux-q4'
REVISION = 'f7a4ab9f5f96bf48ce5c3b9fc2ff626656bcd91b'
CLI = 'mflux-generate-z-image-controlnet'
BASE_MODEL = 'z-image-controlnet'
STEPS = 20
STRENGTH = 0.85
# Files consumed by mflux, with byte sizes and SHA-256 from the pinned bundle.
FILES = {
    'controlnet/0.safetensors': (2132330058, '6bd1b8af74547ac99112b744514bcd387f032ce3f247fdc323408775ef3a0739'),
    'controlnet/1.safetensors': (165970058, 'fa1d9ca56d4cdea0ba7e1c063ed782501c5c02bee454b17533e5090bc4e493ea'),
    'controlnet/model.safetensors.index.json': (47387, '6cd5de514a40f309bc148afead04d90c99301c3bf1d4ecb659e3cb82dcc50450'),
    'text_encoder/0.safetensors': (2135435241, 'cbe7be952826d18c877944892134ded97101ccc5060e0bc6ec5ce8f39dbcb4a4'),
    'text_encoder/1.safetensors': (127582075, '31b8f7b1b6b5edeb07832706c0b9738afea13238b2df7249dfbb84dbfba4e568'),
    'text_encoder/model.safetensors.index.json': (51332, 'b6745b5ae5082dffc92037d1da35299e318534ae2f6bfe7af98ca18bcf084ca1'),
    'tokenizer/chat_template.jinja': (4168, 'a55ee1b1660128b7098723e0abcd92caa0788061051c62d51cbe87d9cf1974d8'),
    'tokenizer/tokenizer.json': (11422650, 'be75606093db2094d7cd20f3c2f385c212750648bd6ea4fb2bf507a6a4c55506'),
    'tokenizer/tokenizer_config.json': (692, '1cc816812993bff176eb4f7495433b736f06fba9b6e7b05cac7b4a1780650c95'),
    'transformer/0.safetensors': (2140225820, '4291e1c188dd954fede46df4a39cab8ced044912a221b12408822aa325ece1c8'),
    'transformer/1.safetensors': (1323528823, 'ac7e6b69c17af6681e3dc1eae18dbb9e74273a394f4fa57ac826975512add055'),
    'transformer/model.safetensors.index.json': (61606, '9873f7431e979132196f3649804fede48e3bf8168daceb1741e116888ff52727'),
    'vae/0.safetensors': (164654177, '14d34067dc101ae39a9f2cabb0eef46969e987e17d3234fc5f55ae53cd0a0dc8'),
    'vae/model.safetensors.index.json': (17378, '1ae606332c077e62fe4ead574aaae07854303bd6bcfd2918535dfa327cc7fb44'),
}


class WeightsError(RuntimeError):
    pass


def check_layout(weights):
    if weights.is_symlink() or weights.parent.is_symlink():
        raise WeightsError('ControlNet model directory is a symlink')
    expected = defaultdict(set)
    for name in FILES:
        component, filename = name.split('/')
        expected[component].add(filename)
    for component, names in expected.items():
        folder = weights / component
        # Extra configs or shards can change which weights mflux loads.
        if folder.is_symlink() or {path.name for path in folder.iterdir() if path.name != '.DS_Store'} != names:
            raise WeightsError(f'Unexpected ControlNet model files in {component}')
    for name, (size, _) in FILES.items():
        info = (weights / name).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise WeightsError(f'Invalid ControlNet model file: {name}')


def installed(weights):
    try:
        check_layout(weights)
    except (OSError, WeightsError):
        return False
    return True


def check_weights(weights, cancelled=None):
    try:
        check_layout(weights)
        for name, (size, checksum) in FILES.items():
            descriptor = os.open(weights / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                    raise WeightsError(f'Invalid ControlNet model file: {name}')
                digest = hashlib.sha256()
                while chunk := source.read(4 * 1024 * 1024):
                    if cancelled is not None and cancelled.is_set():
                        return
                    digest.update(chunk)
                if digest.hexdigest() != checksum:
                    raise WeightsError(f'ControlNet model checksum mismatch: {name}')
    except OSError as exc:
        raise WeightsError('Cannot read local ControlNet model files') from exc


def snapshot(weights, local, cancelled):
    try:
        check_layout(weights)
        for name in FILES:
            if cancelled.is_set():
                return
            target = local / name
            target.parent.mkdir(parents=True, exist_ok=True)
            # APFS clones keep the verified files independent of the install directory.
            subprocess.run(['/bin/cp', '-cP', weights / name, target], check=True, timeout=30)
        check_weights(local, cancelled)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WeightsError('Cannot snapshot local ControlNet model files') from exc
