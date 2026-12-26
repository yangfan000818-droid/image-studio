import asyncio
import base64
import fcntl
import hashlib
import importlib.util
import io
import sys
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image, ImageCms
from pydantic import ValidationError

import server
from script import controlnet

CV2_AVAILABLE = importlib.util.find_spec('cv2') is not None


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
        self.enterContext(mock.patch.object(server.prompt_budget, 'measure', return_value={'remaining': 500}))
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
            source = (output.parent / 'source.png').read_bytes()
            preview = await self.client.get(f"/api/jobs/{server.app.state.job['id']}/source.png")
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.headers['content-type'], 'image/png')
            self.assertEqual(preview.headers['cache-control'], 'no-store')
            self.assertEqual(preview.content, source)
            inputs.append((source, args[args.index('--control') + 1].split(':')[-1]))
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
        self.snapshot.assert_called_once()
        self.admit.assert_awaited_once()
        self.assertIsNone(server.app.state.active_source)
        self.assertNotIn('has_source', job)
        self.assertNotIn('has_source', server.app.state.terminal_jobs[job['id']]['job'])
        for record in server.history():
            self.assertNotIn('has_source', record)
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
            preview = await self.client.get(f'/api/jobs/{ident}/source.png')
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.headers['content-type'], 'image/png')
            self.assertEqual(preview.headers['cache-control'], 'no-store')
            response = await asyncio.wait_for(self.client.post('/api/cancel/' + ident), 1)
        self.assertEqual(response.json()['state'], 'cancelled')
        self.assertEqual((await self.client.get(f'/api/jobs/{ident}/source.png')).status_code, 404)
        self.assertIsNone(server.app.state.active_source)
        self.assertNotIn('has_source', response.json())
        self.assertNotIn('has_source', server.app.state.terminal_jobs[ident]['job'])
        process.assert_not_called()
        self.assertEqual(list(self.output.iterdir()), [])

    async def test_canny_queued_snapshot_and_active_source_preview(self):
        started = asyncio.Event()
        release = asyncio.Event()

        @asynccontextmanager
        async def model_process(args, lock):
            started.set()
            await release.wait()
            output = Path(args[args.index('--output') + 1])
            Image.new('RGB', (512, 512), 'red').save(output)
            proc = mock.Mock()
            proc.stdin.drain = mock.AsyncMock()
            proc.stdout.read = mock.AsyncMock(return_value=b'')
            proc.wait = mock.AsyncMock(return_value=0)
            yield proc

        with mock.patch.object(server, 'model_process', model_process):
            response = await self.client.post('/api/generate', json=self.payload)
            self.assertEqual(response.status_code, 202, response.text)
            initial = response.json()
            self.assertEqual((initial['state'], initial['mode']), ('queued', 'controlnet'))
            try:
                await asyncio.wait_for(started.wait(), 2)
                status_job = (await self.client.get('/api/status')).json()['job']
                self.assertTrue(status_job['has_source'])
                preview = await self.client.get(f"/api/jobs/{initial['id']}/source.png")
                self.assertEqual(preview.status_code, 200)
                self.assertEqual(preview.headers['content-type'], 'image/png')
                self.assertEqual(preview.headers['cache-control'], 'no-store')
                with Image.open(io.BytesIO(preview.content)) as image:
                    self.assertEqual((image.format, image.size), ('PNG', (512, 512)))
                for invalid in ('invalid', server.new_job_id()):
                    self.assertEqual((await self.client.get(
                        f'/api/jobs/{invalid}/source.png')).status_code, 404)
            finally:
                release.set()
                await asyncio.wait_for(server.app.state.worker, 3)
        done = await self.completed(initial['id'])
        self.assertEqual((done['state'], done['mode']), ('done', 'controlnet'))
        self.assertEqual((await self.client.get(f"/api/jobs/{initial['id']}/source.png")).status_code, 404)
        self.assertIsNone(server.app.state.active_source)
        self.assertNotIn('has_source', done)
        records = {item['id']: item for item in server.history()}
        self.assertNotIn('has_source', records[initial['id']])
        self.assertFalse(list(self.output.rglob('source.png')))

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


def data_url(image, format='PNG', **options):
    buffer = io.BytesIO()
    image.save(buffer, format=format, **options)
    return f'data:image/{format.lower()};base64,' + base64.b64encode(buffer.getvalue()).decode()


def decode_data_url(value):
    header, payload = value.split(',', 1)
    return header, base64.b64decode(payload)


def preview_source():
    return data_url(Image.new('RGB', (64, 32), 'white'))


class CannyPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / 'output'
        self.enterContext(mock.patch.object(server, 'OUTPUT', self.output))
        self.enterContext(mock.patch.object(server, 'OMLX', self.root))
        await self.enterAsyncContext(server.lifespan(server.app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1'))

    async def post_preview(self, image_data, width=512, height=512):
        return await self.client.post('/api/canny-preview', json={
            'image_data': image_data, 'width': width, 'height': height,
        })

    async def wait_for_event(self, event, timeout=3):
        deadline = asyncio.get_running_loop().time() + timeout
        while not event.is_set():
            if asyncio.get_running_loop().time() >= deadline:
                self.fail('timed out waiting for the preview worker thread')
            await asyncio.sleep(0.005)

    def render_reference(self, image_data, width=512, height=512):
        import cv2
        import numpy as np
        with tempfile.TemporaryDirectory() as temp:
            size = server.decode_source_image(image_data, Path(temp), (width, height))
            with Image.open(Path(temp) / 'source.png') as rendered:
                rendered_rgb = rendered.convert('RGB').copy()
        gray = np.array(rendered_rgb.convert('L'), dtype=np.uint8)
        return size, rendered_rgb, gray, cv2.Canny(gray, 100, 200)

    def decode_edges(self, data):
        self.assertEqual(set(data), {'crop', 'edges'})
        crop_header, crop_raw = decode_data_url(data['crop'])
        edges_header, edges_raw = decode_data_url(data['edges'])
        self.assertEqual(crop_header, 'data:image/jpeg;base64')
        self.assertEqual(edges_header, 'data:image/png;base64')
        return crop_raw, edges_raw

    async def test_status_advertises_preview_independently_of_weights_and_cv2(self):
        source = preview_source()
        with mock.patch.object(server, 'find_spec', return_value=object()), \
                mock.patch.object(server.controlnet, 'installed', return_value=False):
            capabilities = (await self.client.get('/api/status')).json()['capabilities']
            self.assertFalse(capabilities['controlnet_canny'])
            self.assertTrue(capabilities['canny_preview'])
        with mock.patch.object(server, 'find_spec', return_value=None):
            capabilities = (await self.client.get('/api/status')).json()['capabilities']
            self.assertFalse(capabilities['canny_preview'])
            response = await self.post_preview(source)
            self.assertEqual(response.status_code, 503, response.text)
            self.assertIn('OpenCV', response.json()['detail'])
        self.assertFalse(server.app.state.preview_running)
        self.assertIsNone(server.app.state.job)
        self.assertIsNone(server.app.state.worker)
        self.assertFalse(list(self.output.iterdir()))

    async def test_preview_validates_strict_json_without_echoing_raw_payload(self):
        valid = preview_source()
        secret = 'RAW_SECRET_PAYLOAD_9f2c'
        base = {'image_data': valid, 'width': 512, 'height': 512}
        invalid = (
            {**base, 'extra': secret},
            {**base, 'prompt': secret},
            {**base, 'width': '512'},
            {**base, 'height': 512.0},
            {**base, 'width': True},
            {**base, 'width': secret},
            {**base, 'width': 496},
            {**base, 'height': 2064},
            {**base, 'width': 520},
            {**base, 'height': 520},
            {**base, 'image_data': None},
            {**base, 'image_data': [valid]},
            {'image_data': valid, 'width': 512},
            {'image_data': valid, 'height': 512},
            {'width': 512, 'height': 512},
        )
        for payload in invalid:
            with self.subTest(payload={key: value for key, value in payload.items() if key != 'image_data'}):
                response = await self.client.post('/api/canny-preview', json=payload)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn(secret, response.text)
                self.assertNotIn(valid, response.text)
                detail = response.json()['detail']
                self.assertIsInstance(detail, list)
                for error in detail:
                    self.assertEqual(set(error), {'loc', 'type', 'msg'})
        response = await self.client.post(
            '/api/canny-preview',
            content=('{"image_data": "' + secret + '", "width": 512').encode(),
            headers={'content-type': 'application/json'})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(secret, response.text)
        self.assertFalse(server.app.state.preview_running)

    @unittest.skipUnless(CV2_AVAILABLE, 'OpenCV is not installed')
    async def test_preview_rejects_invalid_and_oversized_sources_without_echo(self):
        secret = 'SECRET_SOURCE_PAYLOAD_31ab'
        invalid = (
            secret,
            'data:image/gif;base64,' + secret,
            'data:image/png;base64,@@' + secret,
            'data:image/png;base64,' + base64.b64encode(secret.encode()).decode(),
            'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'\0' * 20).decode(),
        )
        for source in invalid:
            with self.subTest(source=source[:32]):
                response = await self.post_preview(source)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn(secret, response.text)
                self.assertNotIn(source, response.text)
                self.assertIsInstance(response.json()['detail'], str)
        source = 'data:image/png;base64,' + base64.b64encode(b'\0' * (server.MAX_SOURCE_BYTES + 1)).decode()
        response = await self.post_preview(source)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('12 MiB', response.json()['detail'])
        self.assertLess(len(response.content), 256)
        self.assertFalse(server.app.state.preview_running)
        self.assertFalse(list(self.output.iterdir()))

    @unittest.skipUnless(CV2_AVAILABLE, 'OpenCV is not installed')
    async def test_preview_runs_without_weights_or_model_slot_without_side_effects(self):
        import numpy as np
        source = preview_source()
        blocked = asyncio.Event()

        async def pending_job():
            await blocked.wait()

        model_worker = asyncio.create_task(pending_job())
        job = {'id': '20260101-000000-deadbeef', 'mode': 'controlnet', 'state': 'generating'}
        server.app.state.job = dict(job)
        server.app.state.worker = model_worker
        revision = server.app.state.history_revision
        modules = set(sys.modules)
        state_after = None
        try:
            with mock.patch.object(server, 'canny_available',
                                   side_effect=AssertionError('weights must not be checked')), \
                    mock.patch.object(server.controlnet, 'snapshot',
                                      side_effect=AssertionError('weights must not be snapshotted')), \
                    mock.patch.object(server, 'acquire_render_lock',
                                      side_effect=AssertionError('model slot must not be acquired')), \
                    mock.patch.object(server, 'render_lock_file',
                                      side_effect=AssertionError('render lock must not be touched')), \
                    mock.patch.object(server, 'model_process',
                                      side_effect=AssertionError('model must not launch')):
                response = await self.post_preview(source)
            state_after = (server.app.state.job, server.app.state.worker,
                           server.app.state.history_revision)
        finally:
            model_worker.cancel()
            await asyncio.gather(model_worker, return_exceptions=True)
            server.app.state.job = None
            server.app.state.worker = None
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(state_after, (job, model_worker, revision))
        self.assertEqual(response.headers['cache-control'], 'no-store')
        crop_raw, edges_raw = self.decode_edges(response.json())
        with Image.open(io.BytesIO(crop_raw)) as crop:
            self.assertEqual((crop.format, crop.mode, crop.size), ('JPEG', 'RGB', (512, 512)))
        with Image.open(io.BytesIO(edges_raw)) as edges:
            self.assertEqual((edges.format, edges.mode, edges.size), ('PNG', 'L', (512, 512)))
            self.assertEqual(set(np.unique(np.array(edges))), {0})
        self.assertFalse(server.app.state.preview_running)
        self.assertFalse(list(self.output.iterdir()))
        self.assertEqual({path.name for path in self.root.iterdir()}, {'output'})
        new_modules = {name.split('.')[0] for name in set(sys.modules) - modules}
        self.assertFalse({'mlx', 'mflux'} & new_modules)

    @unittest.skipUnless(CV2_AVAILABLE, 'OpenCV is not installed')
    async def test_preview_matches_fitted_render_source_and_fixed_canny_transform(self):
        import numpy as np
        aligned = Image.new('RGBA', (1024, 512), (0, 0, 0, 0))
        aligned.paste((0, 0, 0, 255), (320, 0, 448, 512))
        aligned_url = data_url(aligned)
        aligned_size, aligned_render, _, aligned_expected = self.render_reference(aligned_url)
        self.assertEqual(aligned_size, (1024, 512))
        response = await self.post_preview(aligned_url)
        self.assertEqual(response.status_code, 200, response.text)
        crop_raw, edges_raw = self.decode_edges(response.json())
        with Image.open(io.BytesIO(edges_raw)) as edges:
            self.assertEqual((edges.format, edges.mode, edges.size), ('PNG', 'L', (512, 512)))
            actual = np.array(edges).copy()
        self.assertTrue(np.array_equal(actual, aligned_expected))
        self.assertEqual(set(np.unique(actual)), {0, 255})
        columns = np.flatnonzero(actual.any(axis=0))
        self.assertTrue(columns.size > 0)
        self.assertTrue(all(58 <= column <= 69 or 185 <= column <= 197 for column in columns))
        self.assertTrue(any(column <= 69 for column in columns))
        self.assertTrue(any(column >= 185 for column in columns))
        self.assertFalse(actual[:, :50].any())
        self.assertFalse(actual[:, 105:180].any())
        self.assertFalse(actual[:, 205:].any())
        with Image.open(io.BytesIO(crop_raw)) as crop:
            self.assertEqual((crop.format, crop.mode, crop.size), ('JPEG', 'RGB', (512, 512)))
            crop_pixels = np.array(crop).copy()
        difference = np.abs(crop_pixels.astype(int) - np.array(aligned_render).astype(int))
        self.assertLess(difference.mean(), 8)
        self.assertLess(crop_pixels[256, 90:160].mean(), 20)
        self.assertGreater(crop_pixels[256, 200:240].mean(), 240)

        thresholded = Image.new('RGB', (1024, 512), 'white')
        thresholded.paste(Image.new('RGB', (128, 512), 'black'), (320, 0))
        thresholded.paste(Image.new('RGB', (64, 512), (225, 225, 225)), (608, 0))
        thresholded_url = data_url(thresholded)
        _, _, thresholded_gray, thresholded_expected = self.render_reference(thresholded_url)
        response = await self.post_preview(thresholded_url)
        self.assertEqual(response.status_code, 200, response.text)
        _, edges_raw = self.decode_edges(response.json())
        with Image.open(io.BytesIO(edges_raw)) as edges:
            thresholded_actual = np.array(edges).copy()
        self.assertTrue(np.array_equal(thresholded_actual, thresholded_expected))
        self.assertFalse(thresholded_actual[:, 340:430].any())
        import cv2
        low_threshold = cv2.Canny(thresholded_gray, 50, 100)
        self.assertFalse(np.array_equal(thresholded_expected, low_threshold))
        self.assertTrue(low_threshold[:, 340:430].any())
        self.assertFalse(list(self.output.iterdir()))

    @unittest.skipUnless(CV2_AVAILABLE, 'OpenCV is not installed')
    async def test_preview_shares_exif_and_grayscale_normalization(self):
        import numpy as np
        high_bit = Image.new('I;16', (64, 32), 1000)
        high_bit.paste(Image.new('I;16', (32, 32), 60000), (32, 0))
        high_bit_url = data_url(high_bit, transparency=1000)
        high_bit_size, high_bit_render, _, high_bit_expected = self.render_reference(high_bit_url)
        self.assertEqual(high_bit_size, (64, 32))
        high_bit_response = await self.post_preview(high_bit_url)
        self.assertEqual(high_bit_response.status_code, 200, high_bit_response.text)
        high_bit_crop, high_bit_edges = self.decode_edges(high_bit_response.json())
        with Image.open(io.BytesIO(high_bit_edges)) as edges:
            self.assertTrue(np.array_equal(np.array(edges), high_bit_expected))
        with Image.open(io.BytesIO(high_bit_crop)) as crop:
            pixels = np.array(crop).copy()
        self.assertGreaterEqual(pixels[256, 32].min(), 245)
        self.assertTrue(220 <= pixels[256, 480].mean() <= 245)
        self.assertLess(np.abs(pixels.astype(int) - np.array(high_bit_render).astype(int)).mean(), 8)

        rotated = Image.new('RGB', (640, 320), 'white')
        rotated.paste(Image.new('RGB', (320, 320), 'black'), (0, 0))
        orientation = Image.Exif()
        orientation[0x0112] = 6
        rotated_url = data_url(rotated, format='JPEG', exif=orientation, quality=95)
        rotated_size, rotated_render, _, rotated_expected = self.render_reference(rotated_url)
        self.assertEqual(rotated_size, (320, 640))
        unrotated_url = data_url(rotated, format='JPEG', quality=95)
        _, _, _, unrotated_expected = self.render_reference(unrotated_url)
        self.assertFalse(np.array_equal(rotated_expected, unrotated_expected))
        rotated_response = await self.post_preview(rotated_url)
        self.assertEqual(rotated_response.status_code, 200, rotated_response.text)
        rotated_crop, rotated_edges = self.decode_edges(rotated_response.json())
        with Image.open(io.BytesIO(rotated_edges)) as edges:
            self.assertTrue(np.array_equal(np.array(edges), rotated_expected))
        with Image.open(io.BytesIO(rotated_crop)) as crop:
            pixels = np.array(crop).copy()
        self.assertLess(np.abs(pixels.astype(int) - np.array(rotated_render).astype(int)).mean(), 8)
        self.assertFalse(list(self.output.iterdir()))

    @unittest.skipUnless(CV2_AVAILABLE, 'OpenCV is not installed')
    async def test_preview_allows_one_active_worker_thread_and_rejects_concurrency(self):
        source = preview_source()
        entered = threading.Event()
        release = threading.Event()
        threads = []
        real_fit = server.ImageOps.fit

        def blocking_fit(*args, **kwargs):
            threads.append(threading.current_thread())
            entered.set()
            self.assertTrue(release.wait(5))
            return real_fit(*args, **kwargs)

        with mock.patch.object(server.ImageOps, 'fit', side_effect=blocking_fit):
            first = asyncio.create_task(self.post_preview(source))
            try:
                await self.wait_for_event(entered)
                self.assertFalse(first.done())
                self.assertTrue(server.app.state.preview_running)
                second = await asyncio.wait_for(self.post_preview(source), 2)
                self.assertEqual(second.status_code, 429, second.text)
                self.assertIsNot(threads[0], threading.main_thread())
                self.assertEqual(len(threads), 1)
                release.set()
                response = await asyncio.wait_for(first, 3)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertFalse(server.app.state.preview_running)
                third = await self.post_preview(source)
                self.assertEqual(third.status_code, 200, third.text)
                self.assertEqual(len(threads), 2)
            finally:
                release.set()
                if not first.done():
                    first.cancel()
                await asyncio.gather(first, return_exceptions=True)
        self.assertFalse(list(self.output.iterdir()))

    @unittest.skipUnless(CV2_AVAILABLE, 'OpenCV is not installed')
    async def test_preview_remains_busy_until_cancelled_worker_stops(self):
        source = preview_source()
        entered = threading.Event()
        release = threading.Event()
        real_fit = server.ImageOps.fit

        def blocking_fit(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return real_fit(*args, **kwargs)

        with mock.patch.object(server.ImageOps, 'fit', side_effect=blocking_fit):
            first = asyncio.create_task(self.post_preview(source))
            try:
                await self.wait_for_event(entered)
                first.cancel()
                await asyncio.sleep(0.05)
                self.assertFalse(first.done())
                self.assertTrue(server.app.state.preview_running)
                competing = await asyncio.wait_for(self.post_preview(source), 2)
                self.assertEqual(competing.status_code, 429, competing.text)
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(first, 3)
                self.assertFalse(server.app.state.preview_running)
                after = await self.post_preview(source)
                self.assertEqual(after.status_code, 200, after.text)
            finally:
                release.set()
                if not first.done():
                    first.cancel()
                await asyncio.gather(first, return_exceptions=True)
        self.assertFalse(list(self.output.iterdir()))


class CannyPreviewValidationTests(unittest.TestCase):
    def test_preview_dimensions_share_generation_rules(self):
        source = preview_source()
        for width, height in ((512, 512), (512, 2048), (2048, 512), (768, 1024)):
            with self.subTest(width=width, height=height):
                server.CannyPreviewRequest(image_data=source, width=width, height=height)
                server.Settings(prompt='a cat', width=width, height=height)
        for width, height in ((496, 512), (512, 496), (2064, 512), (512, 2064),
                              (520, 512), (512, 520), (3840, 2160), (512, 0)):
            with self.subTest(width=width, height=height):
                with self.assertRaises(ValidationError):
                    server.CannyPreviewRequest(image_data=source, width=width, height=height)
                with self.assertRaises(ValidationError):
                    server.Settings(prompt='a cat', width=width, height=height)
        for missing in ('width', 'height'):
            fields = {'image_data': source, 'width': 512, 'height': 512}
            del fields[missing]
            with self.subTest(missing=missing), self.assertRaises(ValidationError):
                server.CannyPreviewRequest(**fields)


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


class SourceImageNormalizationTests(unittest.TestCase):
    def test_transparent_images_flatten_onto_white_for_all_modes(self):
        transparent = Image.new('RGBA', (32, 32), (0, 0, 0, 0))
        transparent.paste((0, 0, 0, 255), (8, 8, 24, 24))
        dirty = Image.new('RGBA', (32, 32), (255, 0, 0, 0))
        dirty.paste((0, 0, 0, 255), (8, 8, 24, 24))
        for name, image in (('transparent-black', transparent), ('dirty-red', dirty)):
            with self.subTest(image=name):
                url = data_url(image)
                normalized, width, height = server.normalize_source_image(url)
                self.assertEqual((normalized.mode, normalized.size, width, height),
                                 ('RGB', (32, 32), 32, 32))
                self.assertEqual(normalized.getpixel((0, 0)), (255, 255, 255))
                self.assertEqual(normalized.getpixel((16, 16)), (0, 0, 0))
                fitted, _, _ = server.normalize_source_image(url, (32, 32))
                self.assertEqual(fitted.mode, 'RGB')
                self.assertEqual(fitted.getpixel((0, 0)), (255, 255, 255))
                self.assertEqual(fitted.getpixel((16, 16)), (0, 0, 0))

    def test_palette_alpha_image_flattens_onto_white(self):
        palette = Image.new('P', (32, 32), 0)
        palette.putpalette([255, 0, 0, 0, 0, 0] + [0] * 762)
        palette.info['transparency'] = 0
        palette.putpixel((16, 16), 1)
        pa = palette.convert('PA')
        pa.format = 'PNG'
        url = data_url(Image.new('RGB', (32, 32), 'white'))
        with mock.patch.object(server.Image, 'open', return_value=pa):
            normalized, width, height = server.normalize_source_image(url)
        self.assertEqual((normalized.mode, normalized.size, width, height),
                         ('RGB', (32, 32), 32, 32))
        self.assertEqual(normalized.getpixel((0, 0)), (255, 255, 255))
        self.assertEqual(normalized.getpixel((16, 16)), (0, 0, 0))

    def test_sixteen_bit_grayscale_keeps_midtones_without_control_crop(self):
        image = Image.new('I;16', (64, 32), 1000)
        image.paste(Image.new('I;16', (32, 32), 60000), (32, 0))
        for options in ({}, {'transparency': 1000}):
            with self.subTest(options=options):
                url = data_url(image, **options)
                normalized, width, height = server.normalize_source_image(url)
                self.assertEqual((normalized.mode, normalized.size, width, height),
                                 ('RGB', (64, 32), 64, 32))
                left = normalized.getpixel((5, 16))
                right = normalized.getpixel((50, 16))
                if options:
                    self.assertEqual(left, (255, 255, 255))
                else:
                    self.assertLess(max(left), 50)
                self.assertTrue(all(220 <= channel <= 245 for channel in right))
                self.assertNotEqual(right, (255, 255, 255))

    def test_icc_profiles_convert_or_fall_back_without_breaking_decode(self):
        image = Image.new('RGB', (16, 16), (10, 20, 30))
        srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
        for name, profile in (('invalid', b'not-an-icc-profile'), ('srgb', srgb)):
            with self.subTest(profile=name):
                url = data_url(image, icc_profile=profile)
                normalized, width, height = server.normalize_source_image(url)
                self.assertEqual((normalized.mode, normalized.size, width, height),
                                 ('RGB', (16, 16), 16, 16))
                pixel = normalized.getpixel((0, 0))
                for channel, expected in zip(pixel, (10, 20, 30)):
                    self.assertLessEqual(abs(channel - expected), 1)
