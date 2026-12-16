import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit, parse_qs
import uuid
sys.path.insert(0,str(Path(__file__).resolve().parents[1] / 'src'))
from tiktok_oauth import TikTokConnections, load_tiktok_client
from tiktok_publish import TikTokProvider, TikTokAPIError, prepare_tiktok_review, validate_options, upload_url, upload_plan, CHUNK, WHOLE_UPLOAD_LIMIT, MAX_BYTES
from vault import Vault
from core import digest, published
from test_direct import Reply, Transport
import requests

CREATOR = {'creator_nickname':'Creator','privacy_level_options':['SELF_ONLY','PUBLIC_TO_EVERYONE'],
           'max_video_post_duration_sec':60,'comment_disabled':False,'duet_disabled':True,'stitch_disabled':False}
OPTIONS = {'title':'Meu vídeo','privacy_level':'SELF_ONLY','consent':True,'disable_comment':True,'disable_duet':True,
           'disable_stitch':True,'brand_content_toggle':False,'brand_organic_toggle':False,'is_aigc':False}
def ok(data): return Reply(data={'data':data,'error':{'code':'ok'}})
class Conn:
    def public_posting_allowed(self): return True
    def access(self,p,a):
        assert (p,a) == ('tiktok','creator-open-id')
        return 'private-token'

class TikTokTests(unittest.TestCase):
    def test_upload_plan_boundaries_and_complete_byte_coverage(self):
        for size in [1,4_999_999,5_000_000,CHUNK,11_630_311,WHOLE_UPLOAD_LIMIT,
                     WHOLE_UPLOAD_LIMIT+1,7*CHUNK,7*CHUNK+17,MAX_BYTES]:
            chunk,count=upload_plan(size)
            self.assertEqual(count,size//chunk)
            if size<=WHOLE_UPLOAD_LIMIT:
                self.assertEqual((chunk,count),(size,1))
            else:
                self.assertGreater(count,1)
                self.assertTrue(5_000_000<=chunk<=64_000_000)
            parts=[chunk]*(count-1)+[size-chunk*(count-1)]
            self.assertEqual(sum(parts),size)
            self.assertLessEqual(parts[-1],128_000_000)
        for size in [0,-1,True,1.5,MAX_BYTES+1]:
            with self.assertRaises(ValueError): upload_plan(size)

    def test_reported_video_size_initializes_and_transfers_one_exact_chunk(self):
        size=11_630_311
        with self.source.open('wb') as stream: stream.truncate(size)
        self.job['fingerprint']=digest(self.source)
        p=self.provider([ok(CREATOR),ok(CREATOR),self.init(),
                        ok({'status':'PROCESSING_UPLOAD','uploaded_bytes':0}),Reply(201),ok({'status':'PUBLISH_COMPLETE'})])
        p.submit(self.job); p.status(self.job['id'])
        init=p.http.calls[2][1]['json']['source_info']
        self.assertEqual(init,{'source':'FILE_UPLOAD','video_size':size,'chunk_size':size,'total_chunk_count':1})
        p.status(self.job['id'])
        put=p.http.calls[-1]
        self.assertEqual(len(put[1]['data']),size)
        self.assertEqual(put[1]['headers']['Content-Range'],f'bytes 0-{size-1}/{size}')
        self.assertTrue(published(p.status(self.job['id']),['tiktok']))

    def test_plural_invalid_params_preserves_only_safe_fields_and_allows_new_review(self):
        reviews=[]
        err=Reply(400,{'error':{'code':'invalid_params','message':'The total chunk count is invalid. chunk_size: private-token', 'log_id':'SAFE_LOG'}})
        p=self.provider([ok(CREATOR),ok(CREATOR),err,ok(CREATOR)],
                        lambda *a:reviews.append(True) or (dict(OPTIONS) if len(reviews)==1 else None))
        p.submit(self.job)
        with self.assertRaisesRegex(TikTokAPIError,'total_chunk_count, chunk_size'):
            p.status(self.job['id'])
        record=p.journal(self.job['id']).read()
        self.assertEqual(record['stage'],'prepared')
        self.assertEqual(record['last_error']['fields'],['total_chunk_count','chunk_size'])
        self.assertNotIn('private-token',json.dumps(record))
        with self.assertRaisesRegex(RuntimeError,'cancelado'): p.status(self.job['id'])
        self.assertEqual(len(reviews),2)
        self.assertFalse(any(c[0][0]=='PUT' for c in p.http.calls))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        self.source = self.root / 'clip.mp4'; self.source.write_bytes(b'video-fixture')
        self.job = {'id':str(uuid.uuid4()),'source':str(self.source),'fingerprint':digest(self.source),
                    'platforms':'["tiktok"]','caption':'Revise esta legenda'}
        self.probe = patch('tiktok_publish.duration',return_value=30); self.probe.start()
    def tearDown(self): self.probe.stop(); self.temp.cleanup()
    def provider(self,replies,review=lambda *args: dict(OPTIONS)):
        return TikTokProvider(self.root,Conn(),'creator-open-id',Transport(replies),review=review)
    def init(self): return ok({'publish_id':'v_pub_file~1','upload_url':'https://open-upload.tiktokapis.com/video/?upload_id=1&upload_token=private'})
    def test_explicit_review_precedes_init_and_only_publish_complete_confirms(self):
        calls = []
        p = self.provider([ok(CREATOR),ok(CREATOR),self.init(),ok({'status':'PROCESSING_UPLOAD','uploaded_bytes':0}),Reply(201),
                           ok({'status':'SEND_TO_USER_INBOX'}),ok({'status':'PUBLISH_COMPLETE'})],
                          lambda *args: calls.append(args) or dict(OPTIONS))
        p.submit(self.job); self.assertEqual(p.http.calls,[])
        self.assertFalse(published(p.status(self.job['id']),['tiktok']))
        self.assertEqual(len(calls),1)
        self.assertEqual(p.http.calls[2][1]['json']['post_info']['title'],OPTIONS['title'])
        self.assertFalse(published(p.status(self.job['id']),['tiktok']))
        self.assertNotIn('Authorization',p.http.calls[4][1]['headers'])
        self.assertFalse(published(p.status(self.job['id']),['tiktok']))
        self.assertTrue(published(p.status(self.job['id']),['tiktok']))
        self.assertTrue(self.source.exists())
        self.assertNotIn(b'private',p.journal(self.job['id']).path.read_bytes())
    def test_cancel_and_unselected_privacy_send_no_video(self):
        for selected in [None,{**OPTIONS,'privacy_level':None}]:
            self.job['id'] = str(uuid.uuid4())
            p = self.provider([ok(CREATOR)],lambda *args:selected)
            p.submit(self.job)
            with self.assertRaises((ValueError,RuntimeError)): p.status(self.job['id'])
            self.assertEqual(len(p.http.calls),1)
            self.assertEqual(p.journal(self.job['id']).read()['stage'],'prepared')
    def test_lost_init_response_never_reinitializes(self):
        p = self.provider([ok(CREATOR),ok(CREATOR),requests.Timeout()])
        p.submit(self.job)
        with self.assertRaises(RuntimeError): p.status(self.job['id'])
        with self.assertRaisesRegex(RuntimeError,'abertura'): p.status(self.job['id'])
        self.assertEqual(len(p.http.calls),3)
    def test_broker_limit_before_init_preserves_prepared_state(self):
        from connections import ConnectionRateLimit
        p=self.provider([ok(CREATOR),ok(CREATOR)])
        p.submit(self.job)
        with patch.object(p.connections,'access',side_effect=['token','token',ConnectionRateLimit(60)]):
            with self.assertRaises(ConnectionRateLimit): p.status(self.job['id'])
        self.assertEqual(p.journal(self.job['id']).read()['stage'],'prepared')
        self.assertEqual(len(p.http.calls),2)
        self.assertTrue(self.source.exists())
    def test_upload_timeout_recovery_queries_bytes_before_resending(self):
        p = self.provider([ok(CREATOR),ok(CREATOR),self.init(),ok({'status':'PROCESSING_UPLOAD','uploaded_bytes':0}),requests.Timeout(),
                           ok({'status':'PROCESSING_UPLOAD','uploaded_bytes':self.source.stat().st_size}),ok({'status':'PUBLISH_COMPLETE'})])
        p.submit(self.job); p.status(self.job['id'])
        with self.assertRaises(RuntimeError): p.status(self.job['id'])
        p.status(self.job['id'])
        self.assertTrue(published(p.status(self.job['id']),['tiktok']))
        self.assertEqual(sum(c[0][0] == 'PUT' for c in p.http.calls),1)
    def test_disclosure_duration_interactions_and_utf16_are_validated(self):
        for opts,seconds in [({**OPTIONS,'consent':False},30),({**OPTIONS,'brand_content_toggle':True},30),
                             ({**OPTIONS,'disable_duet':False},30),(OPTIONS,61),({**OPTIONS,'title':'😀'*1101},30)]:
            with self.assertRaises(ValueError): validate_options(opts,CREATOR,seconds)
    def test_arbitrary_upload_urls_are_rejected(self):
        for url in ['http://open-upload.tiktokapis.com/video/?a=1','https://open-upload.tiktokapis.com.evil.test/video/?a=1',
                    'https://user:pass@open-upload.tiktokapis.com/video/?a=1','https://open-upload.tiktokapis.com/other?a=1',
                    'https://open-upload-sg.tiktokapis.com.evil.test/upload?a=1',
                    'https://evil.test@open-upload-sg.tiktokapis.com/upload?a=1',
                    'https://open-upload-sg.tiktokapis.com:444/upload?a=1',
                    'https://open-upload-sg.tiktokapis.com/upload?a=1#fragment',
                    'https://open-upload-sg.tiktokapis.com/upload',
                    'https://open-upload-sg.tiktokapis.com/upload/../other?a=1',
                    'https://open-upload-sg.tiktokapis.com\n/upload?a=1',
                    'https://[broken/upload?a=1', None, {}, 7]:
            with self.assertRaises(RuntimeError): upload_url(url)

    def test_regional_destination_preserves_signed_url_and_uploads(self):
        target = 'https://open-upload-sg.tiktokapis.com/upload?upload_id=1&upload_token=a%2Bb%3D'
        p = self.provider([ok(CREATOR), ok(CREATOR), ok({'publish_id':'v_pub_file~1','upload_url':target}),
                           ok({'status':'PROCESSING_UPLOAD','uploaded_bytes':0}), Reply(201),
                           ok({'status':'PUBLISH_COMPLETE'})])
        p.submit(self.job)
        p.status(self.job['id'])
        p.status(self.job['id'])
        self.assertEqual(p.http.calls[4][0], ('PUT', target))
        self.assertFalse(p.http.calls[4][1]['allow_redirects'])
        self.assertNotIn('Authorization', p.http.calls[4][1]['headers'])
        self.assertTrue(published(p.status(self.job['id']), ['tiktok']))
        for host in ('open-upload.tiktokapis.com', 'open-upload-sg.tiktokapis.com', 'upload.us.tiktokapis.com'):
            for path in ('/upload', '/upload/', '/video', '/video/'):
                url = 'https://' + host + path + '?upload_token=signed%2Bvalue'
                self.assertEqual(upload_url(url), url)

    def test_rejected_destination_retains_receipt_without_upload_or_reinit(self):
        p = self.provider([ok(CREATOR), ok(CREATOR),
                           ok({'publish_id':'v_pub_file~1','upload_url':'https://evil.test/upload?token=private'})])
        p.submit(self.job)
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, 'destino de upload'): p.status(self.job['id'])
        record = p.journal(self.job['id']).read()
        self.assertEqual(record['stage'], 'destination_blocked')
        self.assertEqual(record['publish_id'], 'v_pub_file~1')
        self.assertEqual(record['offset'], 0)
        self.assertEqual(len(p.http.calls), 3)
        self.assertNotIn(b'private', p.journal(self.job['id']).path.read_bytes())

    def test_retained_destination_resumes_after_update_without_second_init(self):
        target = 'https://open-upload-sg.tiktokapis.com/upload?upload_token=private'
        p = self.provider([ok(CREATOR), ok(CREATOR), ok({'publish_id':'v_pub_file~1','upload_url':target}),
                           ok({'status':'PROCESSING_UPLOAD','uploaded_bytes':0}), Reply(201)])
        p.submit(self.job)
        with patch('tiktok_publish.UPLOAD_HOSTS', frozenset({'open-upload.tiktokapis.com'})):
            with self.assertRaises(RuntimeError): p.status(self.job['id'])
        p.status(self.job['id'])
        self.assertEqual(len(p.http.calls), 5)
        self.assertEqual(p.journal(self.job['id']).read()['offset'], self.source.stat().st_size)

    def test_test_mode_keeps_account_public_choice_available(self):
        p = self.provider([ok(dict(CREATOR)),ok(dict(CREATOR)),self.init()],lambda *a:{**OPTIONS,'privacy_level':'PUBLIC_TO_EVERYONE'})
        with patch.object(p.connections,'public_posting_allowed',return_value=False):
            p.submit(self.job)
            p.status(self.job['id'])
        self.assertEqual(len(p.http.calls),3)
        self.assertEqual(p.http.calls[2][1]['json']['post_info']['privacy_level'],'PUBLIC_TO_EVERYONE')
        self.assertEqual(p.journal(self.job['id']).read()['stage'],'uploading')
        self.assertEqual(validate_options(OPTIONS,{**CREATOR,'public_posting_allowed':False},30)['privacy_level'],'SELF_ONLY')
        self.assertEqual(validate_options({**OPTIONS,'privacy_level':'PUBLIC_TO_EVERYONE'},
            {**CREATOR,'public_posting_allowed':True},30)['privacy_level'],'PUBLIC_TO_EVERYONE')

    def test_public_policy_is_fail_closed(self):
        (self.root/'tiktok-desktop.json').write_text(json.dumps({'auth_server':'https://auth.example.test','client_key':'fixture-key'}))
        conn = TikTokConnections(self.root,self.root)
        for caps,expected in [({},False),({'tiktok':{}},False),({'tiktok':{'public_posting':'true'}},False),
                              ({'tiktok':{'public_posting':True}},True)]:
            with patch.object(conn,'call',return_value=caps) as call:
                self.assertEqual(conn.public_posting_allowed(),expected)
                call.assert_called_once_with('GET','/capabilities')

    def test_explicit_rejection_keeps_safe_diagnostics_and_requires_new_consent(self):
        reviews = []
        reply = Reply(403,{'error':{'code':'unaudited_client_can_only_post_to_private_accounts',
                                   'message':'private-token must not be saved','log_id':'LOG_123'}})
        p = self.provider([ok(dict(CREATOR)),ok(dict(CREATOR)),reply,ok(dict(CREATOR))],
                          lambda *a: reviews.append(True) or (dict(OPTIONS) if len(reviews)==1 else None))
        p.submit(self.job)
        with self.assertRaisesRegex(TikTokAPIError,'conta privada'): p.status(self.job['id'])
        record = p.journal(self.job['id']).read()
        self.assertEqual(record['stage'],'prepared')
        self.assertEqual(record['last_error'],{'code':'unaudited_client_can_only_post_to_private_accounts','http_status':403,'log_id':'LOG_123'})
        self.assertNotIn('private-token',json.dumps(record))
        with self.assertRaisesRegex(RuntimeError,'cancelado'): p.status(self.job['id'])
        self.assertEqual(len(reviews),2)
        self.assertEqual(len(p.http.calls),4)
        self.assertTrue(self.source.exists())

    def test_uncertain_init_errors_never_automatically_retry(self):
        for status,body in [(503,{'error':{'code':'internal_error'}}),(400,{'error':{'code':'new_unknown_code'}}),
                            (200,{}),(400,{'error':{'code':'invalid_param'},'data':{'publish_id':'v_pub_file~1'}}),
                            (400,{'error':{'code':'invalid_params'},'data':{'publish_id':'v_pub_file~1'}})]:
            self.job['id'] = str(uuid.uuid4())
            p = self.provider([ok(dict(CREATOR)),ok(dict(CREATOR)),Reply(status,body)])
            p.submit(self.job)
            with self.assertRaises(RuntimeError): p.status(self.job['id'])
            self.assertEqual(p.journal(self.job['id']).read()['stage'],'initializing')
            with self.assertRaisesRegex(RuntimeError,'abertura'): p.status(self.job['id'])
            self.assertEqual(len(p.http.calls),3)

    def test_explicit_preupload_recovery_preserves_parent_other_networks_and_backup(self):
        p = self.provider([ok(dict(CREATOR)),ok(dict(CREATOR)),requests.Timeout(),ok(dict(CREATOR))])
        p.submit(self.job)
        with self.assertRaises(RuntimeError): p.status(self.job['id'])
        prior = p.journal(self.job['id']).read()
        parent_id = str(uuid.uuid4())
        parent = Vault(self.root/'multi-uploads'/(parent_id+'.bin'))
        parent.write({'entries':{'tiktok':{'account_id':p.account_id,'job':self.job},
                                 'instagram':{'result':{'status':'completed','video_id':'confirmed'}}}})
        parent_bytes = parent.path.read_bytes()
        prepare_tiktok_review(self.root,parent_id)
        self.assertEqual(parent.path.read_bytes(),parent_bytes)
        self.assertEqual(p.journal(self.job['id']).read()['stage'],'prepared')
        self.assertEqual(Vault(self.root/'tiktok-recovery'/(self.job['id']+'.bin')).read(),prior)
        self.assertEqual(len(p.http.calls),3)  # Recovery is local only.
        p.review = lambda *a:None
        with self.assertRaisesRegex(RuntimeError,'cancelado'): p.status(self.job['id'])
        self.assertEqual(len(p.http.calls),4)  # Only creator info, no new init/upload.

    def test_recovery_rejects_started_upload_wrong_account_or_changed_source(self):
        p = self.provider([])
        p.submit(self.job)
        vault = p.journal(self.job['id'])
        base = {**vault.read(),'stage':'initializing','offset':0}
        for delta in [{'stage':'uploading'},{'publish_id':'known-id'},{'upload_url':'https://example.test'},
                      {'offset':1},{'pending_end':12},{'account_id':'other'},{'stage':'complete'}]:
            record = {**base,**delta}; vault.write(record)
            with self.assertRaises(RuntimeError): p.prepare_review_before_upload(self.job['id'])
            self.assertEqual(vault.read(),record)
        vault.write(base); self.source.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError,'mudou'): p.prepare_review_before_upload(self.job['id'])
        self.assertEqual(vault.read(),base)
        self.assertFalse((self.root/'tiktok-recovery').exists())
        self.assertFalse(p.http.calls)

    def test_repeated_explicit_recovery_keeps_each_previous_record(self):
        p=self.provider([]); p.submit(self.job)
        vault=p.journal(self.job['id'])
        first={**vault.read(),'stage':'initializing','offset':0}
        vault.write(first); p.prepare_review_before_upload(self.job['id'])
        second={**vault.read(),'stage':'initializing','last_error':{'code':'invalid_params','http_status':400}}
        vault.write(second); p.prepare_review_before_upload(self.job['id'])
        backups=[Vault(path).read() for path in (self.root/'tiktok-recovery').glob('*.bin')]
        self.assertEqual(len(backups),2)
        self.assertIn(first,backups); self.assertIn(second,backups)
        self.assertEqual(vault.read()['stage'],'prepared')
        self.assertFalse(p.http.calls)
    def test_registration_rejects_secret_and_oauth_tampering(self):
        config = {'auth_server':'https://auth.example.test','client_key':'public-key'}
        path = self.root / 'tiktok-desktop.json'; path.write_text(json.dumps(config))
        conn = TikTokConnections(self.root,self.root)
        redirect = 'http://127.0.0.1:12345/oauth/tiktok/callback/'
        challenge = hashlib.sha256(b'v'*64).hexdigest()
        params = {'client_key':'public-key','redirect_uri':redirect,'response_type':'code','state':'s'*43,
                  'scope':'user.info.basic,video.publish','code_challenge':challenge,'code_challenge_method':'S256'}
        self.assertEqual(conn.validate_authorization('https://www.tiktok.com/v2/auth/authorize/?' + urlencode(params),redirect,challenge),'s'*43)
        for change in [{'scope':'user.info.basic,video.upload'}, {'client_key':'other'}, {'redirect_uri':'http://evil.test/'}]:
            with self.assertRaises(RuntimeError): conn.validate_authorization('https://www.tiktok.com/v2/auth/authorize/?' + urlencode({**params,**change}),redirect,challenge)
        path.write_text(json.dumps({**config,'client_secret':'must-not-ship'}))
        with self.assertRaises(ValueError): load_tiktok_client(self.root)

    def test_last_upload_chunk_includes_remainder_without_extra_request(self):
        size = 7 * CHUNK + 17
        with self.source.open('wb') as stream: stream.truncate(size)
        self.job['fingerprint'] = digest(self.source)
        replies=[ok(CREATOR),ok(CREATOR),self.init()]
        for index in range(7):
            replies.extend([ok({'status':'PROCESSING_UPLOAD','uploaded_bytes':index*CHUNK}),Reply(201 if index==6 else 206)])
        replies.append(ok({'status':'PUBLISH_COMPLETE'}))
        p = self.provider(replies)
        p.submit(self.job); p.status(self.job['id'])
        init = p.http.calls[2][1]['json']['source_info']
        self.assertEqual((init['chunk_size'],init['total_chunk_count']),(CHUNK,7))
        for _ in range(7): p.status(self.job['id'])
        puts = [call[1] for call in p.http.calls if call[0][0]=='PUT']
        self.assertEqual([len(call['data']) for call in puts],[CHUNK]*6+[CHUNK+17])
        self.assertEqual(puts[-1]['headers']['Content-Range'],f'bytes {6*CHUNK}-{size-1}/{size}')
        self.assertTrue(published(p.status(self.job['id']),['tiktok']))

    def test_real_loopback_rejects_wrong_state_and_host_before_accepting_code(self):
        (self.root/'tiktok-desktop.json').write_text(json.dumps({'auth_server':'https://auth.example.test','client_key':'fixture-key'}))
        connection = TikTokConnections(self.root,self.root)
        calls, outcomes, errors, threads = [], [], [], []
        state, sid, secret = 's'*43, 'i'*43, 'p'*43
        def call(method,path,auth='',**kwargs):
            calls.append((method,path,auth,kwargs))
            if path=='/capabilities': return {'tiktok':{'login':True}}
            if path=='/oauth/start/tiktok':
                body = kwargs['json']
                params = {**body,'client_key':'fixture-key','response_type':'code','scope':'user.info.basic,video.publish',
                          'code_challenge_method':'S256','state':state}
                return {'session_id':sid,'poll_secret':secret,'authorize_url':'https://www.tiktok.com/v2/auth/authorize/?'+urlencode(params)}
            if path.startswith('/oauth/tiktok/complete/'):
                self.assertEqual(auth,secret)
                self.assertEqual(kwargs['json']['code'],'fixture-code')
                start = next(c[3]['json'] for c in calls if c[1]=='/oauth/start/tiktok')
                self.assertEqual(hashlib.sha256(kwargs['json']['code_verifier'].encode()).hexdigest(),start['code_challenge'])
                return {'status':'ready'}
            if path.startswith('/oauth/poll/'):
                return {'status':'ready','account':{'provider':'tiktok','id':'creator-open-id','name':'Creator','grant_id':'g'*43,'grant_secret':'h'*43}}
            if path.startswith('/grants/'):
                return {'provider':'tiktok','account_id':'creator-open-id','access_token':'fixture-access-token'}
            raise AssertionError(path)
        def open_browser(url):
            redirect = parse_qs(urlsplit(url).query)['redirect_uri'][0]
            def browser():
                try:
                    with requests.Session() as session:
                        session.trust_env = False
                        outcomes.append(session.get(redirect,params={'state':'wrong','code':'bad'},timeout=5).status_code)
                        outcomes.append(session.get(redirect,params={'state':state,'code':'bad'},headers={'Host':'evil.test'},timeout=5).status_code)
                        response = session.get(redirect,params={'state':state,'code':'fixture-code'},timeout=5)
                        outcomes.append(response.status_code)
                        self.assertEqual(response.headers['Referrer-Policy'],'no-referrer')
                except Exception as exc: errors.append(exc)
            thread = threading.Thread(target=browser,daemon=True); threads.append(thread); thread.start()
            return True
        with patch.object(connection,'call',side_effect=call):
            result = connection.connect('tiktok',threading.Event(),open_browser,timeout=10)
        for thread in threads: thread.join(6)
        self.assertFalse(errors)
        self.assertEqual(outcomes,[400,400,200])
        self.assertEqual(result,{'id':'creator-open-id','name':'Creator'})
        self.assertEqual(connection.accounts(),{'tiktok':result})
        self.assertNotIn(b'fixture-access-token',connection.vault.path.read_bytes())
