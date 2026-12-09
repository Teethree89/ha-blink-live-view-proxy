"""Cold cloud originals can progress past BlinkPy's default without hanging."""
import asyncio
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from blinkpy.auth import Auth

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'proxy'))
from blink_proxy import clip_cache  # noqa: E402
from blink_proxy.clips import ClipManager, clip_id  # noqa: E402


async def main():
    payload = b'synthetic-original'
    async def upstream(req):
        response = web.StreamResponse()
        await response.prepare(req)
        with suppress(ConnectionError):
            await response.write(payload[:5])
            if req.path == '/slow':
                await asyncio.sleep(.14)
                await response.write(payload[5:])
            elif req.path == '/stalled':
                await asyncio.sleep(.45)
            else:
                await response.write(b'x' * 128)
        return response

    app = web.Application()
    app.router.add_get('/{case}', upstream)
    async with TestServer(app) as server, ClientSession() as session:
        auth = SimpleNamespace(session=session, header={}, need_refresh=lambda: False)
        auth.query = lambda **kw: Auth.query(auth, **{'timeout': .08, **kw})
        auth.validate_response = lambda *a: Auth.validate_response(auth, *a)
        manager = ClipManager(SimpleNamespace(_require_blink=lambda: SimpleNamespace(auth=auth)))
        with TemporaryDirectory() as tmp:
            cache = clip_cache.ClipCache(Path(tmp), 1024)
            def clip(case):
                return dict(source='cloud', slug=case, camera_name='Synthetic', size=None,
                            created_at=datetime(2020,1,1,tzinfo=timezone.utc), url=str(server.make_url('/'+case)))
            # Baseline has neither the override nor the guarded path. Its actual legacy
            # transport must fail on the same progressing fixture before the fix.
            try:
                await cache.ensure_clip(manager, clip('slow'))
            except TimeoutError:
                pass
            else:
                raise AssertionError('legacy path unexpectedly completed')
            assert hasattr(clip_cache, 'CLOUD_ORIGINAL_TOTAL'), 'cold originals need a bounded explicit budget'
            with patch.multiple(clip_cache, CLOUD_ORIGINAL_TOTAL=1., CLOUD_ORIGINAL_IDLE=.28, CLOUD_ORIGINAL_MAX_BYTES=64):
                result = await cache.ensure_clip(manager, clip('slow'), cold_original=True)
                assert result.read_bytes() == payload
                for case, error in [('stalled', TimeoutError), ('oversized', RuntimeError)]:
                    try:
                        await cache.ensure_clip(manager, clip(case), cold_original=True)
                    except error:
                        pass
                    else:
                        raise AssertionError(f'{case} unexpectedly cached')
                    target = cache.clip_path(clip_id(clip(case)))
                    assert not target.exists() and not target.with_suffix('.mp4.part').exists()
                assert not cache._download_slot.locked()
    print('PASS progressing original, stalled abort, byte cap, and staging/slot cleanup')


if __name__ == '__main__':
    asyncio.run(main())
