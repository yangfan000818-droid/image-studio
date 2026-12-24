import asyncio
import base64
import fcntl
import hashlib
import io
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image

import server
from script import controlnet


def reference_image():
    data = io.BytesIO()
    image = Image.new('RGBA', (64, 32), (255, 0, 0, 0))
    image.paste('black', (0, 0, 8, 32))
    image.save(data, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(data.getvalue()).decode()


class ControlNetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / 'output'
        self.enterContext(mock.patch.object(server, 'OUTPUT', self.output))
        self.enterContext(mock.patch.object(server, 'OMLX', self.root))
        self.available = self.enterContext(mock.patch.object(server, 'canny_available', return_value=True))
        self.snapshot = self.enterContext(mock.patch.object(controlnet, 'snapshot', side_effect=self.copy_weights))
        self.admit = self.enterContext(mock.patch.object(server, 'acquire_render_lock', side_effect=self.acquire))
        await self.enterAsyncContext(server.lifespan(server.app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1'))
        self.payload = {'prompt': 'a paper-cut sailboat', 'control': 'canny', 'image_data': reference_image(),
                        'width': 512, 'height': 512, 'seed': 42}

    async def acquire(self, lock, job):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def copy_weights(self, source, snapshot, stop):
        self.assertEqual(source, server.CONTROLNET_WEIGHTS)
        self.assertFalse(stop.is_set())
        snapshot.mkdir()
        (snapshot / 'verified').touch()

    async def submit(self, **overrides):
        response = await self.client.post('/api/generate', json={**self.payload, **overrides})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertNotIn('image_data', response.json())
        return response.json()['id']

    async def completed(self, ident):
        await asyncio.wait_for(server.app.state.worker, 3)
        response = await self.client.get('/api/jobs/' + ident)
        self.assertEqual(response.status_code, 200)
        return response.json()

    async def test_validates_inputs_and_rejects_missing_weights_without_launching(self):
        for options in ({'image_data': None}, {'image_strength': 0.75}, {'control': 'pose'},
                        {'control_strength': True}, {'control_strength': 1.01},
                        {'control': None, 'control_strength': 0}, {'lora': 'anime'}, {'lora_scale': 0.5}):
            with self.subTest(options=options):
                response = await self.client.post('/api/generate', json={**self.payload, **options})
                self.assertEqual(response.status_code, 422, response.text)
        self.available.return_value = False
        capabilities = (await self.client.get('/api/status')).json()['capabilities']
        self.assertFalse(capabilities['controlnet_canny'])
        response = await self.client.post('/api/generate', json=self.payload)
        self.assertEqual(response.status_code, 503)
        self.snapshot.assert_not_called()
        self.admit.assert_not_called()
        self.assertIsNone(server.app.state.worker)

    async def test_canny_cli_uses_its_local_bundle_and_keeps_the_zero_strength_baseline(self):
        calls = []

        @asynccontextmanager
        async def model_process(args, lock):
            with server.render_lock_file() as probe, self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            calls.append(args)
            output = Path(args[args.index('--output') + 1])
            weights = Path(args[args.index('--model') + 1])
            self.assertEqual(weights, output.parent / 'union')
            self.assertTrue((weights / 'verified').is_file())
            with Image.open(output.parent / 'source.png') as source:
                self.assertEqual((source.mode, source.size), ('RGB', (512, 512)))
                self.assertEqual(source.getextrema(), ((255, 255),) * 3)
            Image.new('RGB', (512, 512)).save(output)
            proc = mock.Mock()
            proc.stdin.drain = mock.AsyncMock()
            proc.stdout.read = mock.AsyncMock(side_effect=[b'20/20 [done]\nPeak MLX memory: 3.5 GB', b''])
            proc.wait = mock.AsyncMock(return_value=0)
            yield proc
            proc.stdin.write.assert_called_once_with(self.payload['prompt'].encode())

        with mock.patch.object(server, 'model_process', model_process):
            default = await self.completed(await self.submit())
            baseline = await self.completed(await self.submit(control_strength=0, steps=12))
        for args, job, strength, steps in zip(calls, (default, baseline), (0.85, 0.0), (20, 12)):
            self.assertEqual(job['state'], 'done')
            self.assertEqual((job['mode'], job['control_strength'], job['steps']), ('controlnet', strength, steps))
            self.assertEqual((job['source_width'], job['source_height']), (64, 32))
            self.assertEqual(job['control_model'], controlnet.MODEL)
            self.assertEqual(job['peak_gb'], 3.5)
            self.assertNotIn('image_strength', job)
            self.assertEqual(Path(args[0]).name, controlnet.CLI)
            self.assertEqual(args[args.index('--base-model') + 1], controlnet.BASE_MODEL)
            self.assertIn('--low-ram', args)
            self.assertNotIn('--image', args)
            self.assertNotIn('--quantize', args)
            self.assertTrue(args[args.index('--control') + 1].endswith(f'/source.png:{strength}'))
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.snapshot.call_count, 2)
        self.assertEqual(len(server.history()), 2)
        self.assertFalse(list(self.output.rglob('source.png')))
        self.assertFalse(list(self.output.rglob('union')))

    async def test_canny_retry_uses_same_control_and_original_source(self):
        inputs = []

        @asynccontextmanager
        async def model_process(args, lock):
            output = Path(args[args.index('--output') + 1])
            inputs.append(((output.parent / 'source.png').read_bytes(),
                           args[args.index('--control') + 1].split(':')[-1]))
            Image.new('RGB', (512, 512), 'red').save(output)
            proc = mock.Mock()
            proc.stdin.drain = mock.AsyncMock()
            proc.stdout.read = mock.AsyncMock(return_value=b'')
            proc.wait = mock.AsyncMock(return_value=0)
            yield proc

        with mock.patch.object(server, 'model_process', model_process):
            job = await self.completed(await self.submit(check_color='蓝', retry_prompt='blue sailboat'))
        self.assertEqual((job['state'], job['attempt'], job['control_strength']), ('done', 2, 0.85))
        self.assertEqual(len(inputs), 2)
        self.assertEqual(inputs[0], inputs[1])
        self.admit.assert_awaited_once()
        self.assertFalse(list(self.output.rglob('source.png')))
        self.assertFalse(list(self.output.rglob('union')))

    async def test_corrupt_weights_stop_before_model_launch(self):
        self.snapshot.side_effect = controlnet.WeightsError('bad hash')
        with mock.patch.object(server, 'model_process') as process, self.assertLogs(level='WARNING'):
            job = await self.completed(await self.submit())
        self.assertEqual(job['state'], 'error')
        self.assertIn('权重校验失败', job['message'])
        process.assert_not_called()
        self.assertEqual(list(self.output.iterdir()), [])

    async def test_cancel_signals_the_snapshot_worker_without_launching(self):
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def pending(source, snapshot, stop):
            snapshot.mkdir()
            loop.call_soon_threadsafe(started.set)
            self.assertTrue(stop.wait(2))

        self.snapshot.side_effect = pending
        with mock.patch.object(server, 'model_process') as process:
            ident = await self.submit()
            await asyncio.wait_for(started.wait(), 2)
            response = await asyncio.wait_for(self.client.post('/api/cancel/' + ident), 1)
        self.assertEqual(response.json()['state'], 'cancelled')
        process.assert_not_called()
        self.assertEqual(list(self.output.iterdir()), [])

    async def test_cancel_keeps_lock_until_control_process_cleanup(self):
        started = asyncio.Event()
        cleaning = asyncio.Event()
        cleaned = asyncio.Event()

        @asynccontextmanager
        async def model_process(args, lock):
            async def read(_):
                started.set()
                await asyncio.Future()

            proc = mock.Mock()
            proc.stdin.drain = mock.AsyncMock()
            proc.stdout.read = read
            try:
                yield proc
            finally:
                cleaning.set()
                await cleaned.wait()

        with mock.patch.object(server, 'model_process', model_process):
            ident = await self.submit()
            await asyncio.wait_for(started.wait(), 2)
            cancellation = asyncio.create_task(self.client.post('/api/cancel/' + ident))
            try:
                await asyncio.wait_for(cleaning.wait(), 2)
                competing = await self.client.post('/api/vision', json={
                    'question': 'describe it', 'image_data': self.payload['image_data'],
                })
                self.assertEqual(competing.status_code, 409)
                with server.render_lock_file() as probe, self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            finally:
                cleaned.set()
                response = await asyncio.wait_for(cancellation, 2)
        self.assertEqual(response.json()['state'], 'cancelled')
        self.assertEqual(list(self.output.iterdir()), [])
        with server.render_lock_file() as probe:
            fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)


class ControlNetWeightsTests(unittest.TestCase):
    def test_canny_keeps_high_bit_depth_grayscale_edges(self):
        image = Image.new('I;16', (64, 32), 1000)
        image.paste(Image.new('I;16', (32, 32), 60000), (32, 0))
        for options, left in (({}, 3), ({'transparency': 1000}, 255)):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as temp:
                data = io.BytesIO()
                image.save(data, format='PNG', **options)
                url = 'data:image/png;base64,' + base64.b64encode(data.getvalue()).decode()
                self.assertEqual(server.decode_source_image(url, Path(temp), (32, 32)), (64, 32))
                with Image.open(Path(temp) / 'source.png') as saved:
                    self.assertEqual(saved.getpixel((5, 16)), (left,) * 3)
                    self.assertEqual(saved.getpixel((28, 16)), (233,) * 3)

    def test_verified_snapshot_is_independent_of_installed_model(self):
        content = b'good'
        name = 'controlnet/0.safetensors'
        manifest = {name: (len(content), hashlib.sha256(content).hexdigest())}
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(controlnet, 'FILES', manifest):
            source, snapshot = Path(temp) / 'weights', Path(temp) / 'private'
            shard = source / name
            shard.parent.mkdir(parents=True)
            shard.write_bytes(content)
            controlnet.snapshot(source, snapshot, threading.Event())
            shard.write_bytes(b'evil')
            self.assertEqual((snapshot / name).read_bytes(), content)
            controlnet.check_weights(snapshot)

    def test_rejects_symlinks_unpinned_configs_and_same_size_corruption(self):
        content = b'good'
        manifest = {'controlnet/0.safetensors': (len(content), hashlib.sha256(content).hexdigest())}
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(controlnet, 'FILES', manifest):
            root = Path(temp) / 'weights'
            folder = root / 'controlnet'
            folder.mkdir(parents=True)
            shard = folder / '0.safetensors'
            self.assertFalse(controlnet.installed(root))
            shard.write_bytes(content)
            self.assertTrue(controlnet.installed(root))
            controlnet.check_weights(root)
            config = folder / 'config.json'
            config.write_text('{}')
            self.assertFalse(controlnet.installed(root))
            config.unlink()
            shard.write_bytes(b'evil')
            self.assertTrue(controlnet.installed(root))
            with self.assertRaisesRegex(controlnet.WeightsError, 'checksum'):
                controlnet.check_weights(root)
            shard.rename(root / 'real.safetensors')
            shard.symlink_to(root / 'real.safetensors')
            self.assertFalse(controlnet.installed(root))
