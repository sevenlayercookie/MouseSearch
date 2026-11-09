import json
import unittest
from unittest.mock import patch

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
