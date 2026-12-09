import json
import os
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from gdjt_client import GdjtClient, SessionExpired


class Response:
    def __init__(self, body, cookies=()):
        self.body = json.dumps(body).encode()
        self.headers = Message()
        for cookie in cookies:
            self.headers.add_header('Set-Cookie', cookie)
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self): return self.body


class SessionTests(unittest.TestCase):
    def test_http_200_login_timeout_is_expired(self):
        c = GdjtClient('fake')
        with patch('urllib.request.urlopen', return_value=Response({'state':'fail','msg':'未登录或者登录超时。'})):
            with self.assertRaises(SessionExpired): c.get_lecture_list()

    def test_server_rotation_updates_next_request_and_callback(self):
        c = GdjtClient('old')
        saved = []
        c.cookie_update_callback = lambda old, new: saved.append((old,new))
        response = Response({'state':'success'}, ['PG.ASP.Session.ID=new; Path=/; HttpOnly'])
        with patch('urllib.request.urlopen', return_value=response): c.get_lecture_list()
        self.assertEqual(c._cookie_header(), 'PG.ASP.Session.ID=new')
        self.assertEqual(saved[0][0]['pg_asp_session_id'], 'old')
        self.assertEqual(saved[0][1]['pg_asp_session_id'], 'new')

    def test_no_set_cookie_does_not_claim_renewal(self):
        c=GdjtClient('old')
        saved=[]
        c.cookie_update_callback=lambda *args:saved.append(args)
        with patch('urllib.request.urlopen', return_value=Response({'state':'success'})): c.get_lecture_list()
        self.assertEqual(saved, [])

    def test_atomic_store_does_not_overwrite_newer_session(self):
        from session_store import save_session
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'config.json'
            p.write_text(json.dumps({'session':{'pg_asp_session_id':'latest'},'targets':[{'data_id':'test'}]}))
            self.assertFalse(save_session(p, {'pg_asp_session_id':'stale'}, expected={'pg_asp_session_id':'old'}))
            self.assertEqual(json.loads(p.read_text())['session']['pg_asp_session_id'],'latest')
            self.assertTrue(save_session(p, {'pg_asp_session_id':'fresh'}))
            self.assertEqual(os.stat(p).st_mode & 0o777,0o600)
            self.assertEqual(json.loads(p.read_text())['targets'],[{'data_id':'test'}])
