import unittest
from unittest.mock import patch
import gateway as g


class BackgroundHandoff(unittest.TestCase):
    def failed(self, path, **kwargs):
        with patch.object(g, 'read_token', return_value='fake'), \
             patch.object(g, 'fetch', side_effect=g.DeviceError('device_offline_or_timeout')) as transport:
            with self.assertRaises(g.DeviceError) as caught:
                g.private_fetch(g.RECORDS_PORT, path, None, **kwargs)
            self.assertEqual(str(caught.exception), 'device_offline_or_timeout')
            self.assertEqual(transport.call_count, 1)
            return caught.exception

    def test_background_read_hints_and_preserves_failure(self):
        for path in ('/v1/diagnostics?limit=1','/v1/lifelog','/v1/live-captions','/v1/caption-preserved'):
            with patch.object(g,'_wake_tunnel') as wake:
                exc = self.failed(path)
                wake.assert_called_once_with()
                self.assertEqual(exc.records_read_error, 'records_service_unreachable_or_timeout')

    def test_excludes_web_context_and_mutations(self):
        with patch.object(g,'_wake_tunnel') as wake:
            with g.app.test_request_context('/mcp'):
                self.failed('/v1/lifelog')
            self.failed('/v1/lifelog', body={})
            self.failed('/v1/lifelog/other')
            self.failed('/v1/ui')
            wake.assert_not_called()

    def test_cooldown_and_no_socket(self):
        with patch.object(g,'_last_recovery',-60.0), patch.object(g.socket,'AF_UNIX',1,create=True), patch.object(g.socket,'socket') as sock:
            sock.side_effect = OSError()
            self.failed('/v1/lifelog')
            self.failed('/v1/diagnostics')
            self.assertEqual(sock.call_count,1)

    def test_http_responses_are_not_route_failures(self):
        with patch.object(g,'_wake_tunnel') as wake, patch.object(g,'read_token',return_value='fake'), \
             patch.object(g,'fetch',return_value=(401,{},b'{}')):
            with self.assertRaises(g.DeviceError):
                g.private_fetch(g.RECORDS_PORT,'/v1/lifelog',None)
            wake.assert_not_called()
