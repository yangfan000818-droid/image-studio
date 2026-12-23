import asyncio
import fcntl
import inspect
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from script import render_admission as ra

GIB = ra.GIB
MAIN_ID = 'Qwen4-35B-A3B'
DRAFT_ID = 'Inco-Qwen4-35B-A3B-DFlash2'


class FakeClock:
    now = 0.0

    def monotonic(self):
        return self.now

    async def sleep(self, delay):
        self.now += delay
        await asyncio.sleep(0)


class SplashEngine:
    def __init__(self, target, budget):
        self._target = target
        self._options = SimpleNamespace(max_memory_bytes=budget)
        self.dead = False


class FakeEnforcer:
    memory_guard_tier = 'aggressive'

    def __init__(self, pool):
        self.pool = pool
        self.read = mock.Mock(return_value={'released': 0, 'dynamic': 24 * GIB})

    def _dynamic_ceiling_terms(self):
        return self.read()

    def get_final_ceiling(self):
        return self._dynamic_ceiling_terms()['dynamic']

    def get_admission_soft_target(self):
        self._dynamic_ceiling_terms()
        if self.pool._entries[MAIN_ID].is_loading:
            return self.pool.budget
        return self.pool.sample()


class FakePool:
    def __init__(self, guard, enforcer):
        self.single_model_mode = True
        self._unloading_models = set()
        self._process_memory_enforcer = enforcer(self)
        self.settings = SimpleNamespace(external_engine='splash', dflash_draft_model=DRAFT_ID)
        self._settings_manager = SimpleNamespace(get_settings=lambda _: self.settings)
        self._entries = {
            key: SimpleNamespace(model_id=key, model_path=key, is_helper=key == DRAFT_ID,
                                 engine=None, is_loading=False, abort_loading=False)
            for key in (MAIN_ID, DRAFT_ID)
        }
        self.target = SimpleNamespace(family=MAIN_ID, binary=SimpleNamespace(path=guard),
                                      draft_path=DRAFT_ID)
        self.samples = mock.Mock(return_value=20 * GIB)
        self.budget = 20 * GIB
        self.loads = 0
        self.failed = False
        self.failed_profiles = set()
        self.start_error = None
        self.on_start = None
        self.pool_lock = asyncio.Lock()
        self.leases = 0
        self.loading = asyncio.Event()
        self.ready = asyncio.Event()
        self.ready.set()

    def _current_ceiling(self):
        return 24 * GIB

    def sample(self):
        if self.pool_lock.locked() or self._entries[MAIN_ID].engine or self._unloading_models:
            raise AssertionError('Sampling before the unload completed or inside the pool lock')
        return self.samples()

    def _splash_admission_target(self):
        return self._process_memory_enforcer.get_admission_soft_target()

    def _splash_memory_budget(self, entry, model_settings, target):
        return min(self.budget, self._splash_admission_target())

    def _external_engine_for(self, entry, model_settings, effective_type):
        self.actual = self._splash_memory_budget(entry, model_settings, self.target)
        return SplashEngine(self.target, self.actual)

    def _raise_if_model_path_missing_locked(self, model_id, entry):
        pass

    def _mark_load_failure(self, entry, exc, profile):
        if profile is None:
            self.failed = True
        else:
            self.failed_profiles.add(profile)

    async def _fit_splash_context(self, entry, model_settings, engine):
        raise AssertionError('Automatic Splash restart is not allowed')

    def get_status(self):
        return {}

    async def get_engine(self, model_id, force_lm=False, _lease=False, runtime_settings=None):
        entry = self._entries[model_id]
        profile = getattr(runtime_settings, 'profile', None)
        if self.failed or profile in self.failed_profiles:
            raise RuntimeError('cached failure')
        async with self.pool_lock:
            if entry.engine and (entry.engine.dead or profile != entry.profile
                                 or model_id in self._unloading_models):
                entry.engine = None
                self._unloading_models.discard(model_id)
            if entry.engine:
                self.leases += int(_lease)
                return entry.engine
            self._raise_if_model_path_missing_locked(model_id, entry)
            self.loads += 1
            entry.is_loading = True
            self.loading.set()
            try:
                await self.ready.wait()
                settings = runtime_settings or self.settings
                engine = self._external_engine_for(entry, settings, 'batched')
                if self.start_error:
                    raise self.start_error
                if self.on_start:
                    self.on_start()
                await self._fit_splash_context(entry, settings, engine)
                entry.engine = engine
                entry.profile = profile
            except Exception as exc:
                if not entry.abort_loading:
                    self._mark_load_failure(entry, exc, profile)
                raise
            finally:
                entry.abort_loading = entry.is_loading = False
        self.leases += int(_lease)
        return entry.engine


class RenderAdmissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = home / '.omlx'
        guard = self.directory / 'bin/splash-guard'
        guard.parent.mkdir(parents=True)
        guard.touch(mode=0o700)
        self.config = SimpleNamespace(
            model=SimpleNamespace(single_model_mode=True),
            memory=SimpleNamespace(prefill_memory_guard=True, memory_guard_tier='aggressive'),
            integrations=SimpleNamespace(splash_path=str(guard), splash_max_memory_gb=21),
        )

        class Pool(FakePool):
            pass

        class Enforcer(FakeEnforcer):
            pass

        engine_pool = SimpleNamespace(EnginePool=Pool, SplashEngine=SplashEngine,
                                      get_global_settings=lambda: self.config)
        errors = SimpleNamespace(ModelLoadingError=RuntimeError, ModelNotFoundError=LookupError)
        self.enterContext(mock.patch.dict(sys.modules, {
            'omlx.engine_pool': engine_pool,
            'omlx.exceptions': errors,
            'omlx.process_memory_enforcer': SimpleNamespace(ProcessMemoryEnforcer=Enforcer),
        }))
        self.enterContext(mock.patch.object(ra.Path, 'home', return_value=home))
        self.clock = FakeClock()
        self.enterContext(mock.patch.object(ra, 'time', self.clock))
        self.enterContext(mock.patch.object(ra, 'asyncio', SimpleNamespace(
            sleep=self.clock.sleep, Lock=asyncio.Lock, current_task=asyncio.current_task)))
        ra.install()
        self.pool = Pool(guard, Enforcer)

    def exclusive(self, name):
        handle = self.enterContext((self.directory / name).open('a+'))
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle

    async def test_install_signature_and_protocol(self):
        pool_type = type(self.pool)
        wrapped = pool_type.get_engine
        ra.install()
        self.assertIs(pool_type.get_engine, wrapped)
        self.assertEqual(inspect.signature(wrapped), inspect.signature(FakePool.get_engine))
        self.assertEqual(self.pool.get_status()['render_admission'], 1)
        pool_type._external_engine_for = FakePool._external_engine_for
        self.assertNotIn('render_admission', self.pool.get_status())

    async def test_cold_then_hot_concurrent_leases(self):
        engines = await asyncio.gather(*(self.pool.get_engine(MAIN_ID, _lease=True) for _ in range(4)))
        self.assertTrue(all(engine is engines[0] for engine in engines))
        self.assertEqual((self.pool.loads, self.pool.leases, self.pool.samples.call_count), (1, 4, 4))
        self.exclusive('render.lock')
        self.exclusive('render-ttl.lock')

    async def test_wait_before_sampling_without_holding_partial_locks(self):
        for held, other in [('render.lock', 'render-ttl.lock'), ('render-ttl.lock', 'render.lock')]:
            lock = self.exclusive(held)
            task = asyncio.create_task(self.pool.get_engine(MAIN_ID))
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            self.assertFalse(self.pool.loading.is_set())
            self.pool.samples.assert_not_called()
            self.exclusive(other).close()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            lock.close()
        await self.pool.get_engine(MAIN_ID)

    async def test_hot_request_also_waits_and_can_time_out(self):
        await self.pool.get_engine(MAIN_ID)
        self.exclusive('render-ttl.lock')
        with mock.patch.object(ra, 'LOCK_WAIT_TIMEOUT', 0.3):
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                await self.pool.get_engine(MAIN_ID, _lease=True)
        self.assertEqual(self.pool.leases, 0)
        self.exclusive('render.lock')

    async def test_cancel_during_load_releases_both_locks(self):
        self.pool.ready.clear()
        task = asyncio.create_task(self.pool.get_engine(MAIN_ID))
        await self.pool.loading.wait()
        for name in ('render.lock', 'render-ttl.lock'):
            with self.assertRaises(BlockingIOError):
                self.exclusive(name)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.exclusive('render.lock')
        self.exclusive('render-ttl.lock')

    async def test_symlink_rejected(self):
        (self.directory / 'render.lock').symlink_to('render-ttl.lock')
        with self.assertRaisesRegex(RuntimeError, 'lock unavailable'):
            await self.pool.get_engine(MAIN_ID)
        self.exclusive('render-ttl.lock')

    async def test_low_then_stable_recovery_and_cap(self):
        self.pool.samples.side_effect = [12 * GIB] + [22 * GIB] * 4
        self.pool.budget = 22 * GIB
        await self.pool.get_engine(MAIN_ID)
        self.assertEqual(self.clock.now, 1)
        self.assertEqual(self.pool.actual, 21 * GIB)

    async def test_mid_band_waits_five_seconds(self):
        self.pool.samples.return_value = self.pool.budget = 17 * GIB
        await self.pool.get_engine(MAIN_ID)
        self.assertEqual(self.clock.now, 5)
        self.assertEqual(self.pool.actual, 17 * GIB)

    async def test_low_or_unstable_budget_is_retryable(self):
        self.pool.samples.return_value = 12 * GIB
        with self.assertRaisesRegex(RuntimeError, 'below 16'):
            await self.pool.get_engine(MAIN_ID)
        self.pool.samples.side_effect = [19 * GIB, 20 * GIB] * 11
        with self.assertRaisesRegex(RuntimeError, 'Unstable'):
            await self.pool.get_engine(MAIN_ID)
        self.assertEqual(self.pool.loads, 0)
        self.pool.samples.side_effect = None
        self.pool.samples.return_value = 20 * GIB
        await self.pool.get_engine(MAIN_ID)

    async def test_final_budget_drop_does_not_poison_retry(self):
        self.pool.budget = 14 * GIB
        with self.assertRaisesRegex(RuntimeError, 'below 16'):
            await self.pool.get_engine(MAIN_ID)
        self.assertFalse(self.pool.failed)
        self.pool.budget = 19 * GIB
        await self.pool.get_engine(MAIN_ID)

    async def test_guard_config_and_pair(self):
        with self.assertRaises(LookupError):
            await self.pool.get_engine('unknown')
        with self.assertRaises(RuntimeError):
            await self.pool.get_engine(DRAFT_ID)
        for obj, key, value in [
            (self.config.memory, 'prefill_memory_guard', False),
            (self.pool, 'single_model_mode', False),
            (self.pool._entries[DRAFT_ID], 'engine', object()),
            (self.pool._entries[MAIN_ID], 'engine', object()),
            (self.pool.target, 'draft_path', 'other'),
            (self.pool.target.binary, 'path', '/tmp/bypass'),
            (self.pool.target, 'family', 'other'),
        ]:
            with self.subTest(key=key), mock.patch.object(obj, key, value):
                with self.assertRaises(RuntimeError):
                    await self.pool.get_engine(MAIN_ID)
        with self.assertRaises(RuntimeError):
            await self.pool.get_engine(MAIN_ID, runtime_settings=SimpleNamespace(external_engine=None))
        self.assertIsNone(self.pool._entries[MAIN_ID].engine)

    async def test_settings_change_during_load(self):
        self.pool.ready.clear()
        task = asyncio.create_task(self.pool.get_engine(MAIN_ID))
        await self.pool.loading.wait()
        self.pool.settings.external_engine = None
        self.pool.ready.set()
        with self.assertRaises(RuntimeError):
            await task
        self.assertFalse(self.pool.failed)

    async def test_reload_samples_outside_pool_lock_after_each_unload(self):
        engine = await self.pool.get_engine(MAIN_ID)
        engine.dead = True
        await self.pool.get_engine(MAIN_ID)
        self.pool._unloading_models.add(MAIN_ID)
        await self.pool.get_engine(MAIN_ID)
        variant = SimpleNamespace(**vars(self.pool.settings), profile='variant')
        await self.pool.get_engine(MAIN_ID, runtime_settings=variant, _lease=True)
        self.assertEqual((self.pool.samples.call_count, self.pool.loads, self.pool.leases), (16, 4, 1))

    async def test_invalid_limit_after_start_stops_without_restart_or_cache(self):
        for limit in (None, 17):
            self.pool.on_start = lambda: setattr(self.config.integrations, 'splash_max_memory_gb', limit)
            with self.assertRaises(RuntimeError):
                await self.pool.get_engine(MAIN_ID)
            self.assertFalse(self.pool.failed)
            self.assertIsNone(self.pool._entries[MAIN_ID].engine)
            self.config.integrations.splash_max_memory_gb = 21
        self.pool.on_start = None
        await self.pool.get_engine(MAIN_ID)

    async def test_transient_failure_retries_and_persistent_failure_stays_cached(self):
        variant = SimpleNamespace(**vars(self.pool.settings), profile='variant')
        self.pool.failed_profiles.add('prior')
        self.pool.start_error = RuntimeError('Splash did not serve Qwen4 within 10s')
        with self.assertRaisesRegex(RuntimeError, 'retry'):
            await self.pool.get_engine(MAIN_ID)
        self.pool.start_error = RuntimeError('Splash exited with code 1 while loading Qwen4')
        with self.assertRaisesRegex(RuntimeError, 'retry'):
            await self.pool.get_engine(MAIN_ID, runtime_settings=variant)
        self.pool.start_error = None
        await self.pool.get_engine(MAIN_ID, runtime_settings=variant)
        self.assertEqual(self.pool.failed_profiles, {'prior'})
        self.pool.start_error = RuntimeError('broken tokenizer')
        with self.assertRaisesRegex(RuntimeError, 'broken tokenizer'):
            await self.pool.get_engine(MAIN_ID)
        with self.assertRaisesRegex(RuntimeError, 'cached failure'):
            await self.pool.get_engine(MAIN_ID)

    async def test_fixed_guard_and_missing_telemetry_block_loading(self):
        enforcer = self.pool._process_memory_enforcer
        with mock.patch.object(enforcer, 'memory_guard_tier', 'custom'):
            with self.assertRaises(RuntimeError):
                await self.pool.get_engine(MAIN_ID)
        with mock.patch.object(enforcer, 'read', return_value={'dynamic': 21 * GIB}):
            with self.assertRaisesRegex(RuntimeError, 'information unavailable'):
                await self.pool.get_engine(MAIN_ID)
        self.assertEqual(self.pool.loads, 0)
        self.pool.on_start = lambda: setattr(enforcer, 'memory_guard_tier', 'custom')
        with self.assertRaises(RuntimeError):
            await self.pool.get_engine(MAIN_ID)
        self.assertFalse(self.pool.failed)

    async def test_intermittent_fallback_on_final_soft_read_releases_locks_and_retries(self):
        enforcer = self.pool._process_memory_enforcer
        good = {'released': 0, 'dynamic': 20 * GIB}
        fallback = {'dynamic': 24 * GIB}
        # Four complete samples, then the hard limit succeeds but the soft
        # target loses telemetry during the actual budget calculation.
        enforcer.read.side_effect = [good] * 9 + [fallback]
        with self.assertRaisesRegex(RuntimeError, 'information unavailable'):
            await self.pool.get_engine(MAIN_ID)
        self.assertEqual(self.pool.loads, 1)
        self.assertFalse(self.pool.failed)
        self.assertIsNone(ra.budget_model.get())
        self.exclusive('render.lock').close()
        self.exclusive('render-ttl.lock').close()
        enforcer.read.side_effect = None
        enforcer.read.return_value = fallback
        self.assertEqual(enforcer.get_final_ceiling(), 24 * GIB)
        enforcer.read.return_value = good
        await self.pool.get_engine(MAIN_ID)

    def fake_http(self):
        class Request:
            def __init__(self, scope, receive):
                self.headers = {key.decode(): value.decode() for key, value in scope['headers']}
                self.receive = receive

            async def is_disconnected(self):
                return (await self.receive())['type'] == 'http.disconnect'

        self.enterContext(mock.patch.dict(sys.modules, {
            'starlette.requests': SimpleNamespace(Request=Request),
            'starlette.exceptions': SimpleNamespace(HTTPException=ConnectionError),
        }))

    async def test_disconnect_during_handoff_preserves_body_and_clears_context(self):
        self.fake_http()
        self.exclusive('render.lock')
        receive = mock.AsyncMock(side_effect=[
            {'type': 'http.request', 'body': b'a', 'more_body': True},
            {'type': 'http.request', 'body': b'b'},
            {'type': 'http.disconnect'},
        ])

        async def app(scope, read, send):
            self.assertEqual((await read())['body'], b'a')
            await ra.check_client()
            self.assertEqual((await read())['body'], b'b')
            await self.pool.get_engine(MAIN_ID)

        scope = {'type': 'http', 'headers': [(b'content-length', b'2')]}
        with self.assertRaises(ConnectionError) as error:
            await ra.RequestContext(app)(scope, receive, None)
        self.assertEqual(error.exception.args[0], 499)
        self.assertIsNone(ra.request.get())
        self.pool.samples.assert_not_called()

    async def test_background_admin_work_detaches_from_completed_response(self):
        self.fake_http()
        receive = mock.AsyncMock(return_value={'type': 'http.disconnect'})
        tasks = []

        async def app(scope, read, send):
            tasks.append(asyncio.create_task(self.pool.get_engine(MAIN_ID)))
            await send({'type': 'http.response.body'})

        await ra.RequestContext(app)({'type': 'http', 'headers': []}, receive, mock.AsyncMock())
        await tasks[0]
        receive.assert_not_called()
