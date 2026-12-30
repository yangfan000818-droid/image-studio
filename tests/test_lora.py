import asyncio
import contextlib
import hashlib
import json
import os
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import HTTPException
from PIL import Image
from pydantic import ValidationError

import server
from script import install_loras, lora_compat


def safetensors_bytes(tensors, metadata=None):
    header = {}
    if metadata is not None:
        header['__metadata__'] = metadata
    payload = bytearray()
    for key, data in tensors.items():
        start = len(payload)
        payload.extend(data)
        header[key] = {
            'dtype': 'F32', 'shape': [len(data) // 4],
            'data_offsets': [start, len(payload)],
        }
    encoded = json.dumps(header, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    encoded += b' ' * ((-len(encoded)) % 8)
    return struct.pack('<Q', len(encoded)) + encoded + bytes(payload)


class LoraTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.temp
        self.lora_dir = self.root / 'models/loras'
        self.enterContext(mock.patch.object(server, 'KREA_WEIGHTS', self.root / 'models/krea'))
        self.enterContext(mock.patch.object(server.prompt_budget, 'measure', return_value={'remaining': 500}))
        self.lora_dir.mkdir(parents=True)
        (self.root / 'script').mkdir()
        self.manifest = self.root / 'script/loras.json'
        self.output = self.root / 'output'
        self.output.mkdir()
        self.enterContext(mock.patch.object(server, 'ROOT', self.root))
        self.enterContext(mock.patch.object(server, 'LORA_DIR', self.lora_dir))
        self.enterContext(mock.patch.object(server, 'LORA_MANIFEST', self.manifest))
        self.enterContext(mock.patch.object(server, 'LORA_IDS', ('mj', 'xianxia', 'detail', 'character', 'anime')))
        self.enterContext(mock.patch.object(server, 'OUTPUT', self.output))
        server._LORA_HASH_CACHE.clear()
        self.addCleanup(server._LORA_HASH_CACHE.clear)
        state = server.app.state
        state.job = None
        state.worker = None
        state.submission = None
        state.clearing = False
        state.history_revision = 0
        state.control_lock = asyncio.Lock()
        state.pending_cancellations = {}
        state.terminal_jobs = {}

    def make_entry(self, ident='mj', content=b'fake-lora', **overrides):
        entry = {
            'id': ident,
            'name': f'{ident} name',
            'file': f'{ident}.safetensors',
            'scale': 0.6,
            'trigger': '',
            'hint': f'{ident} hint',
            'url': f'https://example.com/{ident}',
            'sha256': hashlib.sha256(content).hexdigest(),
            'size': len(content),
        }
        entry.update(overrides)
        return entry

    def write_lora(self, ident='mj', content=b'fake-lora', **overrides):
        path = self.lora_dir / f'{ident}.safetensors'
        path.write_bytes(content)
        return self.make_entry(ident, content, **overrides)

    def write_manifest(self, entries):
        self.manifest.write_text(json.dumps(entries, ensure_ascii=False), encoding='utf-8')

    async def submit(self, **kwargs):
        state = server.app.state
        state.job = None
        state.worker = None
        state.clearing = False

        async def fake_generate(job, source_data=None, retry=None):
            return None

        with mock.patch.object(server, 'generate', new=fake_generate):
            job = await server.start(server.Settings(**kwargs))
            worker = server.app.state.worker
            if worker:
                await worker
        return job

    async def assert_start_error(self, status, message, **kwargs):
        with self.assertRaises(HTTPException) as context:
            await self.submit(**kwargs)
        self.assertEqual(context.exception.status_code, status)
        self.assertIn(message, context.exception.detail)
        self.assertIsNone(server.app.state.job)

    async def test_status_lists_loras_without_paths_and_without_hashing(self):
        mj = self.write_lora('mj', b'mj-weights')
        missing = self.make_entry('xianxia', b'missing-weights')
        target = self.lora_dir / 'detail-real.safetensors'
        target.write_bytes(b'detail-weights')
        (self.lora_dir / 'detail.safetensors').symlink_to(target)
        detail = self.make_entry('detail', b'detail-weights')
        self.write_manifest([detail, missing, mj])

        with mock.patch.object(server, '_sha256_file', side_effect=AssertionError('status must not hash')):
            result = await server.status()

        self.assertEqual(result['loras'], [
            {'id': 'mj', 'model': 'z-image-turbo', 'name': 'mj name', 'scale': 0.6, 'trigger': '', 'hint': 'mj hint', 'available': True},
            {'id': 'xianxia', 'model': 'z-image-turbo', 'name': 'xianxia name', 'scale': 0.6, 'trigger': '',
             'hint': 'xianxia hint', 'available': False},
            {'id': 'detail', 'model': 'z-image-turbo', 'name': 'detail name', 'scale': 0.6, 'trigger': '',
             'hint': 'detail hint', 'available': False},
        ])
        for item in result['loras']:
            self.assertEqual(set(item), {'id', 'model', 'name', 'scale', 'trigger', 'hint', 'available'})

    def test_krea_requires_complete_weight_files(self):
        shard = self.root / '0.safetensors'
        with mock.patch.object(server, 'KREA_WEIGHTS', self.root), \
                mock.patch.object(server, 'KREA_FILES', {shard.name: 4}), \
                mock.patch.object(server.os, 'access', return_value=True):
            self.assertFalse(server.krea_available())
            shard.write_bytes(b'abc')
            self.assertFalse(server.krea_available())
            shard.write_bytes(b'abcd')
            self.assertTrue(server.krea_available())

    async def test_default_generation_matches_status_and_token_count_for_both_modes(self):
        self.enterContext(mock.patch.object(server, 'LORA_IDS', ('auroral-nostalgia', 'detail')))
        self.enterContext(mock.patch.object(server, 'krea_available', return_value=True))
        measure = self.enterContext(mock.patch.object(server.prompt_budget, 'measure_krea', return_value={'remaining': 900}))
        style = self.write_lora('auroral-nostalgia', model='krea-2', scale=1)
        self.write_manifest([style, self.write_lora('detail')])
        status = await server.status()
        self.assertEqual((status['default_model'], status['default_lora']), ('krea-2', 'auroral-nostalgia'))
        self.assertEqual((status['model'], status['precision'], status['quantization']), ('Krea 2 Turbo', 'Q4', 4))
        request = server.TokenRequest(prompt='boat')
        self.assertEqual((request.model, request.lora), ('krea-2', 'auroral-nostalgia'))
        await server.count_tokens(request)
        measure.assert_called_once_with(server.KREA_WEIGHTS, 'boat')
        for image, mode in [(None, 'text-to-image'), ('image', 'image-to-image')]:
            job = await self.submit(prompt='boat', image_data=image)
            self.assertEqual((job['mode'], job['model'], job['steps']), (mode, 'krea-2', 10))
            self.assertEqual((job['lora'], job['lora_scale']), ('auroral-nostalgia', 1))
        for options in ({'model': 'krea-2'}, {'lora': None}):
            job = await self.submit(prompt='boat', **options)
            self.assertEqual(job['model'], 'krea-2')
            self.assertNotIn('lora', job)
            self.assertIsNone(server.TokenRequest(prompt='boat', **options).lora)
        await self.assert_start_error(422, '必须同时指定 lora', prompt='boat', lora_scale=0.5)
        job = await self.submit(prompt='boat', lora='detail')
        self.assertEqual((job['model'], job['steps'], job['lora']), ('z-image-turbo', 9, 'detail'))
        with mock.patch.object(server, 'canny_available', return_value=True):
            job = await self.submit(prompt='boat', image_data='image', control='canny')
        self.assertEqual((job['model'], job['steps']), ('z-image-turbo', 20))
        self.assertNotIn('lora', job)

    async def test_krea_pair_defaults_tokens_and_explicit_single_styles(self):
        lumia, aurora = 'lumia-2-5d', 'auroral-nostalgia'
        self.enterContext(mock.patch.object(server, 'LORA_IDS', (aurora, lumia, 'detail')))
        self.enterContext(mock.patch.object(server, 'krea_available', return_value=True))
        measure = self.enterContext(mock.patch.object(server.prompt_budget, 'measure_krea', return_value={'remaining': 900}))
        self.write_manifest([self.write_lora(lumia, model='krea-2', scale=1, trigger='mj25dstyle'),
                             self.write_lora(aurora, model='krea-2', scale=1), self.write_lora('detail')])
        styles = [{'id': lumia, 'scale': 0.5}, {'id': aurora, 'scale': 0.5}]
        status = await server.status()
        self.assertEqual((status['default_lora'], status['default_loras']), (lumia, styles))
        await server.count_tokens(server.TokenRequest(prompt='boat'))
        measure.assert_called_once_with(server.KREA_WEIGHTS, 'mj25dstyle boat')
        for image in (None, 'source'):
            job = await self.submit(prompt='boat', image_data=image, review_prompt='sail', retry_prompt='yacht')
            self.assertEqual((job['lora'], job['lora_scale'], job['lora2'], job['lora2_scale']), (lumia, 0.5, aurora, 0.5))
            self.assertEqual(job['effective_prompt'], 'mj25dstyle boat')
            measure.assert_called_with(server.KREA_WEIGHTS, 'mj25dstyle yacht')
        for ident in (lumia, aurora):
            single = await self.submit(prompt='boat', lora=ident)
            self.assertEqual((single['lora'], single['lora_scale']), (ident, 1))
            self.assertNotIn('lora2', single)
        reverse = await self.submit(prompt='mj25dstyle boat', lora=aurora, lora2=lumia)
        self.assertEqual((reverse['lora_scale'], reverse['lora2_scale']), (0.5, 0.5))
        self.assertNotIn('effective_prompt', reverse)
        for options in ({'lora2': aurora}, {'lora2_scale': 0.5}, {'lora': lumia, 'lora2': lumia},
                        {'lora': lumia, 'lora2': aurora, 'lora2_scale': 0}, {'lora': 'detail', 'lora2': aurora}):
            with self.assertRaises(ValidationError):
                server.Settings(prompt='boat', **options)
        await self.assert_start_error(422, '仅适用于', prompt='boat', lora=lumia, lora2='detail')
        (self.lora_dir / f'{aurora}.safetensors').unlink()
        self.assertEqual((await server.status())['default_loras'], [{'id': lumia, 'scale': 1}])
        self.assertNotIn('lora2', await self.submit(prompt='boat'))
        await self.assert_start_error(409, '未安装', prompt='boat', lora=lumia, lora2=aurora)

    async def test_default_falls_back_when_optional_weights_are_missing(self):
        self.enterContext(mock.patch.object(server, 'LORA_IDS', ('auroral-nostalgia',)))
        self.write_manifest([self.make_entry('auroral-nostalgia', model='krea-2', scale=1)])
        self.enterContext(mock.patch.object(server.prompt_budget, 'measure_krea', return_value={'limit': 1024}))
        self.enterContext(mock.patch.object(server.prompt_budget, 'measure', return_value={'limit': 512}))
        for available, expected, limit in [(True, 'krea-2', 1024), (False, 'z-image-turbo', 512)]:
            with mock.patch.object(server, 'krea_available', return_value=available):
                status = await server.status()
                settings = server.Settings(prompt='boat')
                self.assertEqual((status['default_model'], status['default_lora']), (expected, None))
                self.assertEqual((settings.model, settings.lora), (expected, None))
                result = await server.count_tokens(server.TokenRequest(prompt='boat'))
                self.assertEqual(result['limit'], limit)

    async def test_krea_routes_only_compatible_styles_and_uses_its_own_budget(self):
        self.write_manifest([self.write_lora('mj', model='krea-2', scale=1), self.write_lora('detail')])
        for model, lora in [('krea-2', 'detail'), ('z-image-turbo', 'mj')]:
            await self.assert_start_error(422, '仅适用于', model=model, prompt='boat', lora=lora)
            with self.assertRaises(HTTPException) as error:
                await server.count_tokens(server.TokenRequest(model=model, prompt='boat', lora=lora))
            self.assertEqual(error.exception.status_code, 422)
        for request in (server.TokenRequest, server.Settings):
            with self.assertRaisesRegex(ValidationError, 'Canny'):
                request(prompt='boat', model='krea-2', control='canny')
        with mock.patch.object(server, 'krea_available', return_value=False):
            await self.assert_start_error(503, 'Krea 2', prompt='boat', model='krea-2')
            self.assertEqual((await self.submit(prompt='boat'))['steps'], 9)
        with mock.patch.object(server, 'krea_available', return_value=True), \
                mock.patch.object(server.prompt_budget, 'measure_krea', return_value={'remaining': 900}) as measure:
            job = await self.submit(prompt='boat', model='krea-2', lora='mj', review_prompt='sail', retry_prompt='yacht')
            self.assertEqual((job['model'], job['steps'], job['lora_scale']), ('krea-2', 10, 1))
            self.assertEqual(measure.call_args_list, [mock.call(server.KREA_WEIGHTS, 'boat'),
                                                      mock.call(server.KREA_WEIGHTS, 'yacht')])
            self.assertEqual((await self.submit(prompt='boat', model='krea-2', steps=8))['steps'], 8)
        call = await self.render_with_mock_process(model='krea-2', lora='mj', lora_scale=1)
        self.assertEqual(Path(call.args[0]).name, 'mflux-generate-krea2')
        self.assertEqual(call.args[call.args.index('--model') + 1], str(server.KREA_WEIGHTS))
        self.assertEqual(call.args[call.args.index('--base-model') + 1], 'krea-2')
        self.assertEqual(call.args[call.args.index('--scheduler') + 1], 'euler')
        self.assertEqual(call.args[call.args.index('--guidance') + 1], '1.0')
        self.assertIn('--no-bake-lora', call.args)

    async def test_manifest_validation_skips_invalid_entries(self):
        good = self.write_lora('mj')
        bad_id = self.make_entry('unknown')
        extra_key = {**self.make_entry('xianxia'), 'extra': True}
        wrong_file = self.make_entry('detail', file='other.safetensors')
        uppercase_sha = self.make_entry('anime', sha256='A' * 64)
        bad_scale = self.make_entry('character', scale=2)
        self.write_manifest([good, bad_id, extra_key, wrong_file, uppercase_sha, bad_scale])

        result = await server.status()
        self.assertEqual([item['id'] for item in result['loras']], ['mj'])

        self.manifest.write_text('{not json', encoding='utf-8')
        result = await server.status()
        self.assertEqual(result['loras'], [])

    async def test_missing_manifest_allows_base_generation(self):
        job = await self.submit(prompt='a cat')
        self.assertEqual(job['prompt'], 'a cat')
        self.assertNotIn('lora', job)
        self.assertNotIn('lora_scale', job)
        self.assertNotIn('effective_prompt', job)
        result = await server.status()
        self.assertEqual(result['loras'], [])
        await self.assert_start_error(422, '尚未配置 LoRA 清单', prompt='a cat', lora='mj')

    async def test_download_resumes_at_verified_range_and_publishes_only_complete_files(self):
        entry = self.make_entry()
        request = httpx.Request('GET', entry['url'])
        interrupted = httpx.Response(206, request=request, content=b'fake',
                                     headers={'content-range': 'bytes 0-8/9'})
        resumed = httpx.Response(206, request=request, content=b'-lora',
                                 headers={'content-range': 'bytes 4-8/9'})
        with mock.patch.object(install_loras, 'LORA_DIR', self.lora_dir), \
                mock.patch.object(httpx, 'stream') as stream, mock.patch.object(install_loras.time, 'sleep'):
            stream.return_value.__enter__.side_effect = [interrupted, resumed, interrupted, resumed]
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                install_loras.download({**entry, 'sha256': '0' * 64})
            self.assertEqual(list(self.lora_dir.iterdir()), [])
            install_loras.download(entry)
            self.assertEqual(stream.call_args.kwargs['headers']['Range'], 'bytes=4-8')
            self.assertEqual((self.lora_dir / entry['file']).read_bytes(), b'fake-lora')

    async def test_lora_request_validation_rejects_bad_ids_and_scales(self):
        self.write_manifest([self.write_lora('mj')])
        await self.assert_start_error(422, '不能填写本地路径或 URL', prompt='a cat', lora='../mj')
        await self.assert_start_error(422, '不能填写本地路径或 URL', prompt='a cat', lora='https://example.com/mj')
        await self.assert_start_error(422, '未知或未注册的 LoRA', prompt='a cat', lora='nope')
        await self.assert_start_error(422, '必须同时指定 lora', prompt='a cat', lora_scale=0.5)
        await self.assert_start_error(422, '强度必须大于 0', prompt='a cat', lora='mj', lora_scale=0)
        for value in (True, '0.5', 1.6, float('nan'), float('inf')):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                server.Settings(prompt='a cat', lora='mj', lora_scale=value)

        job = await self.submit(prompt='a cat', lora='mj', lora_scale=1)
        self.assertEqual(job['lora'], 'mj')
        self.assertEqual(job['lora_scale'], 1.0)

    async def test_overflowing_scale_returns_http_422(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                     base_url='http://127.0.0.1') as client:
            for value in ('1e309', '-1e309', 'NaN', 'Infinity'):
                response = await client.post('/api/generate', headers={'Content-Type': 'application/json'},
                                             content='{"prompt":"cat","lora":"mj","lora_scale":' + value + '}')
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()['detail'][0]['loc'][-1], 'lora_scale')

    async def test_client_cancel_survives_slow_hash_and_prevents_render(self):
        self.write_manifest([self.write_lora()])
        settings = server.Settings(prompt='cat', lora='mj', client_id='a' * 32)
        started = asyncio.Event()
        proceed = asyncio.Event()

        async def delayed_check(entry):
            started.set()
            await proceed.wait()

        with mock.patch.object(server, 'verify_lora', side_effect=delayed_check), \
                mock.patch.object(server, 'generate') as generate, \
                mock.patch.object(server, 'CLIENT_CANCEL_TTL', 0):
            task = asyncio.create_task(server.start(settings))
            await asyncio.wait_for(started.wait(), 1)
            with self.assertRaises(HTTPException) as occupied:
                await server.start(server.Settings(prompt='dog'))
            self.assertEqual(occupied.exception.status_code, 409)
            result = await server.cancel_by_client(settings.client_id)
            self.assertEqual(result['state'], 'cancelled')
            server.purge_pending_cancellations()
            proceed.set()
            with self.assertRaises(HTTPException) as cancelled:
                await task
            self.assertEqual(cancelled.exception.status_code, 409)
            self.assertIsNone(server.app.state.submission)
            generate.assert_not_called()

    async def test_lora_scale_default_override_and_trigger_metadata(self):
        self.write_manifest([self.write_lora('mj', trigger='MJSTYLE', scale=0.6)])

        job = await self.submit(prompt='a cat', lora='mj')
        self.assertEqual(job['prompt'], 'a cat')
        self.assertEqual(job['effective_prompt'], 'MJSTYLE a cat')
        self.assertEqual((job['lora'], job['lora_scale']), ('mj', 0.6))

        job = await self.submit(prompt='MJSTYLE a cat', lora='mj', lora_scale=1.25)
        self.assertEqual(job['prompt'], 'MJSTYLE a cat')
        self.assertNotIn('effective_prompt', job)
        self.assertEqual(job['lora_scale'], 1.25)

        self.write_manifest([self.write_lora('mj', trigger='TRIGGER')])
        job = await self.submit(prompt='x' * 2992, lora='mj')
        self.assertEqual(len(job['effective_prompt']), 3000)
        await self.assert_start_error(422, '超过 3000 字符', prompt='x' * 2993, lora='mj')

        self.write_manifest([self.write_lora('mj', trigger='')])
        job = await self.submit(prompt='a cat', lora='mj')
        self.assertNotIn('effective_prompt', job)

    async def test_hash_verification_runs_in_worker_thread_and_is_cached(self):
        self.write_manifest([self.write_lora('mj', b'weights')])
        real_hash = server._sha256_file
        thread_ids = []

        def hash_spy(path, size):
            thread_ids.append(threading.get_ident())
            return real_hash(path, size)

        with mock.patch.object(server, '_sha256_file', side_effect=hash_spy) as hasher:
            await self.submit(prompt='a cat', lora='mj')
            await self.submit(prompt='a cat', lora='mj')
            await server.status()

        self.assertEqual(hasher.call_count, 1)
        self.assertNotEqual(thread_ids[0], threading.get_ident())

    async def test_hash_rejections_and_cache_invalidation(self):
        path = self.lora_dir / 'mj.safetensors'
        path.write_bytes(b'weights')
        self.write_manifest([self.make_entry('mj', b'weights', size=99)])
        await self.assert_start_error(409, '大小与清单不符', prompt='a cat', lora='mj')

        self.write_manifest([self.make_entry('mj', b'weights', sha256='0' * 64)])
        await self.assert_start_error(409, 'SHA-256 与清单不符', prompt='a cat', lora='mj')

        self.write_manifest([self.make_entry('mj', b'weights')])
        await self.submit(prompt='a cat', lora='mj')
        path.write_bytes(b'changed')
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        await self.assert_start_error(409, 'SHA-256 与清单不符', prompt='a cat', lora='mj')

    async def test_symlink_file_and_directory_are_rejected(self):
        target = self.lora_dir / 'target.safetensors'
        target.write_bytes(b'weights')
        (self.lora_dir / 'mj.safetensors').symlink_to(target)
        self.write_manifest([self.make_entry('mj', b'weights')])
        await self.assert_start_error(409, '不是普通本地文件', prompt='a cat', lora='mj')

        real_dir = self.root / 'real-loras'
        self.lora_dir.rename(real_dir)
        self.lora_dir.symlink_to(real_dir)
        await self.assert_start_error(409, '路径包含符号链接', prompt='a cat', lora='mj')

    async def test_save_image_records_lora_metadata_and_history_roundtrip(self):
        def save_job(image_id, **extra):
            folder = Path(tempfile.mkdtemp(dir=self.output, prefix='.generating-'))
            Image.new('RGB', (16, 16)).save(folder / 'image.png')
            job = {
                'id': image_id, 'state': 'queued', 'step': 0, 'prompt': 'a cat',
                'width': 16, 'height': 16, 'steps': 9, 'seed': 1,
                'mode': 'text-to-image', 'model': 'z-image-turbo', **extra,
            }
            server.save_image(folder, job)
            return job

        lora_job = save_job('20260101-000000-aaaaaaaa', lora='mj', lora_scale=0.6,
                            effective_prompt='MJSTYLE a cat')
        base_job = save_job('20260101-000001-bbbbbbbb')

        params = json.loads((self.output / lora_job['id'] / 'params.json').read_text())
        self.assertEqual(params['prompt'], 'a cat')
        self.assertEqual(params['effective_prompt'], 'MJSTYLE a cat')
        self.assertEqual((params['lora'], params['lora_scale']), ('mj', 0.6))
        self.assertEqual(params['state'], 'done')

        base_params = json.loads((self.output / base_job['id'] / 'params.json').read_text())
        self.assertNotIn('lora', base_params)
        self.assertNotIn('lora_scale', base_params)

        records = {record['id']: record for record in server.history()}
        self.assertEqual(records[lora_job['id']]['lora'], 'mj')
        self.assertEqual(records[base_job['id']]['prompt'], 'a cat')

    async def test_private_snapshot_survives_source_replacement(self):
        entry = self.write_lora()
        self.write_manifest([entry])
        source = self.lora_dir / entry['file']
        job = await self.submit(prompt='cat', lora='mj')
        folder = Path(tempfile.mkdtemp(dir=self.temp))
        snapshot, _ = await server.prepare_lora_job(job, folder)
        self.assertEqual(snapshot.parent, folder)
        self.assertNotEqual(snapshot.stat().st_ino, source.stat().st_ino)
        source.write_bytes(b'bad-lora!')
        self.assertEqual(snapshot.read_bytes(), b'fake-lora')
        with self.assertRaisesRegex(server.LoraError, 'SHA-256'):
            await server.prepare_lora_job(job, Path(tempfile.mkdtemp(dir=self.temp)))
        source.unlink()
        source.symlink_to(self.manifest)
        self.assertEqual(snapshot.read_bytes(), b'fake-lora')
        with self.assertRaises(server.LoraError):
            await server.prepare_lora_job(job, Path(tempfile.mkdtemp(dir=self.temp)))

    async def test_snapshot_normalizes_kohya_attention_keys_and_preserves_payload(self):
        tensors = {
            'lora_unet_layers_0_attention_qkv.lora_up.weight': b'\x01\x02\x03\x04' * 4,
            'lora_unet_layers_0_attention_qkv.lora_down.weight': b'\x05\x06\x07\x08' * 4,
            'lora_unet_layers_0_attention_qkv.alpha': b'\x09' * 8,
            'lora_unet_layers_0_attention_out.lora_up.weight': b'\x0a' * 16,
            'lora_unet_layers_0_attention_out.lora_down.weight': b'\x0b' * 16,
            'lora_unet_layers_0_attention_out.alpha': b'\x0c' * 4,
        }
        content = safetensors_bytes(tensors, metadata={'ss_network_dim': '32'})
        entry = self.write_lora('ob-portrait', content)
        source = self.lora_dir / entry['file']
        snapshot = await asyncio.to_thread(
            server.snapshot_lora, entry, Path(tempfile.mkdtemp(dir=self.temp)))
        self.assertEqual(source.read_bytes(), content)
        old_header_len = struct.unpack('<Q', content[:8])[0]
        new_bytes = snapshot.read_bytes()
        new_header_len = struct.unpack('<Q', new_bytes[:8])[0]
        self.assertEqual(new_header_len % 8, 0)
        self.assertEqual(new_bytes[8 + new_header_len:], content[8 + old_header_len:])
        header, _ = lora_compat.read_safetensors_header(snapshot)
        self.assertEqual(header['__metadata__'], {'ss_network_dim': '32'})
        for key in (
                'diffusion_model.layers.0.attention.qkv.alpha',
                'diffusion_model.layers.0.attention.qkv.lora_down.weight',
                'diffusion_model.layers.0.attention.qkv.lora_up.weight',
                'lora_unet_layers_0_attention_to_out_0.alpha',
                'lora_unet_layers_0_attention_to_out_0.lora_down.weight',
                'lora_unet_layers_0_attention_to_out_0.lora_up.weight'):
            self.assertIn(key, header)
        unmatched_normalized, unmatched_raw, snapshot_normalized, snapshot_raw = await asyncio.to_thread(
            lambda: (
                lora_compat.unmatched_mflux_keys(source, normalized=True),
                lora_compat.unmatched_mflux_keys(source, normalized=False),
                lora_compat.unmatched_mflux_keys(snapshot, normalized=True),
                lora_compat.unmatched_mflux_keys(snapshot, normalized=False),
            ))
        self.assertEqual(unmatched_normalized, [])
        self.assertEqual(snapshot_normalized, [])
        self.assertNotEqual(unmatched_raw, [])
        self.assertEqual(snapshot_raw, [])

    async def test_snapshot_leaves_compatible_and_non_safetensors_files_untouched(self):
        compatible = safetensors_bytes({
            'diffusion_model.layers.0.attention.qkv.alpha': b'\x01' * 4,
            'diffusion_model.layers.0.attention.qkv.lora_up.weight': b'\x02' * 16,
            'diffusion_model.layers.0.attention.qkv.lora_down.weight': b'\x03' * 16,
            'lora_unet_layers_0_attention_to_out_0.alpha': b'\x04' * 4,
            'lora_unet_layers_0_attention_to_out_0.lora_up.weight': b'\x05' * 16,
            'lora_unet_layers_0_attention_to_out_0.lora_down.weight': b'\x06' * 16,
        })
        for name, content in (('compatible.safetensors', compatible), ('fake.safetensors', b'fake-lora')):
            with self.subTest(name=name):
                path = self.lora_dir / name
                path.write_bytes(content)
                before = path.stat()
                self.assertFalse(lora_compat.normalize_safetensors_snapshot(path))
                after = path.stat()
                self.assertEqual(path.read_bytes(), content)
                self.assertEqual((after.st_ino, after.st_mtime_ns),
                                 (before.st_ino, before.st_mtime_ns))

    async def test_snapshot_rejects_normalized_lora_key_collision(self):
        content = safetensors_bytes({
            'lora_unet_layers_0_attention_qkv.alpha': b'\x01' * 4,
            'diffusion_model.layers.0.attention.qkv.alpha': b'\x02' * 4,
        })
        entry = self.write_lora('mj', content)
        folder = Path(tempfile.mkdtemp(dir=self.temp))
        with self.assertRaises(server.LoraError) as caught:
            server.snapshot_lora(entry, folder)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(str(caught.exception), 'LoRA 权重格式不兼容：mj name')
        with self.assertRaisesRegex(ValueError, 'LoRA key collision'):
            lora_compat.normalize_safetensors_snapshot(self.lora_dir / 'mj.safetensors')

    async def test_installed_lora_weights_match_mflux_after_normalization(self):
        root = Path(__file__).resolve().parents[1]
        manifest = root / 'script' / 'loras.json'
        loras = root / 'models' / 'loras'
        if not manifest.is_file() or not loras.is_dir():
            self.skipTest('local LoRA weights are not installed')
        entries = json.loads(manifest.read_text(encoding='utf-8'))
        installed = [item for item in entries if (loras / item['file']).is_file()]
        if not installed:
            self.skipTest('local LoRA weights are not installed')
        for item in installed:
            with self.subTest(lora=item['id']):
                try:
                    unmatched = await asyncio.to_thread(
                        lora_compat.unmatched_mflux_keys,
                        loras / item['file'], model=item.get('model', server.Z_IMAGE_MODEL), normalized=True)
                except ImportError:
                    self.skipTest('mflux is not installed')
                self.assertEqual(unmatched, [])

    async def render_with_mock_process(self, stdout_chunks=None, **settings):
        folder = Path(tempfile.mkdtemp(dir=self.temp))
        (folder / 'image.png').write_bytes(b'png')
        job = {
            'model': 'z-image-turbo', 'prompt': 'a cat', 'width': 512, 'height': 512,
            'steps': 9, 'seed': 1, 'mode': 'text-to-image', **settings,
        }
        proc = mock.Mock()
        proc.stdin.drain = mock.AsyncMock()
        proc.stdout.read = mock.AsyncMock(
            side_effect=stdout_chunks or [b'1/9 [00:01]', b''])
        proc.wait = mock.AsyncMock(return_value=0)
        spawn = mock.AsyncMock(return_value=proc)
        with (self.temp / 'render.lock').open('a+') as lock, \
                mock.patch.object(server.asyncio, 'create_subprocess_exec', new=spawn), \
                mock.patch.object(server, 'cleanup_process_group', new=mock.AsyncMock()):
            await server.render(job, folder, lock)
            self.assertEqual(spawn.call_args.kwargs['pass_fds'], (lock.fileno(),))
        self.assertEqual(job['step'], 9)
        proc.stdin.write.assert_called_once_with(job.get('effective_prompt', job['prompt']).encode())
        return spawn.call_args

    async def test_render_passes_lora_to_low_ram_offline_subprocess(self):
        self.write_manifest([self.write_lora('mj', b'weights', trigger='MJSTYLE')])
        call = await self.render_with_mock_process(
            effective_prompt='MJSTYLE a cat', lora='mj', lora_scale=0.75,
            mode='image-to-image', image_strength=0.5)
        args = call.args
        self.assertIn('--low-ram', args)
        self.assertIn('--no-bake-lora', args)
        self.assertEqual(args[args.index('--image') + 2], '0.5')
        lora_index = args.index('--lora')
        snapshot = Path(args[lora_index + 1])
        self.assertEqual(snapshot, Path(args[args.index('--output') + 1]).parent / 'mj.safetensors')
        self.assertFalse(snapshot.exists())
        self.assertEqual(args[lora_index + 2], '0.75')
        self.assertEqual(call.kwargs['env']['HF_HUB_OFFLINE'], '1')
        self.assertEqual(call.kwargs['env']['TRANSFORMERS_OFFLINE'], '1')

    async def test_batch_reuses_one_private_lora_snapshot_until_last_process_exits(self):
        self.write_manifest([self.write_lora('mj', b'weights', trigger='MJSTYLE')])
        calls = []

        @contextlib.asynccontextmanager
        async def process(args, lock):
            index = args.index('--lora')
            path = Path(args[index + 1])
            self.assertEqual(path.read_bytes(), b'weights')
            calls.append((path, float(args[index + 2])))
            Image.new('RGB', (512, 512)).save(args[args.index('--output') + 1])
            proc = mock.Mock()
            proc.stdin.drain = mock.AsyncMock()
            proc.stdout.read = mock.AsyncMock(return_value=b'')
            proc.wait = mock.AsyncMock(return_value=0)
            yield proc
            proc.stdin.write.assert_called_once_with(b'MJSTYLE boat')

        with mock.patch.object(server, 'OMLX', self.root), \
                mock.patch.object(server, 'acquire_render_lock'), \
                mock.patch.object(server, 'model_process', process), \
                mock.patch.object(server, 'snapshot_lora', wraps=server.snapshot_lora) as snapshot:
            job = await server.start(server.Settings(
                prompt='boat', width=512, height=512, lora='mj',
                batch={'field': 'lora_scale', 'values': [0.5, 0.8]}))
            await server.app.state.worker
        self.assertEqual(job['state'], 'done')
        snapshot.assert_called_once()
        self.assertEqual([scale for _, scale in calls], [0.5, 0.8])
        self.assertEqual(calls[0][0], calls[1][0])
        self.assertFalse(calls[0][0].exists())
        self.assertFalse(list(self.output.rglob('*.safetensors')))

    async def test_dual_lora_batch_keeps_both_verified_snapshots_and_records(self):
        lumia, aurora = 'lumia-2-5d', 'auroral-nostalgia'
        self.enterContext(mock.patch.object(server, 'LORA_IDS', (aurora, lumia)))
        self.enterContext(mock.patch.object(server, 'krea_available', return_value=True))
        self.enterContext(mock.patch.object(server.prompt_budget, 'measure_krea', return_value={'remaining': 900}))
        self.write_manifest([self.write_lora(lumia, b'first', model='krea-2', trigger='mj25dstyle'),
                             self.write_lora(aurora, b'second', model='krea-2')])
        calls = []

        @contextlib.asynccontextmanager
        async def process(args, lock):
            self.assertEqual(args.count('--no-bake-lora'), 1)
            pairs = [(Path(args[i + 1]).read_bytes(), float(args[i + 2]))
                     for i, arg in enumerate(args) if arg == '--lora']
            calls.append(pairs)
            Image.new('RGB', (512, 512)).save(args[args.index('--output') + 1])
            proc = mock.Mock()
            proc.stdin.drain = mock.AsyncMock()
            proc.stdout.read = mock.AsyncMock(return_value=b'')
            proc.wait = mock.AsyncMock(return_value=0)
            yield proc
            proc.stdin.write.assert_called_once_with(b'mj25dstyle boat')

        with mock.patch.object(server, 'OMLX', self.root), mock.patch.object(server, 'acquire_render_lock'), \
                mock.patch.object(server, 'model_process', process), \
                mock.patch.object(server, 'snapshot_lora', wraps=server.snapshot_lora) as snapshot:
            job = await server.start(server.Settings(prompt='boat', width=512, height=512,
                                                     batch={'field': 'lora_scale', 'values': [0.8, 1.0]}))
            await server.app.state.worker
        self.assertEqual(job['state'], 'done')
        self.assertEqual(snapshot.call_count, 2)
        self.assertEqual(calls, [[(b'first', 0.8), (b'second', 0.5)], [(b'first', 1), (b'second', 0.5)]])
        for ident, scale in zip(job['batch_ids'], (0.8, 1)):
            record = server.history_record(self.output / ident)
            self.assertEqual((record['lora'], record['lora_scale'], record['lora2'], record['lora2_scale']),
                             (lumia, scale, aurora, 0.5))
        self.assertFalse(list(self.output.rglob('*.safetensors')))

    async def test_base_render_does_not_pass_lora(self):
        call = await self.render_with_mock_process()
        self.assertNotIn('--lora', call.args)
        self.assertNotIn('--no-bake-lora', call.args)
        self.assertNotIn('--image', call.args)

    async def test_render_warns_on_unmatched_lora_keys_without_leaking_prompt(self):
        secret = 'SECRET_PROMPT_9b1f'
        self.write_manifest([self.write_lora('mj', b'weights')])
        output = (
            f'Applied to 18 layers (50/54 keys matched) prompt={secret}\n'.encode()
            + b'   \xe2\x9a\xa0\xef\xb8\x8f  4 unmatched keys in LoRA file:\n'
            + b'      - unexpected.weight\n'
        )
        with self.assertLogs(level='WARNING') as logs:
            await self.render_with_mock_process(
                stdout_chunks=[output, b''], prompt=secret, lora='mj', lora_scale=0.75)
        joined = '\n'.join(logs.output)
        self.assertIn('mj', joined)
        self.assertIn('50/54 keys matched', joined)
        self.assertIn('4 unmatched keys in LoRA file', joined)
        self.assertNotIn(secret, joined)

    async def test_generate_reports_lora_error_without_fallback(self):
        job = {
            'id': '20260101-000000-cccccccc', 'state': 'queued', 'step': 0,
            'model': 'z-image-turbo', 'prompt': 'a cat', 'width': 16, 'height': 16,
            'steps': 9, 'seed': 1, 'mode': 'text-to-image',
            'lora': 'mj', 'lora_scale': 0.6,
        }
        with mock.patch.object(server, 'render_lock_file', return_value=contextlib.nullcontext(None)), \
                mock.patch.object(server, 'acquire_render_lock', new=mock.AsyncMock()), \
                mock.patch.object(server, 'render', new=mock.AsyncMock(
                    side_effect=server.LoraError('LoRA 权重 SHA-256 与清单不符：mj', 409))):
            await server.generate(job)

        self.assertEqual(job['state'], 'error')
        self.assertIn('SHA-256 与清单不符', job['message'])
        self.assertIn(job['id'], server.app.state.terminal_jobs)
        self.assertFalse((self.output / job['id']).exists())


if __name__ == '__main__':
    unittest.main()
