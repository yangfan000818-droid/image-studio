import asyncio
import fcntl
import json
import signal
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

import server

MODEL_ID = 'Qwen4-35B-A3B'
DRAFT_ID = 'Inco-Qwen4-35B-A3B-DFlash2'


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        return self

    def json(self):
        return self.data


def settings_response(settings):
    return FakeResponse({'models': [{'id': MODEL_ID, 'settings': settings}]})


def response_status_headers(messages):
    start = next(message for message in messages if message['type'] == 'http.response.start')
    headers = {name.decode(): value.decode() for name, value in start.get('headers', [])}
    return start['status'], headers


class MiddlewareTests(unittest.IsolatedAsyncioTestCase):
    def test_middleware_order(self):
        self.assertEqual(
            [middleware.cls.__name__ for middleware in server.app.user_middleware],
            ['TrustedHostMiddleware', 'LocalOnlyMiddleware', 'RequestBodyLimitMiddleware'],
        )

    async def test_non_http_scope_passes_through(self):
        seen = []

        async def inner(scope, receive, send):
            seen.append(scope['type'])

        async def receive():
            return {}

        async def send(message):
            pass

        await server.LocalOnlyMiddleware(inner)({'type': 'lifespan'}, receive, send)
        self.assertEqual(seen, ['lifespan'])

    async def test_cross_site_origin_is_rejected_without_reading_body(self):
        read = False

        async def receive():
            nonlocal read
            read = True
            return {'type': 'http.request', 'body': b'{}', 'more_body': False}

        async def inner(scope, receive, send):
            self.fail('inner app should not run')

        for path, expect_cache in (('/api/generate', True), ('/images/x', False)):
            with self.subTest(path=path):
                messages = []

                async def send(message):
                    messages.append(message)

                scope = {
                    'type': 'http', 'method': 'POST', 'path': path,
                    'headers': [(b'host', b'127.0.0.1:7860'),
                                (b'Origin', b'https://evil.example'),
                                (b'content-length', b'2')],
                }
                await server.LocalOnlyMiddleware(inner)(scope, receive, send)
                status, headers = response_status_headers(messages)
                self.assertEqual(status, 403)
                self.assertEqual(headers['cross-origin-resource-policy'], 'same-origin')
                self.assertEqual(headers['x-content-type-options'], 'nosniff')
                self.assertEqual(headers.get('cache-control') == 'no-store', expect_cache)
                self.assertFalse(read)
                body = b''.join(message.get('body', b'') for message in messages
                                if message['type'] == 'http.response.body')
                self.assertEqual(body, b'Local requests only')

    async def test_invalid_host_is_rejected(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                     base_url='http://evil.example') as client:
            response = await client.get('/api/status')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.text, 'Invalid host header')

    async def test_local_origin_passes_with_security_headers(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                     base_url='http://127.0.0.1:7860') as client:
            response = await client.get('/api/jobs/not-an-id',
                                        headers={'Origin': 'http://localhost:7860'})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.headers['cross-origin-resource-policy'], 'same-origin')
        self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
        self.assertEqual(response.headers['cache-control'], 'no-store')

    async def test_oversized_content_length_is_rejected_without_buffering(self):
        async def inner(scope, receive, send):
            self.fail('inner app should not run')

        for length in (str(server.MAX_REQUEST_BYTES + 1), 'not-a-number'):
            with self.subTest(length=length):
                read = False

                async def receive():
                    nonlocal read
                    read = True
                    return {'type': 'http.request', 'body': b'', 'more_body': False}

                messages = []

                async def send(message):
                    messages.append(message)

                scope = {
                    'type': 'http', 'method': 'POST', 'path': '/api/generate',
                    'headers': [(b'host', b'127.0.0.1:7860'),
                                (b'content-length', length.encode())],
                }
                app = server.LocalOnlyMiddleware(
                    server.RequestBodyLimitMiddleware(inner, server.MAX_REQUEST_BYTES))
                await app(scope, receive, send)
                status, headers = response_status_headers(messages)
                self.assertEqual(status, 413)
                self.assertEqual(headers['cross-origin-resource-policy'], 'same-origin')
                self.assertEqual(headers['x-content-type-options'], 'nosniff')
                self.assertEqual(headers['cache-control'], 'no-store')
                self.assertFalse(read)

    async def test_streamed_body_over_limit_returns_413_with_security_headers(self):
        chunks = [
            {'type': 'http.request', 'body': b'12345', 'more_body': True},
            {'type': 'http.request', 'body': b'67890', 'more_body': False},
        ]

        async def receive():
            return chunks.pop(0)

        async def inner(scope, receive, send):
            self.fail('inner app should not run')

        messages = []

        async def send(message):
            messages.append(message)

        scope = {
            'type': 'http', 'method': 'PUT', 'path': '/api/history/update',
            'headers': [(b'host', b'127.0.0.1:7860')],
        }
        app = server.LocalOnlyMiddleware(server.RequestBodyLimitMiddleware(inner, 8))
        await app(scope, receive, send)
        status, headers = response_status_headers(messages)
        self.assertEqual(status, 413)
        self.assertEqual(headers['cross-origin-resource-policy'], 'same-origin')
        self.assertEqual(headers['x-content-type-options'], 'nosniff')
        self.assertEqual(headers['cache-control'], 'no-store')

    async def test_replay_body_delegates_second_receive_to_upstream(self):
        upstream = [
            {'type': 'http.request', 'body': b'abc', 'more_body': False},
            {'type': 'http.request', 'body': b'trailing', 'more_body': False},
        ]
        calls = 0

        async def receive():
            nonlocal calls
            calls += 1
            return upstream.pop(0)

        received = []

        async def inner(scope, receive, send):
            received.append(await receive())
            received.append(await receive())
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b''})

        messages = []

        async def send(message):
            messages.append(message)

        scope = {
            'type': 'http', 'method': 'POST', 'path': '/api/generate',
            'headers': [(b'host', b'127.0.0.1:7860'), (b'content-length', b'3')],
        }
        app = server.LocalOnlyMiddleware(server.RequestBodyLimitMiddleware(inner, 16))
        await app(scope, receive, send)
        self.assertEqual(received[0], {'type': 'http.request', 'body': b'abc', 'more_body': False})
        self.assertEqual(received[1], {'type': 'http.request', 'body': b'trailing', 'more_body': False})
        self.assertEqual(calls, 2)
        status, headers = response_status_headers(messages)
        self.assertEqual(status, 200)
        self.assertEqual(headers['cross-origin-resource-policy'], 'same-origin')
        self.assertEqual(headers['x-content-type-options'], 'nosniff')
        self.assertEqual(headers['cache-control'], 'no-store')


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / 'output'
        self.omlx = self.root / 'omlx'
        self.omlx.mkdir()
        self.enterContext(mock.patch.object(server, 'OUTPUT', self.output))
        self.enterContext(mock.patch.object(server, 'OMLX', self.omlx))
        await self.enterAsyncContext(server.app.router.lifespan_context(server.app))

    def setup_splash(self):
        guard = self.omlx / 'bin/splash-guard'
        guard.parent.mkdir(parents=True, exist_ok=True)
        guard.write_text('#!/bin/sh\n')
        guard.chmod(0o700)
        (self.omlx / 'settings.json').write_text(json.dumps({
            'model': {'single_model_mode': True},
            'integrations': {'splash_path': str(guard)},
            'auth': {'api_key': 'test'},
        }))
        (self.omlx / 'model_settings.json').write_text(json.dumps({
            'models': {MODEL_ID: {
                'dflash_draft_model': DRAFT_ID,
                'external_engine': 'splash',
            }},
        }))

    def fake_handoff_client(self, client):
        @asynccontextmanager
        async def handoff(job=None):
            yield client

        return mock.patch.object(server, 'handoff_client', handoff)

    def omlx_status_payload(self, loaded=()):
        return {
            'status': 'ok',
            'default_model': MODEL_ID,
            'active_requests': 0, 'waiting_requests': 0, 'models_loading': 0,
            'loaded_models': list(loaded),
            'models_loaded': len(loaded),
            'model_memory_used': 1 if loaded else 0,
        }

    async def test_restore_idle_ttl_non_uncertain_returns_immediately(self):
        pending = self.omlx / 'render-ttl.json'
        pending.write_text(json.dumps({'model': MODEL_ID, 'ttl_seconds': 60}))
        client = mock.Mock()
        client.get = mock.AsyncMock(return_value=settings_response({'ttl_seconds': 60}))
        sleep = mock.AsyncMock()
        with mock.patch.object(server, 'asyncio', SimpleNamespace(sleep=sleep)):
            await server.restore_idle_ttl(client, write_uncertain=False)
        sleep.assert_not_awaited()
        client.get.assert_awaited_once()
        self.assertFalse(pending.exists())

    async def test_restore_idle_ttl_uncertain_polls_until_deadline_and_keeps_journal(self):
        pending = self.omlx / 'render-ttl.json'
        pending.write_text(json.dumps({'model': MODEL_ID, 'ttl_seconds': 60}))
        client = mock.Mock()
        client.get = mock.AsyncMock(return_value=settings_response({'ttl_seconds': 60}))
        clock = SimpleNamespace(now=0.0)

        async def fake_sleep(delay):
            clock.now += delay

        with mock.patch.object(server, 'time', SimpleNamespace(monotonic=lambda: clock.now)), \
                mock.patch.object(server, 'asyncio', SimpleNamespace(sleep=fake_sleep)):
            await server.restore_idle_ttl(client, write_uncertain=True)
        self.assertGreaterEqual(clock.now, server.TTL_WRITE_TIMEOUT)
        self.assertGreater(client.get.await_count, 1)
        self.assertTrue(pending.exists())

    async def test_restore_idle_ttl_uncertain_restores_after_ambiguous_write(self):
        pending = self.omlx / 'render-ttl.json'
        pending.write_text(json.dumps({'model': MODEL_ID, 'ttl_seconds': 60}))
        client = mock.Mock()
        client.get = mock.AsyncMock(side_effect=[
            settings_response({'ttl_seconds': 60}),
            settings_response({'ttl_seconds': server.HANDOFF_TTL}),
        ])
        client.put = mock.AsyncMock(return_value=FakeResponse({
            'success': True, 'model_id': MODEL_ID,
            'settings': {'ttl_seconds': 60},
        }))
        clock = SimpleNamespace(now=0.0)

        async def fake_sleep(delay):
            clock.now += delay

        with mock.patch.object(server, 'time', SimpleNamespace(monotonic=lambda: clock.now)), \
                mock.patch.object(server, 'asyncio', SimpleNamespace(sleep=fake_sleep)):
            await server.restore_idle_ttl(client, write_uncertain=True)
        client.put.assert_awaited_once()
        self.assertFalse(pending.exists())

    async def test_shorten_idle_ttl_rejects_pinned_and_missing_ttl(self):
        self.setup_splash()
        cases = [
            ({'external_engine': 'splash', 'dflash_draft_model': DRAFT_ID,
              'is_pinned': True, 'ttl_seconds': 60},
             'oMLX 中的默认 Qwen4 已被固定（is_pinned），无法自动释放内存，请先取消固定后重试。'),
            ({'external_engine': 'splash', 'dflash_draft_model': DRAFT_ID,
              'is_pinned': False, 'ttl_seconds': None},
             'oMLX 中的默认 Qwen4 未配置空闲卸载时间（ttl_seconds），无法自动释放内存，请先设置空闲超时后重试。'),
        ]
        for settings, message in cases:
            with self.subTest(message=message):
                client = mock.Mock()
                client.get = mock.AsyncMock(return_value=settings_response(settings))
                client.put = mock.AsyncMock()
                with self.assertRaises(server.HandoffConfigError) as caught:
                    await server.shorten_idle_ttl(client, MODEL_ID)
                self.assertEqual(str(caught.exception), message)
                client.put.assert_not_awaited()
                self.assertFalse((self.omlx / 'render-ttl.json').exists())

    async def test_generate_reports_handoff_config_errors(self):
        self.setup_splash()
        cases = [
            ({'external_engine': 'splash', 'dflash_draft_model': DRAFT_ID,
              'is_pinned': True, 'ttl_seconds': 60},
             'oMLX 中的默认 Qwen4 已被固定（is_pinned），无法自动释放内存，请先取消固定后重试。'),
            ({'external_engine': 'splash', 'dflash_draft_model': DRAFT_ID,
              'is_pinned': False, 'ttl_seconds': None},
             'oMLX 中的默认 Qwen4 未配置空闲卸载时间（ttl_seconds），无法自动释放内存，请先设置空闲超时后重试。'),
        ]
        for settings, message in cases:
            with self.subTest(message=message):
                client = mock.Mock()
                client.get = mock.AsyncMock(return_value=settings_response(settings))
                client.put = mock.AsyncMock()
                job = {'id': server.new_job_id(), 'model': 'z-image-turbo', 'prompt': 'test',
                       'width': 512, 'height': 512, 'steps': 9, 'seed': 1}
                with self.fake_handoff_client(client), \
                        mock.patch.object(server, 'guarded_pool_status', mock.AsyncMock()), \
                        mock.patch.object(server, 'omlx_status', mock.AsyncMock(
                            return_value=self.omlx_status_payload(loaded=[MODEL_ID]))):
                    await server.generate(job)
                self.assertEqual(job['state'], 'error')
                self.assertEqual(job['message'], message)
                self.assertIn(job['id'], server.app.state.terminal_jobs)
                self.assertEqual(server.app.state.terminal_jobs[job['id']]['job']['message'], message)

    async def test_acquire_render_lock_retries_transient_transport_errors(self):
        client = mock.Mock()
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        job = {'id': server.new_job_id(), 'state': 'queued'}
        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status', mock.AsyncMock()), \
                mock.patch.object(server, 'omlx_status', mock.AsyncMock(side_effect=[
                    httpx.ConnectError('first'),
                    httpx.ConnectError('second'),
                    self.omlx_status_payload(),
                ])) as omlx_status, \
                mock.patch.object(server, 'try_render_lock',
                                  mock.AsyncMock(return_value=True)) as try_lock, \
                mock.patch.object(server.asyncio, 'sleep', side_effect=fake_sleep):
            await server.acquire_render_lock(None, job)
        self.assertEqual(omlx_status.await_count, 3)
        try_lock.assert_awaited_once()
        self.assertEqual(sleeps, [0.5, 0.5])

    async def test_acquire_render_lock_gives_up_after_three_transient_failures(self):
        client = mock.Mock()
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        job = {'id': server.new_job_id(), 'state': 'queued'}
        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status', mock.AsyncMock()), \
                mock.patch.object(server, 'omlx_status', mock.AsyncMock(
                    side_effect=[httpx.ConnectError('x')] * 4)), \
                mock.patch.object(server.asyncio, 'sleep', side_effect=fake_sleep):
            with self.assertRaises(httpx.ConnectError):
                await server.acquire_render_lock(None, job)
        self.assertEqual(sleeps, [0.5, 0.5, 0.5])

    async def test_analyze_reports_handoff_config_errors(self):
        self.setup_splash()
        image = self.output / '20261225-100001-a0000001'
        image.mkdir(parents=True)
        (image / 'image.png').write_bytes(b'x')
        client = mock.Mock()
        client.get = mock.AsyncMock(return_value=settings_response({
            'external_engine': 'splash', 'dflash_draft_model': DRAFT_ID,
            'is_pinned': True, 'ttl_seconds': 60,
        }))
        client.put = mock.AsyncMock()
        job = {'id': server.new_job_id(), 'state': 'queued', 'mode': 'vision'}
        request = server.VisionRequest(image_id=image.name, question='what?')
        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status', mock.AsyncMock()), \
                mock.patch.object(server, 'omlx_status', mock.AsyncMock(
                    return_value=self.omlx_status_payload(loaded=[MODEL_ID]))):
            await server.analyze(job, request)
        self.assertEqual(job['state'], 'error')
        self.assertEqual(
            job['message'],
            'oMLX 中的默认 Qwen4 已被固定（is_pinned），无法自动释放内存，请先取消固定后重试。')
        self.assertIn(job['id'], server.app.state.terminal_jobs)

    async def test_shorten_idle_ttl_transport_error_propagates_without_retry(self):
        self.setup_splash()
        client = mock.Mock()
        client.get = mock.AsyncMock(side_effect=httpx.ConnectError('ttl'))
        job = {'id': server.new_job_id(), 'state': 'queued'}
        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status', mock.AsyncMock()), \
                mock.patch.object(server, 'omlx_status', mock.AsyncMock(
                    return_value=self.omlx_status_payload(loaded=[MODEL_ID]))):
            with self.assertRaises(httpx.ConnectError):
                await server.acquire_render_lock(None, job)
        self.assertEqual(client.get.await_count, 1)

    async def test_acquire_render_lock_standalone_when_omlx_is_stopped(self):
        client = mock.Mock()
        job = {'id': server.new_job_id(), 'state': 'queued'}
        missing_omlx = self.root / 'missing-omlx'
        with mock.patch.object(server, 'OMLX', missing_omlx), \
                self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status',
                                  mock.AsyncMock(side_effect=httpx.ConnectError('offline'))), \
                mock.patch.object(server, 'splash_process_absent', mock.AsyncMock(return_value=True)), \
                mock.patch.object(server, 'omlx_server_process_absent', mock.AsyncMock(return_value=True)):
            with server.render_lock_file() as lock:
                await server.acquire_render_lock(lock, job)
                self.assertEqual(job['state'], 'queued')
                with server.render_lock_file() as probe:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
        symlink_omlx = self.root / 'symlink-omlx'
        symlink_omlx.symlink_to(self.omlx)
        with mock.patch.object(server, 'OMLX', symlink_omlx):
            with self.assertRaisesRegex(OSError, 'symlink'):
                server.render_lock_file()

    async def test_standalone_keeps_pending_ttl_journal_when_omlx_offline(self):
        pending = self.omlx / 'render-ttl.json'
        payload = json.dumps({'model': MODEL_ID, 'ttl_seconds': 300})
        pending.write_text(payload)
        client = mock.Mock()
        job = {'id': server.new_job_id(), 'state': 'queued'}
        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status',
                                  mock.AsyncMock(side_effect=httpx.ConnectError('offline'))), \
                mock.patch.object(server, 'splash_process_absent', mock.AsyncMock(return_value=True)), \
                mock.patch.object(server, 'omlx_server_process_absent', mock.AsyncMock(return_value=True)):
            with server.render_lock_file() as lock:
                await server.acquire_render_lock(lock, job)
                with server.render_lock_file() as probe:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
        self.assertTrue(pending.exists())
        self.assertEqual(pending.read_text(), payload)

    async def test_standalone_rejects_unguarded_or_timed_out_omlx(self):
        pending = self.omlx / 'render-ttl.json'
        pending.write_text(json.dumps({'model': MODEL_ID, 'ttl_seconds': 300}))
        client = mock.Mock()
        client.get = mock.AsyncMock(return_value=settings_response({'ttl_seconds': 300}))
        job = {'id': server.new_job_id(), 'state': 'queued'}
        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status',
                                  mock.AsyncMock(side_effect=server.AdmissionUnavailable('inactive'))):
            with server.render_lock_file() as lock:
                with self.assertRaises(server.AdmissionUnavailable):
                    await server.acquire_render_lock(lock, job)
        self.assertFalse(pending.exists())

        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status', mock.AsyncMock(side_effect=[
                    httpx.ConnectError('offline'),
                    server.AdmissionUnavailable('inactive'),
                ])):
            with server.render_lock_file() as lock:
                with self.assertRaises(server.AdmissionUnavailable):
                    await server.acquire_render_lock(lock, job)
                with server.render_lock_file() as probe:
                    fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.flock(probe, fcntl.LOCK_UN)

        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status',
                                  mock.AsyncMock(side_effect=httpx.ConnectTimeout('timeout'))), \
                mock.patch.object(server, 'splash_process_absent', mock.AsyncMock()) as splash_check:
            with server.render_lock_file() as lock:
                with self.assertRaises(httpx.ConnectTimeout):
                    await server.acquire_render_lock(lock, job)
        splash_check.assert_not_awaited()

    async def test_standalone_waits_for_busy_lock_and_lingering_splash(self):
        client = mock.Mock()
        job = {'id': server.new_job_id(), 'state': 'queued'}
        with server.render_lock_file() as holder:
            fcntl.flock(holder, fcntl.LOCK_SH | fcntl.LOCK_NB)
            sleeps = 0

            async def release_holder(delay):
                nonlocal sleeps
                sleeps += 1
                self.assertEqual(job['state'], 'waiting_model')
                fcntl.flock(holder, fcntl.LOCK_UN)

            with self.fake_handoff_client(client), \
                    mock.patch.object(server, 'guarded_pool_status',
                                      mock.AsyncMock(side_effect=httpx.ConnectError('offline'))), \
                    mock.patch.object(server, 'splash_process_absent', mock.AsyncMock(return_value=True)), \
                    mock.patch.object(server, 'omlx_server_process_absent', mock.AsyncMock(return_value=True)), \
                    mock.patch.object(server.asyncio, 'sleep', side_effect=release_holder):
                with server.render_lock_file() as lock:
                    await server.acquire_render_lock(lock, job)
                    with server.render_lock_file() as probe:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            self.assertEqual(sleeps, 1)

        job = {'id': server.new_job_id(), 'state': 'queued'}
        splash_states = [False, True]
        sleep = mock.AsyncMock()
        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status',
                                  mock.AsyncMock(side_effect=httpx.ConnectError('offline'))), \
                mock.patch.object(server, 'splash_process_absent', mock.AsyncMock(side_effect=splash_states)), \
                mock.patch.object(server, 'omlx_server_process_absent', mock.AsyncMock(return_value=True)), \
                mock.patch.object(server.asyncio, 'sleep', sleep):
            with server.render_lock_file() as lock:
                await server.acquire_render_lock(lock, job)
                self.assertEqual(job['state'], 'waiting_model')
                with server.render_lock_file() as probe:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
        sleep.assert_awaited_once_with(0.5)

    async def test_standalone_waits_for_booting_omlx_and_switches_to_guarded_handoff(self):
        client = mock.Mock()
        job = {'id': server.new_job_id(), 'state': 'queued'}
        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status', mock.AsyncMock(side_effect=[
                    httpx.ConnectError('booting'),
                    httpx.ConnectError('booting'),
                    {'render_admission': server.PROTOCOL},
                ])), \
                mock.patch.object(server, 'splash_process_absent', mock.AsyncMock(return_value=True)), \
                mock.patch.object(server, 'omlx_server_process_absent', mock.AsyncMock(return_value=False)), \
                mock.patch.object(server, 'omlx_status', mock.AsyncMock(return_value=self.omlx_status_payload())), \
                mock.patch.object(server, 'try_render_lock', mock.AsyncMock(return_value=True)) as try_lock, \
                mock.patch.object(server.asyncio, 'sleep', mock.AsyncMock()) as sleep:
            with server.render_lock_file() as lock:
                await server.acquire_render_lock(lock, job)
                with server.render_lock_file() as probe:
                    fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.flock(probe, fcntl.LOCK_UN)
        try_lock.assert_awaited_once()
        sleep.assert_awaited_once_with(0.5)

        job = {'id': server.new_job_id(), 'state': 'queued'}
        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status', mock.AsyncMock(side_effect=[
                    httpx.ConnectError('race'),
                    {'render_admission': server.PROTOCOL},
                ])), \
                mock.patch.object(server, 'omlx_status', mock.AsyncMock(return_value=self.omlx_status_payload())), \
                mock.patch.object(server, 'try_render_lock', mock.AsyncMock(return_value=True)) as try_lock:
            with server.render_lock_file() as lock:
                await server.acquire_render_lock(lock, job)
                with server.render_lock_file() as probe:
                    fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.flock(probe, fcntl.LOCK_UN)
        try_lock.assert_awaited_once()

    async def test_standalone_fails_when_omlx_process_running_without_port_8000(self):
        client = mock.Mock()
        clock = SimpleNamespace(now=0.0)
        message = '检测到本机 oMLX 进程正在运行，但无法连接 127.0.0.1:8000，请检查 oMLX 服务状态与交接配置。'

        async def advance(delay):
            clock.now += server.OMLX_START_WAIT_SECONDS

        job = {'id': server.new_job_id(), 'state': 'queued'}
        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status',
                                  mock.AsyncMock(side_effect=httpx.ConnectError('unreachable'))), \
                mock.patch.object(server, 'splash_process_absent', mock.AsyncMock(return_value=True)), \
                mock.patch.object(server, 'omlx_server_process_absent', mock.AsyncMock(return_value=False)), \
                mock.patch.object(server, 'time', SimpleNamespace(monotonic=lambda: clock.now)), \
                mock.patch.object(server.asyncio, 'sleep', side_effect=advance):
            with server.render_lock_file() as lock:
                with self.assertRaises(server.HandoffConfigError) as caught:
                    await server.acquire_render_lock(lock, job)
                with server.render_lock_file() as probe:
                    fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.flock(probe, fcntl.LOCK_UN)
        self.assertEqual(str(caught.exception), message)

        clock.now = 0.0
        job = {'id': server.new_job_id(), 'model': 'z-image-turbo', 'prompt': 'test',
               'width': 512, 'height': 512, 'steps': 9, 'seed': 1}
        with self.fake_handoff_client(client), \
                mock.patch.object(server, 'guarded_pool_status',
                                  mock.AsyncMock(side_effect=httpx.ConnectError('unreachable'))), \
                mock.patch.object(server, 'splash_process_absent', mock.AsyncMock(return_value=True)), \
                mock.patch.object(server, 'omlx_server_process_absent', mock.AsyncMock(return_value=False)), \
                mock.patch.object(server, 'time', SimpleNamespace(monotonic=lambda: clock.now)), \
                mock.patch.object(server.asyncio, 'sleep', side_effect=advance):
            await server.generate(job)
        self.assertEqual(job['state'], 'error')
        self.assertEqual(job['message'], message)

    def test_is_omlx_server_command_matches_servers_without_false_positives(self):
        positives = [
            ('/Users/yfan/Applications/oMLX.app/Contents/Resources/Python/cpython-3.11/bin/python3.11',
             '/Users/yfan/Applications/oMLX.app/Contents/Resources/Python/cpython-3.11/bin/python3.11 /Users/yfan/.omlx/bin/z-image/omlx_handoff.py'),
            ('/opt/homebrew/bin/python3',
             '/opt/homebrew/bin/python3 /Users/yfan/.omlx/bin/z-image/omlx_handoff.py --host 127.0.0.1'),
            ('python3.11', 'python3.11 -m omlx.cli serve'),
            ('/usr/bin/python', '/usr/bin/python -m omlx.server'),
            ('/Users/yfan/.omlx/bin/omlx', '/Users/yfan/.omlx/bin/omlx serve'),
            ('/Users/yfan/Applications/oMLX.app/Contents/MacOS/omlx-cli',
             '/Users/yfan/Applications/oMLX.app/Contents/MacOS/omlx-cli serve'),
        ]
        negatives = [
            ('/Users/yfan/Applications/oMLX.app/Contents/MacOS/oMLX',
             '/Users/yfan/Applications/oMLX.app/Contents/MacOS/oMLX'),
            ('/usr/bin/grep', 'grep omlx_handoff.py'),
            ('/Users/yfan/mywork/image-studio/.venv/bin/python',
             '/Users/yfan/mywork/image-studio/.venv/bin/python -B /Users/yfan/mywork/image-studio/server.py'),
            ('/Users/yfan/mywork/image-studio/.venv/bin/python3.12',
             '/Users/yfan/mywork/image-studio/.venv/bin/python3.12 -m unittest tests/test_handoff.py'),
            ('/usr/bin/vim', 'vim omlx_handoff.py'),
        ]
        for comm, args in positives:
            with self.subTest(expected=True, comm=comm, args=args):
                self.assertTrue(server._is_omlx_server_command(comm, args))
        for comm, args in negatives:
            with self.subTest(expected=False, comm=comm, args=args):
                self.assertFalse(server._is_omlx_server_command(comm, args))

    async def test_omlx_client_handles_missing_settings_json(self):
        async with server.omlx_client(3) as client:
            self.assertNotIn('Authorization', client.headers)
        (self.omlx / 'settings.json').write_text(json.dumps({'auth': {'api_key': 'secret-key'}}))
        async with server.omlx_client(3) as client:
            self.assertEqual(client.headers.get('Authorization'), 'Bearer secret-key')


class ProcessCleanupTests(unittest.IsolatedAsyncioTestCase):
    def fake_proc(self, returncode=None):
        proc = mock.Mock()
        proc.returncode = returncode
        proc.pid = 4321
        proc.wait = mock.AsyncMock()
        return proc

    async def test_cleanup_process_group_handles_permission_errors_and_reaps(self):
        proc = self.fake_proc()
        with mock.patch.object(server.os, 'killpg', side_effect=PermissionError) as killpg:
            await server.cleanup_process_group(proc, 4321, completed=False)
        proc.wait.assert_awaited_once()
        self.assertIn(mock.call(4321, signal.SIGTERM), killpg.call_args_list)
        self.assertIn(mock.call(4321, 0), killpg.call_args_list)
        self.assertNotIn(mock.call(4321, signal.SIGKILL), killpg.call_args_list)

    async def test_cleanup_process_group_handles_sigkill_permission_error(self):
        proc = self.fake_proc()
        waits = [False, True]

        async def fake_wait(process_group, timeout):
            return waits.pop(0)

        with mock.patch.object(server, 'wait_for_process_group', side_effect=fake_wait), \
                mock.patch.object(server.os, 'killpg',
                                  side_effect=[PermissionError, PermissionError]) as killpg:
            await server.cleanup_process_group(proc, 4321, completed=False)
        self.assertEqual(killpg.call_args_list, [
            mock.call(4321, signal.SIGTERM), mock.call(4321, signal.SIGKILL)])
        proc.wait.assert_awaited_once()

    async def test_cleanup_process_group_sends_sigkill_before_final_wait(self):
        proc = self.fake_proc()
        events = []

        async def fake_wait(process_group, timeout):
            events.append(('wait', timeout))
            return timeout != 12

        def fake_kill(process_group, sig):
            events.append(('kill', sig))

        with mock.patch.object(server, 'wait_for_process_group', side_effect=fake_wait), \
                mock.patch.object(server.os, 'killpg', side_effect=fake_kill):
            await server.cleanup_process_group(proc, 4321, completed=False)
        self.assertEqual(events, [('kill', signal.SIGTERM), ('wait', 12),
                                  ('kill', signal.SIGKILL), ('wait', 2)])
        proc.wait.assert_awaited_once()

    async def test_cleanup_process_group_logs_persistent_sigkill_attempts(self):
        proc = self.fake_proc()
        waits = []

        async def fake_wait(process_group, timeout):
            if timeout == 12:
                return False
            waits.append(timeout)
            return len(waits) >= 6

        with mock.patch.object(server, 'wait_for_process_group', side_effect=fake_wait), \
                mock.patch.object(server.os, 'killpg'), \
                self.assertLogs(level='CRITICAL') as logs:
            await server.cleanup_process_group(proc, 4321, completed=False)
        self.assertIn('still alive after 5 SIGKILL attempts', '\n'.join(logs.output))
        self.assertEqual(len(waits), 6)

    async def test_cleanup_process_group_reaps_even_if_cleanup_raises(self):
        proc = self.fake_proc()
        with mock.patch.object(server, 'wait_for_process_group',
                               side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                await server.cleanup_process_group(proc, 4321, completed=True)
        proc.wait.assert_awaited_once()

    def render_job(self):
        return {'id': server.new_job_id(), 'model': 'z-image-turbo', 'prompt': 'test',
                'width': 512, 'height': 512, 'steps': 9, 'seed': 1}

    async def test_render_handles_broken_pipe_and_logs_stdout(self):
        class Stdin:
            def write(self, data):
                pass

            async def drain(self):
                raise BrokenPipeError()

            def close(self):
                pass

        class Stdout:
            def __init__(self):
                self.chunks = [b'progress 1/9 [', b'fatal detail']

            async def read(self, size):
                return self.chunks.pop(0) if self.chunks else b''

        proc = mock.Mock()
        proc.stdin = Stdin()
        proc.stdout = Stdout()
        proc.returncode = 1
        proc.wait = mock.AsyncMock(return_value=1)

        @asynccontextmanager
        async def fake_model_process(args, lock):
            yield proc

        folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'render'
        folder.mkdir()
        with mock.patch.object(server, 'model_process', fake_model_process), \
                self.assertLogs(level='ERROR') as logs:
            with self.assertRaisesRegex(RuntimeError, 'MFLUX failed'):
                await server.render(self.render_job(), folder, None)
        self.assertIn('MFLUX exited 1: progress 1/9 [fatal detail', '\n'.join(logs.output))

    async def test_render_times_out_when_mflux_does_not_exit_after_eof(self):
        proc = mock.Mock()
        proc.stdin.drain = mock.AsyncMock()
        proc.stdout.read = mock.AsyncMock(return_value=b'')
        proc.wait = asyncio.Event().wait

        @asynccontextmanager
        async def model_process(args, lock):
            yield proc

        with mock.patch.object(server, 'model_process', model_process), \
                mock.patch.object(server, 'RENDER_EXIT_TIMEOUT', 0.02), \
                self.assertLogs(level='ERROR'), self.assertRaisesRegex(RuntimeError, 'exit timed out'):
            await asyncio.wait_for(server.render(self.render_job(), Path('.'), None), 1)

    async def test_render_times_out_when_mflux_stalls(self):
        class Stdin:
            def write(self, data):
                pass

            async def drain(self):
                pass

            def close(self):
                pass

        class Stdout:
            async def read(self, size):
                await asyncio.Event().wait()

        proc = mock.Mock()
        proc.stdin = Stdin()
        proc.stdout = Stdout()
        proc.returncode = None
        proc.wait = mock.AsyncMock()

        @asynccontextmanager
        async def fake_model_process(args, lock):
            yield proc

        folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'render'
        folder.mkdir()
        with mock.patch.object(server, 'model_process', fake_model_process), \
                mock.patch.object(server, 'RENDER_STALL_TIMEOUT', 0.05), \
                self.assertLogs(level='ERROR') as logs:
            with self.assertRaisesRegex(RuntimeError, 'MFLUX stalled'):
                await server.render(self.render_job(), folder, None)
        self.assertIn('MFLUX stalled for 0.05s without output', '\n'.join(logs.output))
