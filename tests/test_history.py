import asyncio
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

import server


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    older = '20261225-100001-a0000001'
    newer = '20261225-100002-a0000002'
    missing = '20261225-100003-a0000003'

    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(server.prompt_budget, 'measure', return_value={'remaining': 500}))
        self.output = root / 'output'
        self.enterContext(patch.object(server, 'OUTPUT', self.output))
        self.enterContext(patch.object(server, 'OMLX', root / 'omlx'))
        await self.enterAsyncContext(server.app.router.lifespan_context(server.app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1:7860'))

    def save(self, image_id, **fields):
        folder = self.output / image_id
        folder.mkdir()
        Image.new('RGB', (16, 16)).save(folder / 'image.png')
        record = dict(id=image_id, width=16, height=16, steps=9, prompt='test', **fields)
        server.save_image(folder, record)
        return folder

    async def get_history(self, query=''):
        response = await self.client.get('/api/history' + query)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def fake_trash(self):
        def run(args, **kwargs):
            self.assertEqual(args[0], '/usr/bin/trash')
            for folder in args[1:]:
                shutil.rmtree(folder)
        return patch.object(server.subprocess, 'run', side_effect=run)

    async def clear(self, *ids):
        return await self.client.post('/api/history/clear', json={'ids': list(ids)})

    async def test_history_opt_in_keeps_hidden_results_addressable(self):
        self.save(self.older)
        self.save(self.newer, group='候选', hidden=True)
        self.assertEqual([item['id'] for item in await self.get_history()], [self.older])
        self.assertEqual([item['id'] for item in await self.get_history('?show=0')], [self.older])
        self.assertEqual([item['id'] for item in await self.get_history('?show=1')],
                         [self.newer, self.older])
        for endpoint in ('jobs', 'history'):
            record = await self.client.get(f'/api/{endpoint}/{self.newer}')
            self.assertEqual(record.status_code, 200)
            self.assertEqual(record.json()['group'], '候选')
            self.assertTrue(record.json()['hidden'])
        image = await self.client.get(f'/images/{self.newer}/image.png')
        self.assertEqual(image.status_code, 200)

    async def test_templates_expose_only_valid_base_settings(self):
        root = self.output.parent
        folder = root / 'script' / 'example'
        folder.mkdir(parents=True)
        settings = dict(id='boat', name='帆船', prompt='sailboat', width=1024, height=1280, steps=9,
                        review_prompt='blue sail', lora=None, lora_scale=None, seed=0, swap_hints={'color': 'blue'})
        (folder / 'boat.json').write_text(json.dumps(settings))
        (folder / 'duplicate.json').write_text(json.dumps(settings))
        (folder / 'bad.json').write_text(json.dumps(dict(settings, id='bad', width=100)))
        (folder / 'broken.json').write_text('{')
        (folder / 'legacy.json').write_text(json.dumps({'id': 'legacy', 'prompt': 'boat'}))
        (folder / 'pair.json').write_text(json.dumps(dict(id='pair', model='krea-2', prompt='boat',
                                                         lora='lumia-2-5d', lora2='auroral-nostalgia', lora2_scale=0.35)))
        with patch.object(server, 'ROOT', root), patch.object(server, 'krea_available', return_value=True):
            response = await self.client.get('/api/templates')
        self.assertEqual(response.status_code, 200)
        expected = {key: value for key, value in settings.items() if key not in ('id', 'swap_hints')}
        preset, legacy, pair = response.json()
        self.assertEqual((pair['model'], pair['lora_scale'], pair['lora2'], pair['lora2_scale']),
                         ('krea-2', 0.5, 'auroral-nostalgia', 0.35))
        self.assertEqual(preset, dict(expected, mode='text-to-image'))
        self.assertEqual((legacy['steps'], legacy['lora']), (9, None))
        self.assertNotIn('model', legacy)

    async def test_gallery_index_tracks_edits_and_fetches_one_page_in_requested_order(self):
        self.save(self.older)
        self.save(self.newer, hidden=True)
        index = (await self.client.get('/api/gallery')).json()
        self.assertEqual([item['id'] for item in index], [self.older])
        self.assertNotIn('prompt', index[0])
        self.assertEqual([r['id'] for r in await self.get_history('?limit=1')], [self.older])
        self.assertEqual([r['id'] for r in await self.get_history('?show=1&limit=1')], [self.newer])
        ids = [self.older, self.newer]
        response = await self.client.post('/api/history/page', json={'ids': ids})
        self.assertEqual([item['id'] for item in response.json()], [self.older])
        await self.client.post('/api/history/update', json={'ids': ids, 'group': '新组'})
        updated = (await self.client.get('/api/gallery?show=1')).json()
        self.assertEqual([item['group'] for item in updated], ['新组', '新组'])
        self.assertNotEqual(index[0]['version'], updated[1]['version'])
        response = await self.client.post('/api/history/page', json={'ids': ids, 'show_hidden': True})
        self.assertEqual([item['id'] for item in response.json()], ids)

    async def test_group_hide_and_restore_existing_images(self):
        self.save(self.older, seed=42)
        self.save(self.newer)
        server.app.state.job = {'id': self.newer, 'state': 'done'}
        response = await self.client.post('/api/history/update', json={
            'ids': [self.older, self.newer], 'group': ' 候选 ', 'hidden': True})
        self.assertEqual(response.json(), {'updated': 2})
        self.assertEqual(await self.get_history(), [])
        self.assertEqual(server.app.state.history_revision, 1)
        self.assertTrue(server.app.state.job['hidden'])
        records = await self.get_history('?show=1')
        self.assertEqual([item['group'] for item in records], ['候选', '候选'])
        self.assertEqual(records[1]['seed'], 42)

        response = await self.client.post('/api/history/update', json={
            'ids': [self.older, self.newer], 'hidden': False})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['group'] for item in await self.get_history()], ['候选', '候选'])
        response = await self.client.post('/api/history/update', json={'ids': [self.newer], 'group': None})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('group', (await self.get_history())[0])

    async def test_retry_job_status_tracks_final_image_metadata_only(self):
        self.save(self.older)
        self.save(self.newer, group='原组', hidden=False)
        server.remember_terminal_job({
            'id': self.older, 'result_id': self.newer, 'state': 'done',
            'attempt': 2, 'group': '原组', 'hidden': False,
        })
        server.app.state.job = {'id': self.missing, 'state': 'done'}
        endpoint = f'/api/jobs/{self.older}'
        response = await self.client.post('/api/history/update', json={
            'ids': [self.older], 'group': '首图', 'hidden': True})
        self.assertEqual(response.status_code, 200)
        original = (await self.client.get(endpoint)).json()
        self.assertEqual(original['group'], '原组')
        self.assertFalse(original['hidden'])

        response = await self.client.post('/api/history/update', json={
            'ids': [self.newer], 'group': None, 'hidden': True})
        self.assertEqual(response.status_code, 200)
        updated = (await self.client.get(endpoint)).json()
        self.assertEqual(updated['result_id'], self.newer)
        self.assertEqual(updated['attempt'], 2)
        self.assertNotIn('group', updated)
        self.assertTrue(updated['hidden'])

    async def test_invalid_selection_leaves_records_untouched(self):
        folder = self.save(self.older)
        path = folder / 'params.json'
        before = path.read_bytes()
        for patch_data, status in [({'ids': [self.older, self.missing], 'hidden': True}, 409),
                                   ({'ids': [self.older, self.older], 'hidden': True}, 409),
                                   ({'ids': ['../elsewhere'], 'hidden': True}, 422),
                                   ({'ids': [self.older], 'hidden': None}, 422),
                                   ({'ids': [self.older], 'hidden': 'true'}, 422),
                                   ({'ids': [self.older]}, 422)]:
            with self.subTest(patch_data=patch_data):
                result = await self.client.post('/api/history/update', json=patch_data)
                self.assertEqual(result.status_code, status)
                self.assertEqual(path.read_bytes(), before)

    async def test_generation_carries_metadata_through_save(self):
        async def fake_generate(job, source_data, retry):
            job['mode'] = 'text-to-image'
            job['width'] = job['height'] = 16
            folder = self.output / '.work'
            folder.mkdir()
            Image.new('RGB', (16, 16)).save(folder / 'image.png')
            server.save_image(folder, job)

        with patch.object(server, 'generate', fake_generate):
            response = await self.client.post('/api/generate', json={
                'model': 'z-image-turbo', 'prompt': 'test', 'group': '候选', 'hidden': True})
            self.assertEqual(response.status_code, 202)
            image_id = response.json()['id']
            await server.app.state.worker
        self.assertEqual(await self.get_history(), [])
        record = json.loads((self.output / image_id / 'params.json').read_text())
        self.assertEqual(record['group'], '候选')
        self.assertTrue(record['hidden'])

    async def test_clear_history_validates_strict_payload(self):
        folder = self.save(self.older)
        before = (folder / 'params.json').read_bytes()
        for payload in ({'ids': ['../elsewhere']}, {'ids': [self.older], 'extra': 1},
                        {'ids': []}, {'ids': 'not-a-list'}, {'ids': [123]}):
            with self.subTest(payload=payload):
                response = await self.client.post('/api/history/clear', json=payload)
                self.assertEqual(response.status_code, 422)
        self.assertTrue(folder.exists())
        self.assertEqual((folder / 'params.json').read_bytes(), before)
        self.assertFalse(server.app.state.clearing)

    async def test_clear_history_rejects_conflicting_selection(self):
        folder = self.save(self.older)
        extra = self.save(self.newer)
        (extra / 'notes.txt').write_text('x')
        linked_folder = self.save('20261225-100004-a0000004')
        (linked_folder / 'thumb.jpg').unlink()
        (linked_folder / 'thumb.jpg').symlink_to(folder / 'thumb.jpg')
        symlinked = self.output / '20261225-100005-a0000005'
        symlinked.symlink_to(folder)
        with self.fake_trash() as trash:
            for ids in ([self.older, self.missing], [self.older, self.older],
                        [self.newer], [linked_folder.name], [symlinked.name]):
                with self.subTest(ids=ids):
                    response = await self.clear(*ids)
                    self.assertEqual(response.status_code, 409)
            trash.assert_not_called()
        self.assertTrue(folder.exists())
        self.assertTrue(extra.exists())
        self.assertFalse(server.app.state.clearing)

    async def test_clear_history_rejects_busy_server(self):
        self.save(self.older)
        server.app.state.clearing = True
        try:
            response = await self.clear(self.older)
        finally:
            server.app.state.clearing = False
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['detail'], '正在清除历史')

        server.app.state.history_updating = True
        try:
            responses = [
                await self.clear(self.older),
                await self.client.post('/api/history/update', json={'ids': [self.older], 'hidden': True}),
                await self.client.post('/api/generate', json={'prompt': 'test'}),
                await self.client.post('/api/vision', json={'image_id': self.older, 'question': 'test'}),
            ]
        finally:
            server.app.state.history_updating = False
        for response in responses:
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()['detail'], '正在更新历史记录')
        self.assertTrue((self.output / self.older).exists())

        job = {'id': self.missing, 'state': 'loading', 'mode': 'text-to-image'}
        server.app.state.job = job
        server.app.state.worker = asyncio.create_task(asyncio.sleep(10))
        try:
            response = await self.client.post('/api/history/update', json={
                'ids': [self.older], 'hidden': True})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'updated': 1})
            self.assertIs(server.app.state.job, job)
            self.assertNotIn('hidden', job)
            self.assertTrue(json.loads((self.output / self.older / 'params.json').read_text())['hidden'])

            with self.fake_trash():
                response = await self.clear(self.older)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'cleared': 1})
            self.assertIs(server.app.state.job, job)
            self.assertFalse((self.output / self.older).exists())
        finally:
            server.app.state.worker.cancel()
            await asyncio.gather(server.app.state.worker, return_exceptions=True)
            server.app.state.worker = None
            server.app.state.job = None

    async def test_running_vision_job_protects_source_image(self):
        for use_source_id, use_active_source in ((True, False), (False, True)):
            with self.subTest(use_source_id=use_source_id, use_active_source=use_active_source):
                for folder in list(self.output.iterdir()):
                    shutil.rmtree(folder)
                folder = self.save(self.older)
                self.save(self.newer)
                job = {'id': self.missing, 'state': 'reviewing', 'mode': 'vision'}
                if use_source_id:
                    job['source_image_id'] = self.older
                if use_active_source:
                    server.app.state.active_source = (job['id'], folder / 'image.png')
                else:
                    server.app.state.active_source = None
                server.app.state.job = job
                server.app.state.worker = asyncio.create_task(asyncio.sleep(10))
                try:
                    with self.fake_trash() as trash:
                        response = await self.clear(self.older)
                        trash.assert_not_called()
                    self.assertEqual(response.status_code, 409)
                    self.assertIn('选中的图片正关联当前运行中的任务', response.json()['detail'])
                    self.assertTrue(folder.exists())

                    response = await self.client.post('/api/history/update', json={
                        'ids': [self.older], 'hidden': True})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {'updated': 1})
                    self.assertIs(server.app.state.job, job)
                    self.assertNotIn('hidden', job)
                    self.assertTrue(json.loads((folder / 'params.json').read_text())['hidden'])

                    with self.fake_trash():
                        response = await self.clear(self.newer)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {'cleared': 1})
                    self.assertFalse((self.output / self.newer).exists())
                    self.assertIs(server.app.state.job, job)
                finally:
                    server.app.state.worker.cancel()
                    await asyncio.gather(server.app.state.worker, return_exceptions=True)
                    server.app.state.worker = None
                    server.app.state.job = None
                    server.app.state.active_source = None

    async def test_running_retry_job_protects_first_image(self):
        folder = self.save(self.older)
        self.save(self.newer)
        job = {'id': self.older, 'result_id': self.missing, 'first': {'id': self.older},
               'attempt': 2, 'state': 'loading', 'mode': 'text-to-image'}
        server.app.state.job = job
        server.app.state.worker = asyncio.create_task(asyncio.sleep(10))
        try:
            with self.fake_trash() as trash:
                response = await self.clear(self.older)
                trash.assert_not_called()
            self.assertEqual(response.status_code, 409)
            self.assertIn('选中的图片正关联当前运行中的任务', response.json()['detail'])
            self.assertIs(server.app.state.job, job)
            self.assertTrue(folder.exists())

            response = await self.client.post('/api/history/update', json={
                'ids': [self.older], 'group': '候选'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(json.loads((folder / 'params.json').read_text())['group'], '候选')
            self.assertIs(server.app.state.job, job)
            self.assertNotIn('group', job)

            with self.fake_trash():
                response = await self.clear(self.newer)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'cleared': 1})
            self.assertIs(server.app.state.job, job)
            self.assertFalse((self.output / self.newer).exists())
        finally:
            server.app.state.worker.cancel()
            await asyncio.gather(server.app.state.worker, return_exceptions=True)
            server.app.state.worker = None
            server.app.state.job = None

    async def test_history_io_does_not_block_cancel(self):
        self.save(self.older)
        running_id = self.missing

        started = threading.Event()
        release = threading.Event()
        original_update = server.update_history_records

        def blocking_update(ids, updates):
            started.set()
            release.wait(5)
            return original_update(ids, updates)

        job = {'id': running_id, 'state': 'loading', 'mode': 'text-to-image'}
        server.app.state.job = job
        server.app.state.worker = asyncio.create_task(asyncio.sleep(10))
        try:
            with patch.object(server, 'update_history_records', blocking_update):
                task = asyncio.create_task(self.client.post(
                    '/api/history/update', json={'ids': [self.older], 'hidden': True}))
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertTrue(server.app.state.history_updating)
                response = await asyncio.wait_for(
                    self.client.post(f'/api/cancel/{running_id}'), 2)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['state'], 'cancelled')
                self.assertEqual(job['state'], 'cancelled')
                release.set()
                response = await asyncio.wait_for(task, 2)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'updated': 1})
            self.assertFalse(server.app.state.history_updating)
            self.assertEqual(server.app.state.history_revision, 1)
        finally:
            release.set()
            worker = server.app.state.worker
            if worker and not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            server.app.state.worker = None
            server.app.state.job = None

        self.save(self.newer)
        started = threading.Event()
        release = threading.Event()

        def blocking_trash(ids):
            started.set()
            release.wait(5)
            for image_id in ids:
                shutil.rmtree(self.output / image_id)

        job = {'id': running_id, 'state': 'loading', 'mode': 'text-to-image'}
        server.app.state.job = job
        server.app.state.worker = asyncio.create_task(asyncio.sleep(10))
        try:
            with patch.object(server, 'trash_history', blocking_trash):
                task = asyncio.create_task(self.clear(self.newer))
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertTrue(server.app.state.clearing)
                response = await asyncio.wait_for(
                    self.client.post(f'/api/cancel/{running_id}'), 2)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(job['state'], 'cancelled')
                release.set()
                response = await asyncio.wait_for(task, 2)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'cleared': 1})
            self.assertFalse(server.app.state.clearing)
            self.assertFalse((self.output / self.newer).exists())
            self.assertEqual(server.app.state.history_revision, 2)
        finally:
            release.set()
            worker = server.app.state.worker
            if worker and not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            server.app.state.worker = None
            server.app.state.job = None
            server.app.state.active_source = None

    async def test_update_history_cancellation_waits_for_thread(self):
        self.save(self.older)
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def blocking_update(ids, updates):
            started.set()
            release.wait(5)
            finished.set()
            return {}

        with patch.object(server, 'update_history_records', blocking_update):
            task = asyncio.create_task(self.client.post(
                '/api/history/update', json={'ids': [self.older], 'hidden': True}))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertTrue(server.app.state.history_updating)
                task.cancel()
                await asyncio.sleep(0.05)
                self.assertTrue(server.app.state.history_updating)
                self.assertEqual(server.app.state.history_revision, 0)
                self.assertFalse(finished.is_set())
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(finished.is_set())
        self.assertFalse(server.app.state.history_updating)
        self.assertEqual(server.app.state.history_revision, 1)

    async def test_clear_history_uses_targeted_lookup(self):
        self.save(self.older)
        self.save(self.newer)
        with self.fake_trash() as trash, patch.object(server, 'history') as full_history:
            response = await self.clear(self.older, self.newer)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'cleared': 2})
        full_history.assert_not_called()
        trash.assert_called_once()
        self.assertEqual(trash.call_args.args[0],
                         ['/usr/bin/trash', self.output / self.older, self.output / self.newer])
        self.assertFalse((self.output / self.older).exists())
        self.assertFalse((self.output / self.newer).exists())
        self.assertEqual(server.app.state.history_revision, 1)
        self.assertFalse(server.app.state.clearing)

    async def test_clear_history_cancellation_waits_for_trash_thread(self):
        self.save(self.older)
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def blocking_trash(ids):
            started.set()
            release.wait(5)
            finished.set()

        with patch.object(server, 'trash_history', blocking_trash):
            task = asyncio.create_task(self.client.post(
                '/api/history/clear', json={'ids': [self.older]}))
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            self.assertTrue(server.app.state.clearing)
            task.cancel()
            await asyncio.sleep(0.05)
            self.assertTrue(server.app.state.clearing)
            self.assertEqual(server.app.state.history_revision, 0)
            self.assertFalse(finished.is_set())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(finished.is_set())
        self.assertFalse(server.app.state.clearing)
        self.assertEqual(server.app.state.history_revision, 1)
        self.assertTrue((self.output / self.older).exists())

    async def test_clear_history_preserves_vision_and_error_jobs(self):
        self.save(self.older)
        self.save(self.newer)
        with self.fake_trash():
            vision = {'id': self.missing, 'state': 'done', 'mode': 'vision'}
            server.app.state.job = vision
            response = await self.clear(self.older)
            self.assertEqual(response.status_code, 200)
            self.assertIs(server.app.state.job, vision)
            error = {'id': self.missing, 'state': 'error', 'mode': 'text-to-image'}
            server.app.state.job = error
            response = await self.clear(self.newer)
            self.assertEqual(response.status_code, 200)
            self.assertIs(server.app.state.job, error)

    async def test_clear_history_drops_retry_job_and_terminal_entry(self):
        self.save(self.newer)
        job = {'id': self.older, 'result_id': self.newer, 'state': 'done',
               'mode': 'text-to-image', 'first': {'id': self.older}, 'attempt': 2}
        unrelated = {'id': self.missing, 'state': 'done', 'mode': 'text-to-image'}
        server.app.state.job = job
        server.remember_terminal_job(job)
        server.remember_terminal_job(unrelated)
        with self.fake_trash():
            response = await self.clear(self.newer)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(server.app.state.job)
        self.assertNotIn(self.older, server.app.state.terminal_jobs)
        self.assertIn(self.missing, server.app.state.terminal_jobs)
        response = await self.client.get(f'/api/jobs/{self.older}')
        self.assertEqual(response.status_code, 404)

    async def test_clear_history_drops_failed_retry_referencing_first_image(self):
        self.save(self.older)
        job = {'id': self.older, 'state': 'error', 'mode': 'text-to-image',
               'first': {'id': self.older}, 'attempt': 2}
        server.app.state.job = job
        server.remember_terminal_job(job)
        with self.fake_trash():
            response = await self.clear(self.older)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(server.app.state.job)
        self.assertNotIn(self.older, server.app.state.terminal_jobs)
