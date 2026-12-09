import unittest,subprocess
from capture_pac_runner import pac_script
class PacTests(unittest.TestCase):
 def test_only_school_uses_capture(self):
  script=pac_script('127.0.0.1',10808)
  out=subprocess.check_output(['node','-e',script+';console.log(JSON.stringify([FindProxyForURL("https://lecture.tongji.edu.cn/","lecture.tongji.edu.cn"),FindProxyForURL("https://example.com/","example.com"),FindProxyForURL("https://iam.tongji.edu.cn/","iam.tongji.edu.cn")]))'],text=True)
  self.assertEqual(__import__('json').loads(out),['PROXY 127.0.0.1:8080','PROXY 127.0.0.1:10808','PROXY 127.0.0.1:10808'])

class RestorePacTests(unittest.TestCase):
 def test_restores_url_before_disabling_pac(self):
  from unittest.mock import patch
  from capture_pac_runner import restore_pac
  with patch('capture_pac_runner.subprocess.run') as run:
   restore_pac({'URL':'http://127.0.0.1:12345/gdjt.pac','Enabled':'No'})
  self.assertEqual(run.call_args_list[-1].args[0],['networksetup','-setautoproxystate','Wi-Fi','off'])
  self.assertEqual(run.call_args_list[0].args[0],['networksetup','-setautoproxyurl','Wi-Fi','http://127.0.0.1:12345/gdjt.pac'])

class CaptureDnsTests(unittest.TestCase):
 def test_refreshes_school_addresses_for_current_network(self):
  import json,tempfile
  from pathlib import Path
  from unittest.mock import patch
  from capture_pac_runner import refresh_school_dns
  with tempfile.TemporaryDirectory() as directory:
   path=Path(directory)/'login-dns.json'
   path.write_text(json.dumps({'lecture.tongji.edu.cn':'old-address'}))
   with patch('capture_pac_runner.socket.gethostbyname',side_effect=['203.0.113.10','203.0.113.11']):
    refresh_school_dns(path)
   self.assertEqual(json.loads(path.read_text()),{'lecture.tongji.edu.cn':'203.0.113.10','iam.tongji.edu.cn':'203.0.113.11'})
   self.assertEqual(path.stat().st_mode & 0o777,0o600)
