import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('public_render_units', ROOT/'render_units.py')
render_units = importlib.util.module_from_spec(spec)
spec.loader.exec_module(render_units)

class PublicTemplates(unittest.TestCase):
    def arguments(self):
        return dict(app_root='/opt/test-app',config_root='/etc/test-app',
                    data_root='/var/lib/test-app',runtime_root='/run/test-app',user='test-app')

    def test_render_is_offline_loopback_and_retains_restricted_service_user(self):
        with tempfile.TemporaryDirectory() as directory:
            files = render_units.render(directory, **self.arguments())
            self.assertEqual(len(files),10)
            gateway = (Path(directory)/'android-device-mcp.service').read_text('utf8')
            self.assertIn('--bind 127.0.0.1:38183',gateway)
            self.assertIn('User=test-app',gateway)
            self.assertIn('EnvironmentFile=/etc/test-app/server.env',gateway)
            self.assertIn('ProtectSystem=strict',gateway)
            self.assertNotIn('@APP_ROOT@',gateway)
            self.assertFalse((Path(directory)/'server.env').exists())
            preserved=(Path(directory)/'android-caption-preserved.service').read_text('utf8')
            self.assertIn('ExecStart=/opt/test-app/venv/bin/python -B capture_preserved.py',preserved)
            self.assertIn('User=test-app',preserved)
            self.assertIn('ReadWritePaths=/var/lib/test-app /run/test-app',preserved)

    def test_reject_systemd_newline_percent_and_parent_path_injection(self):
        with tempfile.TemporaryDirectory() as directory:
            for field,value in [('app_root','/opt/app\nExecStart=/bin/false'),
                                ('data_root','/var/lib/../../etc'),('runtime_root','/run/%n'),
                                ('user','root\nGroup=root')]:
                args=self.arguments();args[field]=value
                with self.assertRaises(ValueError):
                    render_units.render(directory,**args)

    def test_proxy_retains_oauth_only_public_mcp_boundary(self):
        text=(ROOT/'nginx/android-device-locations.conf.example').read_text('utf8')
        self.assertIn('proxy_set_header Authorization $nx1_oauth_authorization;',text)
        self.assertIn('location /android-device/ { return 404; }',text)
        self.assertIn('proxy_pass http://127.0.0.1:38183;',text)
        self.assertIn('proxy_set_header Host example.invalid;',text)
        self.assertNotIn('0.0.0.0',text)

if __name__=='__main__':unittest.main()
