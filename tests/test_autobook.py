import tempfile
import unittest
from pathlib import Path
from datetime import datetime,timezone,timedelta
from autobook import candidate,Ledger,attempt,campus_allowed

class PolicyTests(unittest.TestCase):
    def row(self,**kw):
        r={'DataId':'x','ClassLevel':'2','LectureHallStatus':3,'LectureTimeEnd':(datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),'TimeSigningUp':datetime.now(timezone.utc).isoformat(),'Cathedra':'test','CampusCodeName':'嘉定校区'};r.update(kw);return r
    def test_only_school_and_college_upcoming(self):
        self.assertTrue(candidate(self.row()));self.assertFalse(candidate(self.row(ClassLevel='3')))
        self.assertFalse(candidate(self.row(LectureHallStatus=4)));self.assertFalse(candidate(self.row(LectureHallStatus=2)))
        self.assertFalse(candidate(self.row(LectureTimeEnd='2000-01-01T00:00:00')))
    def test_malformed_open_time_is_not_scheduled(self):self.assertFalse(candidate(self.row(TimeSigningUp='invalid')))
    def test_restart_reconciles_inflight_and_preserves_wins(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/'state.db';a=Ledger(p);a.put(self.row(),state='inflight');a.put(self.row(DataId='won'),state='won');a.close()
            b=Ledger(p);self.assertEqual(b.get('x')['state'],'uncertain');self.assertEqual(b.get('won')['state'],'won');b.close()

class CampusTests(unittest.TestCase):
    def test_selected_campus_only_and_unknown_rejected(self):
        self.assertTrue(campus_allowed({'CampusCodeName':'嘉定校区'},['嘉定']))
        self.assertFalse(campus_allowed({'CampusCodeName':'四平路校区','Venue':'嘉定文字'},['嘉定']))
        self.assertFalse(campus_allowed({'Venue':'117教室'},['嘉定']))
        self.assertFalse(campus_allowed({'CampusCodeName':'四平路校区'},['嘉定']))
        self.assertTrue(campus_allowed({'CampusCodeName':'四平路校区'},['四平路']))
        self.assertTrue(campus_allowed({'CampusCodeName':'沪西校区'},['嘉定','沪西']))

class Fake:
    def __init__(self,eligible=True,existing=False,confirm=1,campus="嘉定校区"):self.eligible=eligible;self.existing=existing;self.confirm=confirm;self.posts=0;self.campus=campus
    def get_lecture_detail(self,did):return {'state':'success','data':{'TimeSigningUp':'2000-01-01T00:00:00','LectureHallStatus':1,'CampusCodeName':self.campus,'XSSigningUp': 'yes' if self.existing else None}}
    def set_credentials(self,did):return {'state':'success','data':{'code':'mock'}} if self.eligible else {'state':'fail','msg':'无报名资格!'}
    def signup(self,code):self.posts+=1;return {'state':'success'}
    def get_signin_time(self,did):return {'state':'success','data':{'state':self.confirm}}
    def server_now(self):return 2000000000

class AttemptTests(unittest.TestCase):
    def test_siping_never_submits_even_if_eligible(self):
        c=Fake(campus='四平路校区');self.assertEqual(attempt(c,{'DataId':'x'},sleep=lambda _:None)['state'],'excluded');self.assertEqual(c.posts,0)

    def test_ineligible_never_submits(self):
        c=Fake(eligible=False);self.assertEqual(attempt(c,{'DataId':'x','CampusCodeName':'嘉定校区'},sleep=lambda _:None)['state'],'ineligible');self.assertEqual(c.posts,0)
    def test_already_registered_never_submits(self):
        c=Fake(existing=True);self.assertEqual(attempt(c,{'DataId':'x','CampusCodeName':'嘉定校区'},sleep=lambda _:None)['state'],'won');self.assertEqual(c.posts,0)
    def test_success_requires_confirmation(self):
        c=Fake();self.assertEqual(attempt(c,{'DataId':'x','CampusCodeName':'嘉定校区'},sleep=lambda _:None)['state'],'won');self.assertEqual(c.posts,1)
    def test_unconfirmed_request_is_uncertain(self):
        c=Fake(confirm=0);self.assertEqual(attempt(c,{'DataId':'x','CampusCodeName':'嘉定校区'},sleep=lambda _:None,confirm_attempts=1)['state'],'uncertain');self.assertEqual(c.posts,1)


class RenewalScheduleTests(unittest.TestCase):
    def test_proactive_renewal_runs_once_per_interval(self):
        import json,time
        from unittest.mock import patch
        from autobook import Runner
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);(p/'config.json').write_text(json.dumps({'session':{'pg_asp_session_id':'mock'},'targets':[]}))
            r=Runner(p,execute=False);r.last_health=r.last_scan=r.last_report=time.time()
            try:
                with patch('autobook.ensure_session',return_value={'pg_asp_session_id':'mock'} ) as ensure,patch('autobook.private_write'):
                    r.tick();
                    if getattr(r,'renewal_future',None):r.renewal_future.result(timeout=2)
                    r.tick();self.assertEqual(ensure.call_count,1);self.assertTrue(ensure.call_args.kwargs['force'])
            finally:r.close()

if __name__=='__main__':unittest.main()

class NonblockingAuthTests(unittest.TestCase):
    def test_slow_auth_does_not_stop_status_tick(self):
        import json,time
        from unittest.mock import patch
        from autobook import Runner
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);(p/'config.json').write_text(json.dumps({'session':{'pg_asp_session_id':'mock'},'targets':[]}))
            r=Runner(p,execute=False);r.last_health=r.last_scan=r.last_report=time.time()
            try:
                with patch('autobook.ensure_session',side_effect=lambda *a,**kw:time.sleep(.3)),patch('autobook.private_write'):
                    started=time.monotonic();r.tick()
                    self.assertLess(time.monotonic()-started,.2)
            finally:r.close()
class PassiveCookieTests(unittest.TestCase):
    def test_nonrenewing_scan_still_persists_rotated_business_cookie(self):
        import json
        from email.message import Message
        from autobook import Runner
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);(p/'config.json').write_text(json.dumps({'session':{'pg_asp_session_id':'mock'},'targets':[]}))
            r=Runner(p,execute=False)
            try:
                client=r.client(recover=False);headers=Message();headers.add_header('Set-Cookie','PG.ASP.Session.ID=rotated; Path=/')
                client._accept_response_cookies(headers)
                self.assertEqual(json.loads((p/'config.json').read_text())['session']['pg_asp_session_id'],'rotated')
            finally:r.close()

class ResilienceTests(unittest.TestCase):
    def runner(self):
        import json,time
        from autobook import Runner
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        p=Path(tmp.name);(p/'config.json').write_text(json.dumps({'session':{'pg_asp_session_id':'mock'},'targets':[]}))
        r=Runner(p,execute=False);self.addCleanup(r.close)
        r.last_health=r.last_scan=r.last_report=r.last_renewal=time.time()
        return r
    def test_successful_health_check_clears_stale_error_and_finishes_status(self):
        from concurrent.futures import Future
        r=self.runner();r.status.update(renewal_status='in_progress',renewal_error='TimeoutError')
        r.renewal_future=Future();r.renewal_future.set_result({});r.renewal_forced=False
        r.tick()
        self.assertNotIn('renewal_error',r.snapshot())
        self.assertNotEqual(r.status['renewal_status'],'in_progress')
    def test_failed_worker_does_not_crash_other_completed_jobs(self):
        from concurrent.futures import Future
        r=self.runner();a=Future();a.set_exception(TimeoutError());b=Future();b.set_result({'state':'won','reason':'school_confirmed'})
        r.futures={'a':(a,{'DataId':'a'}),'b':(b,{'DataId':'b'})}
        r.complete()
        self.assertEqual(r.ledger.get('a')['state'],'uncertain')
        self.assertEqual(r.ledger.get('b')['state'],'won')
        self.assertFalse(r.futures)
    def test_malformed_schedule_row_does_not_crash_next_tick(self):
        r=self.runner();r.execute=True
        row=PolicyTests().row(DataId='broken');row['TimeSigningUp']='invalid'
        r.ledger.put(row,'queued')
        r.tick()
        self.assertFalse(r.futures)
    def test_school_temporarily_refuses_credentials_before_opening_is_retryable(self):
        from autobook import qualification
        class C:
            def set_credentials(self,did):return {'state':'fail','msg':'报名尚未开始，不能领取凭证'}
        self.assertEqual(qualification(C(),'x')[0],'retry')
    def test_ended_status_as_string_never_submits(self):
        c=Fake()
        c.get_lecture_detail=lambda did:{'state':'success','data':{'CampusCodeName':'嘉定校区','LectureHallStatus':'4','TimeSigningUp':'2000-01-01T00:00:00'}}
        self.assertEqual(attempt(c,{'DataId':'x'},sleep=lambda _:None)['state'],'full')
        self.assertEqual(c.posts,0)

class RecoveryAndConcurrencyTests(unittest.TestCase):
    runner=ResilienceTests.runner
    def test_uncertain_submission_reconciles_success_without_resubmitting(self):
        r=self.runner();row=PolicyTests().row(DataId='x')
        r.ledger.put(row,'uncertain','submission_network_unknown')
        c=Fake();r.client=lambda **kw:c
        r.reconcile();r.execute=True;r.schedule()
        self.assertEqual(r.ledger.get('x')['state'],'won')
        self.assertEqual(c.posts,0);self.assertFalse(r.futures)
    def test_network_outage_then_scan_recovers_on_next_interval(self):
        from urllib.error import URLError
        r=self.runner();row=PolicyTests().row(DataId='x')
        class C(Fake):
            server_offset=0;offline=True
            def get_lecture_list(self,**kw):
                if self.offline:raise URLError('offline')
                return {'state':'success','data':{'row':[row] if kw['status']==1 else []}}
        c=C();r.client=lambda **kw:c;r.last_scan=0;r.tick()
        self.assertEqual(r.status['scan'],'error')
        c.offline=False;r.last_scan=0;r.tick()
        self.assertEqual(r.status['scan'],'ok');self.assertEqual(r.ledger.get('x')['state'],'queued')
    def test_two_lectures_can_submit_concurrently_and_each_confirm_success(self):
        import threading
        r=self.runner();r.execute=True;barrier=threading.Barrier(2)
        class C(Fake):
            def signup(self,code):barrier.wait(timeout=2);return super().signup(code)
        r.client=lambda **kw:C()
        for did in ('a','b'):r.ledger.put(PolicyTests().row(DataId=did,TimeSigningUp='2000-01-01T00:00:00'),'queued')
        r.schedule()
        for future,row in r.futures.values():future.result(timeout=3)
        r.complete()
        self.assertEqual([r.ledger.get(x)['state'] for x in ('a','b')],['won','won'])

class DetailPolicyTests(unittest.TestCase):
    def test_new_detail_level_outside_school_and_college_is_excluded(self):
        c=Fake();base=c.get_lecture_detail('x')['data'];base['ClassLevel']='3'
        c.get_lecture_detail=lambda did:{'state':'success','data':base}
        self.assertEqual(attempt(c,{'DataId':'x'},sleep=lambda _:None)['state'],'excluded')
        self.assertEqual(c.posts,0)

class OpeningRecoveryTests(unittest.TestCase):
    runner=ResilienceTests.runner
    def test_retryable_credentials_can_run_at_opening_without_waiting_next_discovery(self):
        from unittest.mock import patch
        r=self.runner();r.execute=True
        row=PolicyTests().row(DataId='near',TimeSigningUp='2000-01-01T00:00:00')
        r.ledger.put(row,'retry','credential_not_ready',next_check=0)
        with patch.object(r,'work',return_value={'state':'won','reason':'school_confirmed'}):
            r.schedule()
            self.assertIn('near',r.futures)
            r.futures['near'][0].result(timeout=1);r.complete()
        self.assertEqual(r.ledger.get('near')['state'],'won')
    def test_queued_worker_is_started_before_unrelated_slow_discovery(self):
        from unittest.mock import patch
        r=self.runner();r.execute=True;r.last_scan=0
        row=PolicyTests().row(DataId='near',TimeSigningUp='2000-01-01T00:00:00');r.ledger.put(row,'queued')
        def scan():self.assertIn('near',r.futures)
        with patch.object(r,'work',return_value={'state':'won','reason':'school_confirmed'}),patch.object(r,'scan',side_effect=scan):r.tick()
        self.assertEqual(r.status.get('scan'),'not_started')
        self.assertIn('near',r.futures)

class ClosedQueueTests(unittest.TestCase):
    runner=ResilienceTests.runner
    def test_closed_detail_does_not_reenter_queue_from_stale_list(self):
        r=self.runner();row=PolicyTests().row()
        class C(Fake):
            server_offset=0
            def get_lecture_list(self,**kw):return {'state':'success','data':{'row':[row.copy()] if kw['status']==1 else []}}
            def get_lecture_detail(self,did):return {'state':'success','data':{'CampusCodeName':'嘉定校区','LectureHallStatus':2}}
            def set_credentials(self,did):raise AssertionError('closed lecture must not request credentials')
        r.client=lambda **kw:C();r.scan()
        self.assertEqual(r.ledger.get('x')['state'],'full')
    def test_existing_closed_queue_is_cleaned_without_submitting(self):
        r=self.runner();r.execute=True
        row=PolicyTests().row(LectureHallStatus=2)
        r.ledger.put(row,'queued');r.schedule()
        self.assertEqual(r.ledger.get('x')['state'],'full')
        self.assertFalse(r.futures)

class MissingCampusTests(unittest.TestCase):
    runner=ResilienceTests.runner
    def test_transient_missing_campus_is_rechecked_then_queued(self):
        import time
        r=self.runner();row=PolicyTests().row();row['CampusCodeName']=None
        class C(Fake):
            server_offset=0;campus_value=None
            def get_lecture_list(self,**kw):return {'state':'success','data':{'row':[row.copy()] if kw['status']==1 else []}}
            def get_lecture_detail(self,did):return {'state':'success','data':{'CampusCodeName':self.campus_value}}
        c=C();r.client=lambda **kw:c;r.scan();rec=r.ledger.get('x')
        self.assertEqual(rec['state'],'retry')
        self.assertLessEqual(rec['next_check']-time.time(),60)
        self.assertFalse(r.futures)
        c.campus_value='嘉定校区';r.ledger.db.execute('UPDATE lectures SET next_check=0');r.ledger.db.commit();r.scan()
        self.assertEqual(r.ledger.get('x')['state'],'queued')
    def test_worker_missing_campus_retries_without_submission(self):
        c=Fake(campus=None);r=attempt(c,{'DataId':'x'},sleep=lambda _:None)
        self.assertEqual(r['state'],'retry');self.assertEqual(c.posts,0)

class QualificationIsolationTests(unittest.TestCase):
    runner=ResilienceTests.runner
    def test_one_school_500_does_not_abort_other_lectures(self):
        from urllib.error import HTTPError
        r=self.runner();rows=[PolicyTests().row(DataId=x) for x in ('bad','good')]
        class C(Fake):
            server_offset=0
            def get_lecture_list(self,**kw):return {'state':'success','data':{'row':[x.copy() for x in rows] if kw['status']==1 else []}}
            def set_credentials(self,did):
                if did=='bad':raise HTTPError('https://lecture.tongji.edu.cn/api',500,'server error',None,None)
                return super().set_credentials(did)
        r.client=lambda **kw:C();r.scan()
        self.assertEqual(r.ledger.get('bad')['state'],'retry')
        self.assertEqual(r.ledger.get('good')['state'],'queued')


class MinLectureTimeTests(unittest.TestCase):
    def test_boundary_and_omitted_filter(self):
        from autobook import parse_min_lecture_time, lecture_time_allowed, candidate

        cutoff = parse_min_lecture_time('2026-12-18 00:00:00')
        self.assertEqual(cutoff, parse_min_lecture_time('2026-12-18'))
        self.assertIsNone(parse_min_lecture_time(None))
        self.assertIsNone(parse_min_lecture_time(''))

        base_row = {
            'DataId': 'lec1',
            'ClassLevel': '1',
            'LectureHallStatus': 3,
            'LectureTimeEnd': '2026-12-20T20:00:00',
            'TimeSigningUp': '2026-12-15T12:00:00',
            'CampusCodeName': '四平路校区',
        }
        before = dict(base_row, LectureTimeStart='2026-12-17T23:59:59')
        exact = dict(base_row, LectureTimeStart='2026-12-18T00:00:00')
        after = dict(base_row, LectureTimeStart='2026-12-18T18:30:00')
        missing = dict(base_row)

        self.assertFalse(lecture_time_allowed(before, cutoff))
        self.assertTrue(lecture_time_allowed(exact, cutoff))
        self.assertTrue(lecture_time_allowed(after, cutoff))
        self.assertFalse(lecture_time_allowed(missing, cutoff))
        self.assertTrue(lecture_time_allowed(before, None))
        self.assertTrue(lecture_time_allowed(missing, None))

        now_ts = parse_min_lecture_time('2026-12-11 12:00:00')
        self.assertFalse(candidate(before, now=now_ts, levels=('1',), min_lecture_time=cutoff))
        self.assertTrue(candidate(exact, now=now_ts, levels=('1',), min_lecture_time=cutoff))
        self.assertTrue(candidate(before, now=now_ts, levels=('1',), min_lecture_time=None))

    def test_scan_and_attempt_enforce_min_lecture_time(self):
        import json
        from autobook import Runner, parse_min_lecture_time

        with tempfile.TemporaryDirectory() as t:
            p = Path(t)
            (p / 'config.json').write_text(
                json.dumps(
                    {
                        'session': {'pg_asp_session_id': 'mock'},
                        'filter': {
                            'campuses': ['四平路'],
                            'levels': ['校级'],
                            'min_lecture_time': '2026-12-18 00:00:00',
                        },
                        'targets': [],
                    }
                )
            )
            r = Runner(p, execute=False)
            self.addCleanup(r.close)

            rows = [
                {
                    'DataId': 'early',
                    'ClassLevel': '1',
                    'LectureHallStatus': 1,
                    'LectureTimeStart': '2026-12-17T23:59:59',
                    'LectureTimeEnd': '2026-12-19T20:00:00',
                    'TimeSigningUp': '2026-12-10T12:00:00',
                    'Cathedra': 'Early',
                },
                {
                    'DataId': 'ontime',
                    'ClassLevel': '1',
                    'LectureHallStatus': 1,
                    'LectureTimeStart': '2026-12-18T00:00:00',
                    'LectureTimeEnd': '2026-12-19T20:00:00',
                    'TimeSigningUp': '2026-12-10T12:00:00',
                    'Cathedra': 'OnTime',
                },
            ]

            class C(Fake):
                server_offset = 0

                def get_lecture_list(self, **kw):
                    return {'state': 'success', 'data': {'row': [x.copy() for x in rows] if kw['status'] == 1 else []}}

                def get_lecture_detail(self, did):
                    match = next(x for x in rows if x['DataId'] == did)
                    return {'state': 'success', 'data': dict(match, CampusCodeName='四平路校区')}

            r.client = lambda **kw: C()
            r.scan()
            self.assertIsNone(r.ledger.get('early'))
            self.assertEqual(r.ledger.get('ontime')['state'], 'queued')

            # attempt() also blocks if detail time moves earlier than min_lecture_time
            c_early = Fake(campus='四平路校区')
            c_early.get_lecture_detail = lambda did: {
                'state': 'success',
                'data': {
                    'ClassLevel': '1',
                    'CampusCodeName': '四平路校区',
                    'LectureHallStatus': 1,
                    'LectureTimeStart': '2026-12-17T23:59:59',
                    'TimeSigningUp': '2026-12-10T12:00:00',
                },
            }
            res = attempt(
                c_early,
                {'DataId': 'x'},
                sleep=lambda _: None,
                campuses=('四平路',),
                levels=('1',),
                min_lecture_time=parse_min_lecture_time('2026-12-18 00:00:00'),
            )
            self.assertEqual(res, {'state': 'excluded', 'reason': 'before_min_lecture_time'})
            self.assertEqual(c_early.posts, 0)


class ListDetailTests(unittest.TestCase):
    runner=ResilienceTests.runner

    def test_missing_end_time_and_reopened_seat(self):
        r=self.runner()
        row=PolicyTests().row(LectureHallStatus=2)
        end=row.pop('LectureTimeEnd')
        class C(Fake):
            server_offset=0
            def get_lecture_list(self,**kw):
                return {'state':'success','data':{'row':[row.copy()] if kw['status']==row['LectureHallStatus'] else []}}
            def get_lecture_detail(self,did):
                return {'state':'success','data':dict(row,LectureTimeEnd=end)}
        r.client=lambda **kw:C()
        r.scan()
        self.assertEqual(r.ledger.get('x')['state'],'full')
        row['LectureHallStatus']=1
        r.scan()
        self.assertEqual(r.ledger.get('x')['state'],'queued')
        self.assertEqual(r.ledger.get('x')['row']['LectureTimeEnd'],end)

    def test_future_opening_uses_detail_and_waits_for_credentials(self):
        r=self.runner()
        row=PolicyTests().row(TimeSigningUp=(datetime.now(timezone.utc)+timedelta(hours=2)).isoformat())
        end=row.pop('LectureTimeEnd')
        class C(Fake):
            server_offset=0
            def get_lecture_list(self,**kw):
                return {'state':'success','data':{'row':[row.copy()] if kw['status']==3 else []}}
            def get_lecture_detail(self,did):
                return {'state':'success','data':dict(row,LectureTimeEnd=end)}
            def set_credentials(self,did):raise AssertionError('too early')
        r.client=lambda **kw:C()
        r.scan()
        self.assertEqual(r.ledger.get('x')['state'],'queued')
