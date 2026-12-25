import asyncio
import base64
import fcntl
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image

import server


def source_image():
    data = io.BytesIO()
    Image.new('RGB', (32, 24), 'green').save(data, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(data.getvalue()).decode()


class VisionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / 'output'
        self.enterContext(mock.patch.object(server, 'OUTPUT', self.output))
        self.enterContext(mock.patch.object(server, 'OMLX', self.root))
        self.installed = self.enterContext(mock.patch.object(server.vision, 'installed', return_value=True))
        self.admit = self.enterContext(mock.patch.object(server, 'acquire_render_lock', side_effect=self.acquire))
        self.render = self.enterContext(mock.patch.object(server, 'render', side_effect=self.draw))
        await self.enterAsyncContext(server.lifespan(server.app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1'))
        self.attempts = []
        self.sources = []

    async def acquire(self, lock, job):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    async def draw(self, job, folder, lock):
        self.attempts.append(dict(job))
        if job['mode'] == 'image-to-image':
            self.sources.append((folder / 'source.png').read_bytes())
        Image.new('RGB', (job['width'], job['height']), 'red').save(folder / 'image.png')
        job['seconds'] = 1

    async def generate(self, **fields):
        payload = {'width': 512, 'height': 512, 'prompt': 'original', **fields}
        response = await self.client.post('/api/generate', json=payload)
        self.assertEqual(response.status_code, 202)
        job = response.json()
        self.assertNotIn('image_data', job)
        self.assertNotIn('retry_prompt', job)
        await server.app.state.worker
        return (await self.client.get('/api/jobs/' + job['id'])).json()

    async def test_native_2k_generation_and_color_review(self):
        for width, height in ((2048, 1152), (1152, 2048), (2048, 2048)):
            with self.subTest(width=width, height=height):
                job = await self.generate(width=width, height=height)
                self.assertEqual(job['state'], 'done')
                with Image.open(self.output / job['id'] / 'image.png') as image:
                    self.assertEqual(image.size, (width, height))
                colors = await self.client.get(f"/api/jobs/{job['id']}/colors")
                self.assertEqual(colors.status_code, 200)
                self.assertEqual(colors.json()['coverage']['红'], 100)

    async def test_invalid_output_dimensions_are_rejected_before_render(self):
        for width, height in ((2048, 2064), (2064, 512), (1153, 2048), (496, 1024), (3840, 2160)):
            with self.subTest(width=width, height=height):
                response = await self.client.post('/api/generate', json={
                    'prompt': 'original', 'width': width, 'height': height,
                })
                self.assertEqual(response.status_code, 422)
        self.admit.assert_not_called()
        self.render.assert_not_called()
        self.assertEqual(server.history(), [])

    async def test_review_and_one_retry_hold_the_same_lock_and_use_original_source(self):
        reviews = []

        async def review(path, question, structured, lock):
            with server.render_lock_file() as probe, self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            reviews.append((question, structured, lock, path.is_file()))
            return {'verdict': 'fail', 'evidence': 'missing cup', 'fix': 'add cup'}

        with mock.patch.object(server, 'run_vision', side_effect=review), mock.patch.object(server, 'verify_lora'):
            job = await self.generate(image_data=source_image(), seed=0, lora='character', lora_scale=0.7,
                                      review_prompt='a cup', retry_prompt='another cup')
        self.assertEqual(job['state'], 'done')
        self.assertEqual(job['attempt'], 2)
        self.admit.assert_awaited_once()
        lock = self.admit.await_args.args[0]
        self.assertTrue(lock.closed)
        self.assertEqual(reviews, [('a cup', True, lock, True)] * 2)
        self.assertEqual([call.args[2] for call in self.render.await_args_list], [lock, lock])
        self.assertEqual(len(self.sources), 2)
        self.assertEqual(self.sources[0], self.sources[1])
        self.assertFalse(list(self.output.rglob('source.png')))
        for attempt in self.attempts:
            self.assertEqual((attempt['lora'], attempt['lora_scale'], attempt['seed']), ('character', 0.7, 0))
            self.assertTrue(attempt['effective_prompt'].endswith(attempt['prompt']))
        records = {item['id']: item for item in server.history()}
        self.assertEqual(set(records), {job['id'], job['result_id']})
        self.assertEqual(records[job['id']]['prompt'], 'original')
        self.assertEqual(records[job['result_id']]['retry_of'], job['id'])
        self.assertEqual(records[job['result_id']]['prompt'], 'another cup')
        self.assertEqual(job['first']['vision']['verdict'], 'fail')
        server.app.state.job = None
        self.assertEqual((await server.job_status(job['id']))['result_id'], job['result_id'])

    async def test_group_and_hidden_apply_to_both_retry_results(self):
        with mock.patch.object(server, 'run_vision', return_value={
                'verdict': 'fail', 'evidence': 'missing cup', 'fix': 'add cup'}):
            job = await self.generate(review_prompt='a cup', retry_prompt='another cup',
                                      group='候选', hidden=True)
        self.assertEqual(job['state'], 'done')
        self.assertEqual(server.history(), [])
        records = {record['id']: record for record in server.history('1')}
        self.assertEqual(set(records), {job['id'], job['result_id']})
        self.assertTrue(all(record['hidden'] and record['group'] == '候选' for record in records.values()))

    async def test_pass_uncertain_and_unavailable_stop_retries(self):
        for verdict in ('pass', 'uncertain', 'unavailable'):
            with self.subTest(verdict=verdict), mock.patch.object(server, 'run_vision') as review:
                if verdict == 'unavailable':
                    review.side_effect = TimeoutError()
                else:
                    review.return_value = {'verdict': verdict, 'evidence': 'observed', 'fix': ''}
                job = await self.generate(review_prompt='cup', retry_prompt='new cup',
                                          check_color='红' if verdict == 'pass' else '蓝')
                self.assertEqual(job['state'], 'done')
                self.assertEqual(job['vision']['verdict'], verdict)
                self.assertNotIn('first', job)
                review.assert_awaited_once()
        self.assertEqual(len(server.history()), 3)

    async def test_color_only_retry_without_vision(self):
        self.installed.return_value = False
        with mock.patch.object(server, 'run_vision') as review:
            job = await self.generate(check_color='蓝', check_box=[10, 20, 90, 80], retry_prompt='blue cup')
            review.assert_not_called()
        self.assertEqual(job['first']['color_percent'], 0)
        self.assertEqual(len(server.history()), 2)

    async def test_failed_retry_preserves_first_picture(self):
        async def draw_once(job, folder, lock):
            if job.get('attempt') == 2:
                raise RuntimeError('failed retry')
            await self.draw(job, folder, lock)

        self.render.side_effect = draw_once
        with self.assertLogs(level='ERROR'):
            job = await self.generate(check_color='蓝', retry_prompt='blue cup')
        self.assertEqual(job['state'], 'error')
        self.assertNotIn('result_id', job)
        self.assertEqual([item['id'] for item in server.history()], [job['id']])
        self.assertEqual(len(list(self.output.iterdir())), 1)

    async def test_large_jpeg_is_downsampled_before_vision_and_preserves_orientation(self):
        data = io.BytesIO()
        exif = Image.Exif()
        exif[274] = 6
        Image.new('RGB', (3200, 5600), 'green').save(data, format='JPEG', exif=exif)
        source = 'data:image/jpeg;base64,' + base64.b64encode(data.getvalue()).decode()

        async def inspect(path, *_):
            with Image.open(path) as normalized:
                self.assertEqual(normalized.size, (2800, 1600))
                self.assertEqual(normalized.format, 'PNG')
                self.assertNotIn(274, normalized.getexif())
            return {'answer': 'green reference'}

        with mock.patch.object(server, 'run_vision', side_effect=inspect) as worker:
            response = await self.client.post('/api/vision', json={'image_data': source, 'question': 'what?'})
            self.assertEqual(response.status_code, 202)
            await server.app.state.worker
            result = (await self.client.get('/api/jobs/' + response.json()['id'])).json()
        worker.assert_awaited_once()
        self.assertEqual(result['state'], 'done', result)
        self.assertEqual(result['vision']['answer'], 'green reference')
        self.assertEqual(server.history(), [])

        # The draft is not trusted: if it does not reduce the image, never decode it.
        with mock.patch('PIL.JpegImagePlugin.JpegImageFile.draft', return_value=None), \
                mock.patch.object(server.ImageOps, 'exif_transpose') as transpose:
            with self.assertRaisesRegex(server.SourceImageError, '16,777,216'):
                server.normalize_source_image(source)
            transpose.assert_not_called()

        with mock.patch.object(server, 'MAX_JPEG_PIXELS', server.MAX_SOURCE_PIXELS), \
                mock.patch.object(server.Image, 'open') as open_image:
            with self.assertRaisesRegex(server.SourceImageError, '16,777,216'):
                server.normalize_source_image(source)
            open_image.assert_not_called()

    async def test_source_error_reports_the_cause_without_starting_a_model(self):
        invalid = source_image().replace('image/png', 'image/jpeg')
        with mock.patch.object(server, 'run_vision') as worker:
            response = await self.client.post('/api/vision', json={'image_data': invalid, 'question': 'what?'})
            self.assertEqual(response.status_code, 202)
            await server.app.state.worker
            vision = (await self.client.get('/api/jobs/' + response.json()['id'])).json()
        render = await self.generate(image_data=invalid)
        self.assertEqual(vision['state'], 'error')
        self.assertEqual(render['state'], 'error')
        self.assertIn('重新导出', vision['message'])
        self.assertEqual(vision['message'], render['message'])
        self.assertNotIn(invalid, str(vision))
        worker.assert_not_called()
        self.admit.assert_not_called()
        self.render.assert_not_called()
        self.assertEqual(server.history(), [])

    async def test_vision_accepts_history_and_keeps_answer_out_of_status_and_gallery(self):
        image = await self.generate()
        with mock.patch.object(server, 'run_vision', return_value={'answer': 'a cup'}) as review:
            job = await server.start_vision(server.VisionRequest(image_id=image['id'], question='what?'))
            await server.app.state.worker
        self.assertEqual(review.await_args.args[:3], (self.output / image['id'] / 'image.png', 'what?', False))
        self.assertNotIn('vision', (await server.status())['job'])
        server.app.state.job = None
        self.assertEqual((await server.job_status(job['id']))['vision']['answer'], 'a cup')
        self.assertEqual(len(server.history()), 1)

    async def test_cancel_blocks_competing_jobs_and_cleans_up_before_unlocking(self):
        started = asyncio.Event()

        async def pending(*args):
            started.set()
            await asyncio.Event().wait()

        payload = {'image_data': source_image(), 'question': 'what?'}
        with mock.patch.object(server, 'run_vision', side_effect=pending) as review:
            job = (await self.client.post('/api/vision', json=payload)).json()
            await asyncio.wait_for(started.wait(), 2)
            self.assertEqual((await self.client.post('/api/vision', json=payload)).status_code, 409)
            self.assertEqual((await self.client.post('/api/generate', json={'prompt': 'cat'})).status_code, 409)
            cancelled = await self.client.post('/api/cancel/' + job['id'])
            self.assertEqual(cancelled.json()['state'], 'cancelled')
            self.assertFalse(review.await_args.args[0].exists())
            self.assertTrue(review.await_args.args[3].closed)
        self.assertEqual(server.history(), [])

    async def test_invalid_inputs_and_missing_installation(self):
        params = {'question': 'what?', 'image_data': source_image()}
        for invalid in ({'question': 'what?'}, dict(params, image_id=server.new_job_id())):
            self.assertEqual((await self.client.post('/api/vision', json=invalid)).status_code, 422)
        for fields in ({'retry_prompt': 'b'}, {'retry_prompt': 'a', 'review_prompt': 'a'},
                       {'check_box': [10, 10, 5, 90]}):
            response = await self.client.post('/api/generate', json=dict(prompt='a', **fields))
            self.assertEqual(response.status_code, 422)
        self.installed.return_value = False
        self.assertEqual((await self.client.post('/api/vision', json=params)).status_code, 503)
        self.admit.assert_not_called()
        self.assertEqual((await self.generate())['state'], 'done')

    async def test_malformed_worker_output_never_triggers_a_retry(self):
        script = self.root / 'script'
        script.mkdir()
        (script / 'vision.py').write_text("""import json, os, sys
os.fstat(int(sys.argv[1]))
assert json.load(sys.stdin)['review']
assert os.environ['HF_HUB_OFFLINE'] == '1'
print(json.dumps({'verdict': 'fail'}))
""")
        with mock.patch.object(server, 'ROOT', self.root), mock.patch.object(server.vision, 'PYTHON', sys.executable):
            with self.assertLogs(level='WARNING'):
                job = await self.generate(review_prompt='cup', retry_prompt='blue cup')
        self.assertEqual(job['vision']['verdict'], 'unavailable')
        self.render.assert_awaited_once()
