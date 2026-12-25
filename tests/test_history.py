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
        self.assertEqual([item['id'] for item in await self.get_history('?show_hidden=0')], [self.older])
        self.assertEqual([item['id'] for item in await self.get_history('?show_hidden=1')],
                         [self.newer, self.older])
        for endpoint in ('jobs', 'history'):
            record = await self.client.get(f'/api/{endpoint}/{self.newer}')
            self.assertEqual(record.status_code, 200)
            self.assertEqual(record.json()['group'], '候选')
            self.assertTrue(record.json()['hidden'])
        image = await self.client.get(f'/images/{self.newer}/image.png')
        self.assertEqual(image.status_code, 200)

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
        records = await self.get_history('?show_hidden=1')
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
                'prompt': 'test', 'group': '候选', 'hidden': True})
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
        server.app.state.worker = asyncio.create_task(asyncio.sleep(10))
        try:
            response = await self.clear(self.older)
        finally:
            server.app.state.worker.cancel()
            await asyncio.gather(server.app.state.worker, return_exceptions=True)
            server.app.state.worker = None
        self.assertEqual(response.status_code, 409)
        self.assertIn('已有生图或看图任务正在运行', response.json()['detail'])
        self.assertTrue((self.output / self.older).exists())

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
