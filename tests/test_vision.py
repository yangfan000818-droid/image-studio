import asyncio
import base64
import fcntl
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import httpx
from PIL import Image

import server
from script import vision as vision_worker


def source_image():
    data = io.BytesIO()
    Image.new('RGB', (32, 24), 'green').save(data, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(data.getvalue()).decode()


class VisionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(server, 'krea_available', return_value=False))
        self.enterContext(mock.patch.object(server.prompt_budget, 'measure', return_value={'remaining': 500}))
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

    async def draw(self, job, folder, lock, *, shared=None):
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

    async def assert_saved_batch(self, job):
        server.app.state.job = None
        server.app.state.terminal_jobs.clear()
        restored = await server.job_status(job['id'])
        for key in ('id', 'state', 'batch_ids', 'result_id', 'batch_index', 'elapsed_seconds'):
            self.assertEqual(restored.get(key), job.get(key), key)
        self.assertEqual(server.history_item(job['id'])['state'], 'done')

    async def test_batch_saves_in_order_under_one_lock_and_returns_real_terminal_state(self):
        client = 'abcd' * 8
        job = await self.generate(batch={'field': 'steps', 'values': [6, 9, 12]}, client_id=client,
                                  image_data=source_image(), hidden=True, group='对照')
        self.assertEqual(job['state'], 'done')
        self.assertEqual(job['batch_ids'][0], job['id'])
        self.assertEqual(job['batch_ids'][-1], job['result_id'])
        self.assertEqual(len(set(job['batch_ids'])), 3)
        self.assertEqual(len({item['seed'] for item in self.attempts}), 1)
        self.assertEqual(len(set(self.sources)), 1)
        self.admit.assert_awaited_once()
        self.assertEqual(server.history(), [])
        for number, ident in enumerate(job['batch_ids'], 1):
            saved = server.history_item(ident)
            self.assertEqual((saved['batch_index'], saved['batch_id']), (number, job['id']))
            self.assertEqual(saved['steps'], [6, 9, 12][number - 1])
            self.assertEqual(saved['group'], '对照')
            self.assertNotIn('batch_ids', saved)
            self.assertIn('total', saved['timings'])
        self.assertFalse(list(self.output.rglob('source.png')))
        self.assertEqual((await server.cancel_by_client(client))['state'], 'done')
        self.assertNotIn(client, server.app.state.pending_cancellations)
        await self.generate()
        self.assertEqual((await server.cancel_by_client(client))['state'], 'done')
        await self.assert_saved_batch(job)

    async def test_batch_cancel_keeps_completed_images_and_skips_remaining_steps(self):
        started = asyncio.Event()

        async def render(job, folder, lock, *, shared):
            if job['batch_index'] == 2:
                started.set()
                await asyncio.Event().wait()
            await self.draw(job, folder, lock)

        self.render.side_effect = render
        response = await self.client.post('/api/generate', json={
            'prompt': 'boat', 'batch': {'field': 'seed', 'values': [0, 1, 2]}})
        ident = response.json()['id']
        await asyncio.wait_for(started.wait(), 3)
        conflict = await self.client.post('/api/history/clear', json={'ids': [ident]})
        self.assertEqual(conflict.status_code, 409)
        job = (await self.client.post('/api/cancel/' + ident)).json()
        self.assertEqual(job['state'], 'cancelled')
        self.assertEqual(job['batch_ids'], [ident])
        self.assertNotIn('result_id', job)
        self.assertEqual(self.render.await_count, 2)
        self.assertEqual([item['seed'] for item in server.history()], [0])
        self.assertEqual(len(list(self.output.iterdir())), 1)
        await self.assert_saved_batch(job)

    async def test_batch_failure_keeps_only_successfully_published_results(self):
        async def fail_second(job, folder, lock, *, shared):
            if job['batch_index'] == 2:
                raise RuntimeError('second image failed')
            await self.draw(job, folder, lock)

        self.render.side_effect = fail_second
        with self.assertLogs(level='ERROR'):
            job = await self.generate(batch={'field': 'image_strength', 'values': [0, 0.5, 1]},
                                      image_data=source_image())
        self.assertEqual(job['state'], 'error')
        self.assertEqual(job['batch_ids'], [job['id']])
        self.assertNotIn('result_id', job)
        self.assertGreater(job['elapsed_seconds'], 0)
        self.assertEqual(self.render.await_count, 2)
        self.assertEqual([item['image_strength'] for item in server.history()], [0])
        self.assertEqual(list(self.output.iterdir()), [self.output / job['id']])
        self.assertIsNone(server.app.state.active_source)
        await self.assert_saved_batch(job)

    async def test_source_link_failure_does_not_publish_a_nonexistent_second_image(self):
        link = server.os.link

        def fail_second(source, dest):
            if dest.parent.name == 'image-2':
                raise OSError('link failed')
            link(source, dest)

        with mock.patch.object(server.os, 'link', side_effect=fail_second), self.assertLogs(level='ERROR'):
            job = await self.generate(image_data=source_image(), batch={'field': 'seed', 'values': [0, 1]})
        self.assertEqual(job['state'], 'error')
        self.assertNotIn('result_id', job)
        self.assertEqual(job['batch_ids'], [job['id']])
        await self.assert_saved_batch(job)

    async def test_missing_tokenizer_rejects_generation_before_handoff(self):
        with mock.patch.object(server.prompt_budget, 'measure', side_effect=FileNotFoundError):
            for endpoint in ('tokens', 'generate'):
                response = await self.client.post('/api/' + endpoint, json={'prompt': 'boat'})
                self.assertEqual(response.status_code, 503)
                self.assertIn('分词器', response.json()['detail'])
        self.admit.assert_not_called()
        self.assertIsNone(server.app.state.submission)

    async def test_batch_rejected_before_handoff(self):
        duplicate = await self.client.post('/api/generate', json={
            'prompt': 'boat', 'image_data': source_image(), 'steps': 9,
            'batch': {'field': 'image_strength', 'values': [0.5, 0.55]}})
        self.assertEqual(duplicate.status_code, 422)
        self.assertIn('重绘起点', duplicate.text)
        for field, values in [('steps', [1, 0]), ('seed', [0, False]), ('seed', [2, 2]),
                              ('lora_scale', [0.5, 1]), ('image_strength', [0, 1]), ('steps', [1, 2.5]),
                              ('control_strength', [0, 1]), ('seed', [0]), ('seed', list(range(9)))]:
            response = await self.client.post('/api/generate', json={
                'prompt': 'boat', 'batch': {'field': field, 'values': values}})
            self.assertEqual(response.status_code, 422, (field, values))
        self.admit.assert_not_called()

    async def test_token_budget_checks_effective_prompt_and_retry_before_start(self):
        def count(weights, text):
            count = 513 if text.endswith('long') else 512
            return {'tokens': count, 'limit': 512, 'remaining': 512 - count, 'overflow': '末尾'}

        with mock.patch.object(server.prompt_budget, 'measure', side_effect=count) as measure, \
                mock.patch.object(server, 'verify_lora'):
            response = await self.client.post('/api/tokens', json={'prompt': 'boat', 'lora': 'character'})
            self.assertTrue(response.json()['trigger_added'])
            effective = measure.call_args.args[1]
            await self.generate(lora='character')
            self.assertEqual(measure.call_args.args[1], self.attempts[0]['effective_prompt'])
            self.assertNotEqual(effective, 'boat')
            for payload in ({'prompt': 'long'}, {'prompt': 'boat', 'retry_prompt': 'long', 'review_prompt': 'test'}):
                response = await self.client.post('/api/generate', json=payload)
                self.assertEqual(response.status_code, 422)
                self.assertIn('513', response.json()['detail'])
                self.assertIn('末尾', response.json()['detail'])
            self.admit.assert_awaited_once()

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
            preview = await self.client.get(f"/api/jobs/{server.app.state.job['id']}/source.png")
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.headers['content-type'], 'image/png')
            self.assertEqual(preview.headers['cache-control'], 'no-store')
            self.assertEqual(preview.content, (path.parent / 'source.png').read_bytes())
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
        self.assertIsNone(server.app.state.active_source)
        self.assertNotIn('has_source', job)
        for record in records.values():
            self.assertNotIn('has_source', record)
        self.assertNotIn('has_source', server.app.state.terminal_jobs[job['id']]['job'])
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
        async def draw_once(job, folder, lock, *, shared=None):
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

    async def test_generate_snapshots_mode_immediately(self):
        for fields, expected in (({}, 'text-to-image'),
                                 ({'image_data': source_image()}, 'image-to-image')):
            with self.subTest(mode=expected):
                response = await self.client.post('/api/generate', json={
                    'width': 512, 'height': 512, 'prompt': 'original', **fields})
                self.assertEqual(response.status_code, 202)
                job = response.json()
                self.assertEqual((job['state'], job['mode']), ('queued', expected))
                await server.app.state.worker

    async def test_active_source_preview_for_image_to_image(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def draw(job, folder, lock):
            started.set()
            await release.wait()
            await self.draw(job, folder, lock)

        self.render.side_effect = draw
        response = await self.client.post('/api/generate', json={
            'width': 512, 'height': 512, 'prompt': 'original', 'image_data': source_image()})
        self.assertEqual(response.status_code, 202)
        initial = response.json()
        self.assertEqual((initial['state'], initial['mode']), ('queued', 'image-to-image'))
        job_id = initial['id']
        try:
            await asyncio.wait_for(started.wait(), 2)
            status_job = (await self.client.get('/api/status')).json()['job']
            self.assertTrue(status_job['has_source'])
            self.assertEqual((status_job['source_width'], status_job['source_height']), (32, 24))
            preview = await self.client.get(f'/api/jobs/{job_id}/source.png')
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.headers['content-type'], 'image/png')
            self.assertEqual(preview.headers['cache-control'], 'no-store')
            with Image.open(io.BytesIO(preview.content)) as image:
                self.assertEqual((image.format, image.size), ('PNG', (32, 24)))
            for invalid in ('invalid', job_id + 'x', server.new_job_id()):
                self.assertEqual((await self.client.get(
                    f'/api/jobs/{invalid}/source.png')).status_code, 404)
        finally:
            release.set()
            await asyncio.wait_for(server.app.state.worker, 3)
        self.assertEqual((await self.client.get(f'/api/jobs/{job_id}/source.png')).status_code, 404)
        self.assertIsNone(server.app.state.active_source)
        done = (await self.client.get('/api/jobs/' + job_id)).json()
        self.assertEqual(done['state'], 'done')
        self.assertNotIn('has_source', done)
        record = json.loads((self.output / job_id / 'params.json').read_text())
        self.assertNotIn('has_source', record)

    async def test_cancelled_image_to_image_source_preview_is_gone(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def draw(job, folder, lock):
            started.set()
            await release.wait()
            await self.draw(job, folder, lock)

        self.render.side_effect = draw
        response = await self.client.post('/api/generate', json={
            'width': 512, 'height': 512, 'prompt': 'original', 'image_data': source_image()})
        job_id = response.json()['id']
        await asyncio.wait_for(started.wait(), 2)
        try:
            self.assertEqual((await self.client.get(
                f'/api/jobs/{job_id}/source.png')).status_code, 200)
            cancelled = await self.client.post('/api/cancel/' + job_id)
            self.assertEqual(cancelled.json()['state'], 'cancelled')
        finally:
            release.set()
            await asyncio.gather(server.app.state.worker, return_exceptions=True)
        self.assertEqual((await self.client.get(f'/api/jobs/{job_id}/source.png')).status_code, 404)
        self.assertIsNone(server.app.state.active_source)
        self.assertNotIn('has_source', server.app.state.terminal_jobs[job_id]['job'])

    async def test_active_vision_source_preview_and_status_metadata(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def inspect(path, question, review, lock):
            started.set()
            await release.wait()
            return {'answer': 'a cup'}

        with mock.patch.object(server, 'run_vision', side_effect=inspect):
            response = await self.client.post('/api/vision', json={
                'image_data': source_image(), 'question': 'what is it?'})
            self.assertEqual(response.status_code, 202)
            job = response.json()
            self.assertEqual((job['state'], job['mode'], job['review'], job['question']),
                             ('queued', 'vision', False, 'what is it?'))
            self.assertNotIn('source_image_id', job)
            try:
                await asyncio.wait_for(started.wait(), 2)
                status_job = (await self.client.get('/api/status')).json()['job']
                self.assertNotIn('vision', status_job)
                self.assertEqual(status_job['question'], 'what is it?')
                self.assertFalse(status_job['review'])
                self.assertEqual(status_job['mode'], 'vision')
                self.assertTrue(status_job['has_source'])
                preview = await self.client.get(f"/api/jobs/{job['id']}/source.png")
                self.assertEqual(preview.status_code, 200)
                self.assertEqual(preview.headers['content-type'], 'image/png')
                self.assertEqual(preview.headers['cache-control'], 'no-store')
                with Image.open(io.BytesIO(preview.content)) as image:
                    self.assertEqual(image.size, (32, 24))
                self.assertEqual((await self.client.get(
                    f'/api/jobs/{server.new_job_id()}/source.png')).status_code, 404)
            finally:
                release.set()
                await asyncio.wait_for(server.app.state.worker, 3)
        self.assertEqual((await self.client.get(f"/api/jobs/{job['id']}/source.png")).status_code, 404)
        self.assertIsNone(server.app.state.active_source)
        final = (await self.client.get('/api/jobs/' + job['id'])).json()
        self.assertEqual(final['vision']['answer'], 'a cup')
        self.assertEqual(final['question'], 'what is it?')
        self.assertNotIn('has_source', final)
        self.assertNotIn('has_source', server.app.state.terminal_jobs[job['id']]['job'])

    async def test_vision_image_id_preview_reports_source_image_id(self):
        image = await self.generate()
        started = asyncio.Event()
        release = asyncio.Event()

        async def inspect(path, question, review, lock):
            started.set()
            await release.wait()
            return {'verdict': 'pass', 'evidence': 'red', 'fix': ''}

        with mock.patch.object(server, 'run_vision', side_effect=inspect):
            response = await self.client.post('/api/vision', json={
                'image_id': image['id'], 'question': 'check', 'review': True})
            self.assertEqual(response.status_code, 202)
            job = response.json()
            self.assertEqual((job['mode'], job['review'], job['question'], job['source_image_id']),
                             ('vision', True, 'check', image['id']))
            try:
                await asyncio.wait_for(started.wait(), 2)
                status_job = (await self.client.get('/api/status')).json()['job']
                self.assertNotIn('vision', status_job)
                self.assertEqual((status_job['mode'], status_job['review'], status_job['question'],
                                  status_job['source_image_id'], status_job['has_source']),
                                 ('vision', True, 'check', image['id'], True))
                preview = await self.client.get(f"/api/jobs/{job['id']}/source.png")
                self.assertEqual(preview.status_code, 200)
                self.assertEqual(preview.headers['content-type'], 'image/png')
                self.assertEqual(preview.content,
                                 (self.output / image['id'] / 'image.png').read_bytes())
            finally:
                release.set()
                await asyncio.wait_for(server.app.state.worker, 3)
        self.assertEqual((await self.client.get(f"/api/jobs/{job['id']}/source.png")).status_code, 404)
        self.assertIsNone(server.app.state.active_source)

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
            preview = await self.client.get(f"/api/jobs/{job['id']}/source.png")
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.headers['content-type'], 'image/png')
            self.assertEqual(preview.headers['cache-control'], 'no-store')
            self.assertEqual((await self.client.post('/api/vision', json=payload)).status_code, 409)
            self.assertEqual((await self.client.post('/api/generate', json={'prompt': 'cat'})).status_code, 409)
            cancelled = await self.client.post('/api/cancel/' + job['id'])
            self.assertEqual(cancelled.json()['state'], 'cancelled')
            self.assertFalse(review.await_args.args[0].exists())
            self.assertTrue(review.await_args.args[3].closed)
        self.assertEqual((await self.client.get(f"/api/jobs/{job['id']}/source.png")).status_code, 404)
        self.assertIsNone(server.app.state.active_source)
        self.assertNotIn('has_source', server.app.state.terminal_jobs[job['id']]['job'])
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

    async def test_vision_worker_noise_on_stderr_does_not_corrupt_json_stdout(self):
        script = self.root / 'script'
        script.mkdir()
        (script / 'vision.py').write_text("""import json, sys
request = json.load(sys.stdin)
if request['review']:
    result = {'evidence': 'visible cup', 'verdict': 'pass', 'fix': ''}
else:
    result = {'answer': 'a cup'}
sys.stderr.write('library warning noise\\n')
print(json.dumps(result))
""")
        with mock.patch.object(server, 'ROOT', self.root), \
                mock.patch.object(server.vision, 'PYTHON', sys.executable):
            with server.render_lock_file() as lock:
                plain = await server.run_vision(self.root / 'image.png', 'what?', False, lock)
                review = await server.run_vision(self.root / 'image.png', 'what?', True, lock)
        self.assertEqual(plain['answer'], 'a cup')
        self.assertEqual(review['verdict'], 'pass')
        self.assertEqual(review['evidence'], 'visible cup')

    async def test_vision_worker_failure_codes_map_to_safe_user_messages(self):
        script = self.root / 'script'
        script.mkdir()
        question = 'SECRET_QUESTION_73c9'
        answer = 'SECRET_ANSWER_51ab'
        expected = {
            'memory_pressure': '系统内存压力较高，请稍后重试看图。',
            'truncated': '视觉模型输出过长被截断，请精简问题或改用更具体的描述后重试。',
        }
        for code, message in expected.items():
            with self.subTest(code=code):
                (script / 'vision.py').write_text(
                    "import json, sys\n"
                    "request = json.load(sys.stdin)\n"
                    "answer = %r\n"
                    "sys.stderr.write('noise ' + request['question'] + '\\n')\n"
                    "sys.stderr.write('VISION_ERROR:%s:failed q=' + request['question']"
                    " + ' a=' + answer + '\\n')\n"
                    "sys.stdout.write(answer)\n"
                    "sys.exit(1)\n" % (answer, code))
                with mock.patch.object(server, 'ROOT', self.root), \
                        mock.patch.object(server.vision, 'PYTHON', sys.executable), \
                        self.assertLogs(level='WARNING') as logs:
                    response = await self.client.post('/api/vision', json={
                        'image_data': source_image(), 'question': question})
                    self.assertEqual(response.status_code, 202)
                    await server.app.state.worker
                    result = (await self.client.get('/api/jobs/' + response.json()['id'])).json()
                self.assertEqual(result['state'], 'error')
                self.assertEqual(result['message'], message)
                joined = '\n'.join(logs.output)
                self.assertIn(code, joined)
                self.assertNotIn(question, joined)
                self.assertNotIn(answer, joined)
                self.assertEqual(result['question'], question)
                self.assertNotIn(question, result.get('message', ''))
                self.assertNotIn(answer, str(result))

    async def test_vision_worker_empty_stdout_fails_safely_without_index_error(self):
        script = self.root / 'script'
        script.mkdir()
        (script / 'vision.py').write_text("""import sys
sys.stdin.read()
sys.stderr.write('warning only\\n')
""")
        with mock.patch.object(server, 'ROOT', self.root), \
                mock.patch.object(server.vision, 'PYTHON', sys.executable), \
                self.assertLogs(level='WARNING') as logs:
            response = await self.client.post('/api/vision', json={
                'image_data': source_image(), 'question': 'what?'})
            self.assertEqual(response.status_code, 202)
            await server.app.state.worker
            result = (await self.client.get('/api/jobs/' + response.json()['id'])).json()
        self.assertEqual(result['state'], 'error')
        self.assertEqual(result['message'], '视觉模型返回了无效结果，请稍后重试。')
        joined = '\n'.join(logs.output)
        self.assertIn('invalid_output', joined)
        self.assertNotIn('IndexError', joined)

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


class VisionWorkerUnitTests(unittest.TestCase):
    def run_infer(self, *, review, text, generation_tokens=10,
                  finish_reason='stop', missing_finish_reason=False):
        result = types.SimpleNamespace(text=text, generation_tokens=generation_tokens)
        if not missing_finish_reason:
            result.finish_reason = finish_reason
        calls = {}

        def generate(model, processor, prompt, **kwargs):
            calls.update(kwargs)
            return result

        def load(path, trust_remote_code=False):
            return types.SimpleNamespace(config={}), object()

        def apply_chat_template(processor, config, messages, num_images=1):
            return 'prompt'

        mx = types.ModuleType('mlx.core')
        mx.set_cache_limit = lambda *args: None
        mx.set_memory_limit = lambda *args: None
        mlx = types.ModuleType('mlx')
        mlx.core = mx
        mlx_vlm = types.ModuleType('mlx_vlm')
        mlx_vlm.load = load
        mlx_vlm.generate = generate
        prompt_utils = types.ModuleType('mlx_vlm.prompt_utils')
        prompt_utils.apply_chat_template = apply_chat_template
        mlx_vlm.prompt_utils = prompt_utils
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'image.png'
            Image.new('RGB', (8, 8), 'white').save(path)
            with mock.patch.dict(sys.modules, {
                'mlx': mlx,
                'mlx.core': mx,
                'mlx_vlm': mlx_vlm,
                'mlx_vlm.prompt_utils': prompt_utils,
            }):
                return vision_worker.infer(path, 'what?', review), calls

    def test_infer_truncation_uses_finish_reason_before_token_count(self):
        review_text = '{"evidence": "ok", "verdict": "pass", "fix": ""}'
        with self.assertRaises(vision_worker.VisionFailure) as caught:
            self.run_infer(review=True, text=review_text, generation_tokens=10,
                           finish_reason='length')
        self.assertEqual(caught.exception.code, 'truncated')
        self.assertEqual(str(caught.exception), 'Vision answer truncated')
        parsed, calls = self.run_infer(review=True, text=review_text,
                                       generation_tokens=640, finish_reason='stop')
        self.assertEqual(parsed['verdict'], 'pass')
        self.assertEqual(calls['max_tokens'], 640)
        with self.assertRaises(vision_worker.VisionFailure) as caught:
            self.run_infer(review=True, text=review_text, generation_tokens=640,
                           finish_reason=None)
        self.assertEqual(caught.exception.code, 'truncated')
        with self.assertRaises(vision_worker.VisionFailure) as caught:
            self.run_infer(review=False, text='a cup', generation_tokens=960,
                           finish_reason=None)
        self.assertEqual(caught.exception.code, 'truncated')
        parsed, calls = self.run_infer(review=False, text='a cup',
                                       generation_tokens=960, finish_reason='stop')
        self.assertEqual(parsed, {'answer': 'a cup'})
        self.assertEqual(calls['max_tokens'], 960)
        parsed, _ = self.run_infer(review=False, text='a cup',
                                   generation_tokens=959, finish_reason=None)
        self.assertEqual(parsed, {'answer': 'a cup'})
        with self.assertRaises(vision_worker.VisionFailure) as caught:
            self.run_infer(review=False, text='a cup', generation_tokens=960,
                           missing_finish_reason=True)
        self.assertEqual(caught.exception.code, 'truncated')
        with self.assertRaises(vision_worker.VisionFailure) as caught:
            self.run_infer(review=False, text='   ', generation_tokens=10, finish_reason='stop')
        self.assertEqual(caught.exception.code, 'empty_answer')

    def test_extract_review_json_handles_fences_prose_and_invalid_output(self):
        review = {'evidence': '可见一个带 {花括号} 的杯子', 'verdict': 'pass', 'fix': ''}
        payload = json.dumps(review, ensure_ascii=False)
        self.assertEqual(vision_worker.extract_review_json(payload), review)
        self.assertEqual(vision_worker.extract_review_json(f'```json\n{payload}\n```'), review)
        self.assertEqual(vision_worker.extract_review_json(f'```JSON\n{payload}\n```'), review)
        self.assertEqual(vision_worker.extract_review_json(f'观察如下：{payload}\n以上。'), review)
        for invalid in ('', 'not json', '[1, 2]', '{"evidence": "x"'):
            with self.subTest(invalid=invalid), \
                    self.assertRaises(vision_worker.VisionFailure) as caught:
                vision_worker.extract_review_json(invalid)
            self.assertEqual(caught.exception.code, 'invalid_json')
            self.assertEqual(str(caught.exception), 'Review response is not a valid JSON object')

    def test_check_pressure_accepts_level_one_and_waits_for_recovery(self):
        command = ['/usr/sbin/sysctl', '-n', 'kern.memorystatus_vm_pressure_level']
        with mock.patch.object(vision_worker.subprocess, 'check_output',
                               return_value=b'1\n') as check, \
                mock.patch.object(vision_worker.time, 'sleep') as sleep:
            vision_worker.check_pressure()
        check.assert_called_once_with(command, timeout=3)
        sleep.assert_not_called()
        with mock.patch.object(vision_worker.subprocess, 'check_output',
                               side_effect=[b'2\n', b'1\n']) as check, \
                mock.patch.object(vision_worker.time, 'sleep') as sleep:
            vision_worker.check_pressure()
        self.assertEqual(check.call_count, 2)
        sleep.assert_called_once_with(0.5)

    def test_check_pressure_rejects_level_four_and_persistent_level_two(self):
        with mock.patch.object(vision_worker.subprocess, 'check_output',
                               return_value=b'2\n') as check, \
                mock.patch.object(vision_worker.time, 'sleep') as sleep:
            with self.assertRaises(vision_worker.VisionFailure) as caught:
                vision_worker.check_pressure(wait_seconds=1.0, poll_interval=0.5)
        self.assertEqual(caught.exception.code, 'memory_pressure')
        self.assertEqual(str(caught.exception), 'Memory pressure prevents vision inference')
        self.assertEqual(check.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        with mock.patch.object(vision_worker.subprocess, 'check_output',
                               return_value=b'4\n') as check, \
                mock.patch.object(vision_worker.time, 'sleep') as sleep:
            with self.assertRaises(vision_worker.VisionFailure) as caught:
                vision_worker.check_pressure()
        self.assertEqual(caught.exception.code, 'memory_pressure')
        check.assert_called_once()
        sleep.assert_not_called()
        with mock.patch.object(vision_worker.subprocess, 'check_output',
                               return_value=b'3\n') as check:
            with self.assertRaises(vision_worker.VisionFailure) as caught:
                vision_worker.check_pressure()
        self.assertEqual(caught.exception.code, 'memory_pressure')
        check.assert_called_once()

    def test_normalize_vision_image_composites_transparency_on_white(self):
        source = Image.new('RGBA', (4, 4), (0, 0, 0, 0))
        source.putpixel((1, 1), (0, 0, 0, 255))
        normalized = vision_worker.normalize_vision_image(source)
        self.assertEqual(normalized.mode, 'RGB')
        self.assertEqual(normalized.getpixel((0, 0)), (255, 255, 255))
        self.assertEqual(normalized.getpixel((1, 1)), (0, 0, 0))
        dirty = Image.new('RGBA', (4, 4), (255, 0, 0, 0))
        self.assertEqual(vision_worker.normalize_vision_image(dirty).getpixel((0, 0)),
                         (255, 255, 255))
        palette = Image.new('P', (4, 4), 0)
        palette.putpalette([0, 0, 0, 0, 0, 0] + [0] * 762)
        palette.info['transparency'] = 0
        self.assertEqual(vision_worker.normalize_vision_image(palette).getpixel((0, 0)),
                         (255, 255, 255))
        opaque = Image.new('RGB', (4, 4), (10, 20, 30))
        normalized = vision_worker.normalize_vision_image(opaque)
        self.assertEqual(normalized.mode, 'RGB')
        self.assertEqual(normalized.getpixel((0, 0)), (10, 20, 30))
