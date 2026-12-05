import asyncio
import json
import unittest
from unittest.mock import Mock, patch

import app as app_module


class EventStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_has_no_response_deadline_and_cleans_up_on_disconnect(self):
        with patch.object(app_module, 'connected_websockets', set()):
            async with app_module.app.test_request_context('/events'):
                response = await app_module.events()

            self.assertIsNone(response.timeout)
            self.assertEqual(response.mimetype, 'text/event-stream')
            self.assertEqual(response.headers['X-Accel-Buffering'], 'no')
            self.assertEqual(len(app_module.connected_websockets), 1)
            async with response.response as body:
                stream = body.__aiter__()
                self.assertEqual(await anext(stream), ': connected\n\n')
                payload = {'event': 'torrent-progress', 'torrents': {'abc': {'progress': 0.5}}}
                await app_module.broadcast_payload(payload)
                message = await anext(stream)
                self.assertEqual(json.loads(message.removeprefix('data: ')), payload)
            self.assertEqual(len(app_module.connected_websockets), 0)

    async def test_a_busy_stream_still_rechecks_its_account(self):
        # While anything downloads, events arrive faster than the 15 s heartbeat, so the
        # account must be re-checked on a timer too, not only when the stream goes quiet.
        allowed = Mock(return_value=True)
        with patch.object(app_module, 'connected_websockets', set()), \
                patch.object(app_module, 'refresh_sse_viewer', allowed), \
                patch.object(app_module, 'SSE_RECHECK_SECONDS', 0):
            async with app_module.app.test_request_context('/events'):
                response = await app_module.events()
            async with response.response as body:
                stream = body.__aiter__()
                await anext(stream)
                await app_module.broadcast_payload({'event': 'torrent-progress', 'n': 1})
                self.assertIn('"n": 1', await asyncio.wait_for(anext(stream), 2))
                self.assertEqual(allowed.call_count, 1)

                # Signed out (or disabled) meanwhile: the next event isn't sent and the stream ends.
                allowed.return_value = False
                await anext(stream)  # the ': connected' line before the next wait
                await app_module.broadcast_payload({'event': 'torrent-progress', 'n': 2})
                with self.assertRaises(StopAsyncIteration):
                    await asyncio.wait_for(anext(stream), 2)
            self.assertEqual(len(app_module.connected_websockets), 0)

