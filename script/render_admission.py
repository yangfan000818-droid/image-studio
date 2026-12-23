"""Coordinate the local oMLX pool with Z-Image before any load-time estimates."""
import asyncio
import fcntl
import logging
import os
import re
import stat
import time
from collections import deque
from contextlib import ExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

PROTOCOL = 1
DRAFT_ID = 'Inco-Qwen4-35B-A3B-DFlash2'
GIB = 1024 ** 3
MIN_SPLASH_BUDGET = 16 * GIB
ALLOW_SPLASH_BUDGET = 18 * GIB
MAX_SPLASH_BUDGET = 21 * GIB
SAMPLE_INTERVAL = 0.25
SAMPLE_TIMEOUT = 5.0
LOCK_WAIT_TIMEOUT = 360.0
LOCK_RETRY_INTERVAL = 0.1

logger = logging.getLogger('omlx.render_admission')
request = ContextVar('render_admission_request', default=None)
budget_model = ContextVar('render_budget_model', default=None)


class ReloadRequired(Exception):
    """Leave oMLX's pool lock to sample memory after an unexpected unload."""


class RequestContext:
    """Expose disconnects to get_engine without consuming a pending HTTP body."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        from starlette.requests import Request

        client = Request(scope, receive)
        body_done = not (client.headers.get('transfer-encoding')
                         or client.headers.get('content-length', '0') != '0')

        async def read():
            nonlocal body_done
            message = await receive()
            body_done = not message.get('more_body', False)
            return message

        async def disconnected():
            return client is not None and body_done and await client.is_disconnected()

        async def write(message):
            nonlocal client
            if message['type'] == 'http.response.body' and not message.get('more_body'):
                client = None
            await send(message)

        token = request.set(disconnected)
        try:
            await self.app(scope, read, write)
        finally:
            # Background jobs inherit the closure, including after a normal response.
            client = None
            request.reset(token)


async def check_client():
    # Only poll while waiting, before the engine or streaming response owns receive.
    disconnected = request.get()
    if disconnected is not None and await disconnected():
        from starlette.exceptions import HTTPException
        raise HTTPException(499, 'Client disconnected during model handoff')


@asynccontextmanager
async def shared_locks(directory, admission, model_id, error):
    """Acquire both locks or release both. Never wait inside the model pool lock."""
    started = time.monotonic()
    while True:
        await check_client()
        if time.monotonic() - started >= LOCK_WAIT_TIMEOUT:
            raise error(model_id, 'Request timed out waiting for render handoff')
        with ExitStack() as stack:
            try:
                # Do not pin shared file locks while queued behind a cold start.
                if admission.locked():
                    raise BlockingIOError
                for name in ('render-ttl.lock', 'render.lock'):
                    fd = os.open(directory / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                    stack.callback(os.close, fd)
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise OSError('Invalid lock file')
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            except OSError as exc:
                raise error(model_id, 'Render handoff lock unavailable') from exc
            else:
                elapsed = time.monotonic() - started
                if elapsed >= LOCK_RETRY_INTERVAL:
                    logger.info('Render handoff released after %.2fs', elapsed)
                async with admission:
                    yield
                return
        await asyncio.sleep(LOCK_RETRY_INTERVAL)


@contextmanager
def dynamic_budget(model_id):
    # Restrict strict memory reads to these synchronous calculations. Health
    # checks and the background memory enforcer retain their native fallbacks.
    token = budget_model.set(model_id)
    try:
        yield
    finally:
        budget_model.reset(token)


async def sample_budget(pool, model_id, error):
    started = time.monotonic()
    samples = deque(maxlen=4)
    while True:
        await check_client()
        with dynamic_budget(model_id):
            target = pool._splash_admission_target()
        samples.append(target)
        elapsed = time.monotonic() - started
        stable = len(samples) == 4 and max(samples) - min(samples) <= 256 * 1024 ** 2
        if (stable and min(samples) >= ALLOW_SPLASH_BUDGET) or elapsed >= SAMPLE_TIMEOUT:
            logger.info('Render admission target=%.1fGiB waited=%.2fs', target / GIB, elapsed)
            check_floor(target, model_id, error)
            if not stable or min(samples) < MIN_SPLASH_BUDGET:
                raise error(model_id, 'Unstable Splash memory budget. Retry after memory settles.')
            return
        await asyncio.sleep(min(SAMPLE_INTERVAL, SAMPLE_TIMEOUT - elapsed))


def check_floor(budget, model_id, error):
    if type(budget) is not int or budget < MIN_SPLASH_BUDGET:
        amount = f'{budget / GIB:.1f} GiB' if type(budget) is int else 'invalid'
        raise error(model_id, f'Splash budget {amount} below 16.0 GiB. Free memory and retry.')


def install():
    """Install once in the version-checked, single-pool macOS server."""
    from omlx.engine_pool import EnginePool, SplashEngine, get_global_settings
    from omlx.exceptions import ModelLoadingError, ModelNotFoundError
    from omlx.process_memory_enforcer import ProcessMemoryEnforcer

    original_get = EnginePool.get_engine
    if getattr(original_get, '_render_admission_protocol', None) == PROTOCOL:
        return
    original_budget = EnginePool._splash_memory_budget
    original_target = EnginePool._splash_admission_target
    original_terms = ProcessMemoryEnforcer._dynamic_ceiling_terms
    original_external = EnginePool._external_engine_for
    original_path_check = EnginePool._raise_if_model_path_missing_locked
    original_failure = EnginePool._mark_load_failure
    original_status = EnginePool.get_status
    directory = Path.home() / '.omlx'
    guard = directory / 'bin/splash-guard'
    # Serialize acquisition only. Inference still uses the original per-request leases.
    admission = asyncio.Lock()
    reuse_task = None

    def verify_pair(pool, model_id, settings, target=None):
        current = get_global_settings()
        entry = pool._entries.get(model_id)
        draft_id = getattr(settings, 'dflash_draft_model', None)
        draft = pool._entries.get(draft_id)
        if not (pool.single_model_mode and current.model.single_model_mode
                and current.memory.prefill_memory_guard and pool._current_ceiling() > 0
                and current.memory.memory_guard_tier in ('safe', 'balanced', 'aggressive')
                and getattr(pool._process_memory_enforcer, 'memory_guard_tier', None)
                == current.memory.memory_guard_tier
                and current.integrations.splash_path == str(guard)
                and (current.integrations.splash_max_memory_gb or 0) > 0
                and guard.is_file() and os.access(guard, os.X_OK)):
            raise ModelLoadingError(model_id, 'Check single-model mode, memory guard and splash-guard')
        if (entry is None or entry.is_helper or not re.fullmatch(r'Qwen4-[\w.-]+', model_id, re.I)
                or getattr(settings, 'external_engine', None) != 'splash' or len(pool._entries) != 2
                or draft is None or not draft.is_helper or draft.engine is not None or draft.is_loading
                or draft_id != DRAFT_ID):
            raise ModelLoadingError(model_id, 'Only the Qwen4 + DFlash2 Splash pair is allowed')
        if entry.engine is not None:
            if not isinstance(entry.engine, SplashEngine):
                raise ModelLoadingError(model_id, 'Unexpected loaded engine')
            target = entry.engine._target
        if target is not None and (target.family != 'Qwen4-35B-A3B'
                                   or Path(target.binary.path) != guard
                                   or Path(target.draft_path) != Path(draft.model_path)):
            raise ModelLoadingError(model_id, 'Unexpected Splash launcher, family or draft')
        return entry

    @wraps(original_path_check)
    def check_before_load(self, model_id, entry):
        original_path_check(self, model_id, entry)
        # In 0.8.8 this is the cold-only checkpoint after all unloads and
        # before load estimates. Let the pool itself decide reuse and leases.
        if reuse_task is asyncio.current_task():
            raise ReloadRequired

    @wraps(original_get)
    async def get_engine(self, model_id, force_lm=False, _lease=False, runtime_settings=None):
        nonlocal reuse_task
        if model_id not in self._entries:
            raise ModelNotFoundError(model_id, list(self._entries))
        async with shared_locks(directory, admission, model_id, ModelLoadingError):
            settings = runtime_settings
            if settings is None:
                settings = self._settings_manager.get_settings(model_id)
            entry = verify_pair(self, model_id, settings)
            if entry.engine is not None or model_id in self._unloading_models:
                reuse_task = asyncio.current_task()
                try:
                    return await original_get(self, model_id, force_lm, _lease, runtime_settings)
                except ReloadRequired:
                    pass
                finally:
                    reuse_task = None
            await sample_budget(self, model_id, ModelLoadingError)
            return await original_get(self, model_id, force_lm, _lease, runtime_settings)

    @wraps(original_external)
    def external_engine(self, entry, model_settings, effective_type):
        # Configuration may have changed at an await in the original get_engine.
        try:
            verify_pair(self, entry.model_id, model_settings)
            engine = original_external(self, entry, model_settings, effective_type)
            if not isinstance(engine, SplashEngine):
                raise ModelLoadingError(entry.model_id, 'Splash selection failed')
            return engine
        except ModelLoadingError:
            # oMLX 0.8.8 clears this flag in finally and skips its sticky failure cache.
            entry.abort_loading = True
            raise

    @wraps(original_terms)
    def dynamic_terms(self):
        terms = original_terms(self)
        # In 0.8.8 only the static fallback omits the release-credit calculation.
        model_id = budget_model.get()
        if model_id is not None and 'released' not in terms:
            raise ModelLoadingError(model_id, 'Dynamic oMLX memory information unavailable')
        return terms

    @wraps(original_target)
    def admission_target(self):
        model_id = budget_model.get()
        if model_id is None:
            return original_target(self)
        enforcer = self._process_memory_enforcer
        if getattr(enforcer, 'memory_guard_tier', None) not in ('safe', 'balanced', 'aggressive'):
            raise ModelLoadingError(model_id, 'Select a dynamic oMLX memory guard tier')
        # Read the same native limits directly. The pool's best-effort wrappers
        # swallow telemetry errors and can substitute a static or hard ceiling.
        try:
            ceiling = enforcer.get_final_ceiling()
            soft = enforcer.get_admission_soft_target()
        except Exception as exc:
            raise ModelLoadingError(model_id, 'Dynamic oMLX memory information unavailable') from exc
        if any(type(value) is not int or value <= 0 for value in (ceiling, soft)):
            raise ModelLoadingError(model_id, 'Invalid dynamic oMLX memory limits')
        return min(ceiling, soft)

    @wraps(original_budget)
    def memory_budget(self, entry, model_settings, target):
        verify_pair(self, entry.model_id, model_settings, target)
        with dynamic_budget(entry.model_id):
            budget = original_budget(self, entry, model_settings, target)
        check_floor(budget, entry.model_id, ModelLoadingError)
        budget = min(budget, MAX_SPLASH_BUDGET)
        logger.info('Render admission budget=%.2fGiB', budget / GIB)
        return budget

    @wraps(EnginePool._fit_splash_context)
    async def fit_context(self, entry, model_settings, engine):
        # Explicit limits normally skip oMLX's automatic larger-context restart.
        # If the limit changed during startup, stop through its normal error path.
        try:
            verify_pair(self, entry.model_id, model_settings, engine._target)
            limit = get_global_settings().integrations.splash_max_memory_gb * GIB
            if engine._options.max_memory_bytes > min(limit, MAX_SPLASH_BUDGET):
                raise ModelLoadingError(entry.model_id, 'Splash limit changed during startup')
        except ModelLoadingError:
            entry.abort_loading = True
            raise

    @wraps(original_failure)
    def mark_failure(self, entry, exc, profile):
        # The pinned Splash readiness probe reports these two transient failures.
        # Leave actual model/tokenizer failures and prior profile records alone.
        if isinstance(exc, RuntimeError) and str(exc).startswith(
                ('Splash did not serve ', 'Splash exited with code ')):
            raise ModelLoadingError(entry.model_id, 'Splash startup failed. Check its log and retry.') from exc
        return original_failure(self, entry, exc, profile)

    @wraps(original_status)
    def get_status(self):
        result = original_status(self)
        if (ProcessMemoryEnforcer._dynamic_ceiling_terms is dynamic_terms
                and all(getattr(type(self), name) is method for name, method in hooks.items())):
            result['render_admission'] = PROTOCOL
        return result

    get_engine._render_admission_protocol = PROTOCOL
    hooks = {
        'get_engine': get_engine,
        '_raise_if_model_path_missing_locked': check_before_load,
        '_external_engine_for': external_engine,
        '_splash_admission_target': admission_target,
        '_splash_memory_budget': memory_budget,
        '_fit_splash_context': fit_context,
        '_mark_load_failure': mark_failure,
        'get_status': get_status,
    }
    ProcessMemoryEnforcer._dynamic_ceiling_terms = dynamic_terms
    for name, method in hooks.items():
        setattr(EnginePool, name, method)
