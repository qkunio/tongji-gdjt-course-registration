import unittest
from capture_login_runner import upstream_mode
class ProxyTests(unittest.TestCase):
 def test_existing_overseas_proxy_remains_upstream(self):
  s={'Enabled':'Yes','Server':'127.0.0.1','Port':'10808'}
  self.assertEqual(upstream_mode({'web':s,'secureweb':s}),'upstream:http://127.0.0.1:10808')
 def test_inconsistent_proxies_are_rejected(self):
  with self.assertRaises(RuntimeError):upstream_mode({'web':{'Enabled':'Yes','Server':'127.0.0.1','Port':'10808'},'secureweb':{'Enabled':'No'}})
