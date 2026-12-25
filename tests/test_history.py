import json
import tempfile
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
            job['mode'] = 'text_to_image'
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
