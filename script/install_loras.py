"""Install pinned Studio adapters, or check local files without accessing the network."""

import argparse
import asyncio
import hashlib
import os
import tempfile
import time

import httpx

from server import LORA_DIR, LORA_IDS, LoraError, load_lora_manifest, verify_lora
from script import lora_compat


def fetch_part(entry, output, digest):
    start = output.tell()
    end = min(start + 8 * 1024 * 1024, entry['size']) - 1
    headers = {'Range': f'bytes={start}-{end}', 'Accept-Encoding': 'identity'}
    with httpx.stream('GET', entry['url'], headers=headers, timeout=60, follow_redirects=True) as response:
        response.raise_for_status()
        if response.status_code == 206:
            expected = f'bytes {start}-{end}/{entry["size"]}'
            if response.headers.get('content-range') != expected:
                raise ValueError('服务器返回的下载区间不匹配')
        elif start or response.status_code != 200:
            raise ValueError('服务器未按请求续传')
        else:
            end = entry['size'] - 1
        for chunk in response.iter_bytes(1024 * 1024):
            if output.tell() + len(chunk) > end + 1:
                raise ValueError('下载超出清单范围')
            digest.update(chunk)
            output.write(chunk)
        if output.tell() != end + 1:
            raise httpx.RemoteProtocolError('下载提前结束')


def download(entry):
    target = LORA_DIR / entry['file']
    digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=LORA_DIR, prefix='.download-') as output:
        failures = 0
        while output.tell() < entry['size']:
            try:
                fetch_part(entry, output, digest)
                failures = 0
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in (408, 429, 500, 502, 503, 504):
                    raise
                if failures >= 3:
                    raise
                print(f'{entry["id"]} 从 {output.tell()} 字节重试', flush=True)
                time.sleep(2 ** failures)
                failures += 1
        if digest.hexdigest() != entry['sha256']:
            raise ValueError('下载文件的 SHA-256 与清单不符')
        output.flush()
        # Publish a complete file without overwriting an existing or concurrent install.
        os.link(output.name, target)


async def main():
    parser = argparse.ArgumentParser(description='安装或校验 Image Studio 本地 LoRA')
    parser.add_argument('--check', action='store_true', help='仅离线校验')
    parser.add_argument('ids', nargs='*', help='要处理的 LoRA ID，默认全部')
    args = parser.parse_args()
    manifest = load_lora_manifest()
    selected = args.ids or LORA_IDS
    for ident in selected:
        if ident not in manifest:
            parser.error(f'清单缺少有效条目 {ident}')
    if LORA_DIR.parent.is_symlink() or LORA_DIR.is_symlink():
        parser.error('请使用普通的 models/loras 目录')
    if not args.check:
        LORA_DIR.mkdir(parents=True, exist_ok=True)
    failed = False
    for ident in selected:
        entry = manifest[ident]
        try:
            if args.check or os.path.lexists(LORA_DIR / entry['file']):
                await verify_lora(entry)
            else:
                print(f'{ident} 下载中', flush=True)
                download(entry)
            try:
                unmatched = lora_compat.unmatched_mflux_keys(LORA_DIR / entry['file'], model=entry['model'])
            except ImportError:
                print(f'{ident} 文件校验通过，缺少 mflux 映射，未检查兼容性', flush=True)
                continue
            if unmatched:
                raise ValueError(f'存在 {len(unmatched)} 个不被 mflux 支持的权重键')
            print(f'{ident} 校验通过', flush=True)
        except (LoraError, OSError, ValueError, httpx.HTTPError) as exc:
            failed = True
            print(f'{ident} 失败，{exc}')
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
