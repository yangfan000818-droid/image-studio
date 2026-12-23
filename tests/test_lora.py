import asyncio
import contextlib
import hashlib
import json
import os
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
from script import install_loras


class LoraTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.temp
        self.lora_dir = self.root / 'models/loras'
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
            {'id': 'mj', 'name': 'mj name', 'scale': 0.6, 'trigger': '', 'hint': 'mj hint', 'available': True},
            {'id': 'xianxia', 'name': 'xianxia name', 'scale': 0.6, 'trigger': '',
             'hint': 'xianxia hint', 'available': False},
            {'id': 'detail', 'name': 'detail name', 'scale': 0.6, 'trigger': '',
             'hint': 'detail hint', 'available': False},
        ])
        for item in result['loras']:
            self.assertEqual(set(item), {'id', 'name', 'scale', 'trigger', 'hint', 'available'})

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
        snapshot, _, _ = await server.prepare_lora_job(job, folder)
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

    async def render_with_mock_process(self, **settings):
        folder = Path(tempfile.mkdtemp(dir=self.temp))
        (folder / 'image.png').write_bytes(b'png')
        job = {
            'model': 'z-image-turbo', 'prompt': 'a cat', 'width': 512, 'height': 512,
            'steps': 9, 'seed': 1, 'mode': 'text-to-image', **settings,
        }
        proc = mock.Mock()
        proc.stdin.drain = mock.AsyncMock()
        proc.stdout.read = mock.AsyncMock(side_effect=[b'1/9 [00:01]', b''])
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

    async def test_base_render_does_not_pass_lora(self):
        call = await self.render_with_mock_process()
        self.assertNotIn('--lora', call.args)
        self.assertNotIn('--no-bake-lora', call.args)
        self.assertNotIn('--image', call.args)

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
