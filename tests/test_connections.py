import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from connections import Connections, ConnectionRateLimit, MediaSlotBusy, retry_delay
from test_direct import Reply, Transport

ACCESS='/grants/'+'g'*43+'/access'


class ConnectionsTests(unittest.TestCase):
    def test_media_occupancy_is_not_a_rate_limit_and_never_auto_retried(self):
        path='/grants/'+'g'*43+'/media/12345678-1234-1234-1234-123456789abc'
        for status,body in [(409,{'code':'media_busy'}),(429,{'error':'Há outro envio temporário em andamento. Aguarde a limpeza ou conclua o pedido.'})]:
            c=self.conn([Reply(status,data=body)])
            with patch.object(c,'wait_rate_limit') as wait:
                with self.assertRaisesRegex(MediaSlotBusy,'pedido pendente'):
                    c.call('POST',path,'secret',json={'size':10})
            wait.assert_not_called()
            self.assertEqual(len(c.http.calls),1)

    def test_real_media_rate_limit_still_reports_retry_after(self):
        c=self.conn([Reply(429,data={'error':'limit'},headers={'Retry-After':'17'})])
        with self.assertRaises(ConnectionRateLimit) as error:
            c.call('POST','/grants/'+'g'*43+'/media/12345678-1234-1234-1234-123456789abc','secret')
        self.assertEqual(error.exception.retry_after,17)

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
    def conn(self,replies):
        return Connections(self.root,'https://auth.example.test',Transport(replies))

    def test_429_waits_then_retries_only_token_query(self):
        c=self.conn([Reply(429,headers={'Retry-After':'12'}),Reply(data={'access_token':'fixture'})])
        with patch.object(c,'wait_rate_limit') as wait:
            self.assertEqual(c.call('POST',ACCESS,'secret')['access_token'],'fixture')
        wait.assert_called_once_with(12)
        self.assertEqual(len(c.http.calls),2)

    def test_429_does_not_retry_mutations(self):
        for method,path in [('POST','/oauth/start/tiktok'),('POST','/oauth/tiktok/complete/'+'x'*43),
                            ('POST','/grants/'+'g'*43+'/media/job'),('DELETE','/grants/'+'g'*43)]:
            c=self.conn([Reply(429)])
            with patch.object(c,'wait_rate_limit') as wait:
                with self.assertRaisesRegex(ConnectionRateLimit,'Não é necessário reconectar'):
                    c.call(method,path,'secret')
            wait.assert_not_called()
            self.assertEqual(len(c.http.calls),1)

    def test_retry_budget_never_waits_forever_or_ignores_retry_after(self):
        for delays,expected in [(['60']*4,3),(['600'],0)]:
            c=self.conn([Reply(429,headers={'Retry-After':d}) for d in delays])
            with patch.object(c,'wait_rate_limit') as wait:
                with self.assertRaises(ConnectionRateLimit): c.call('POST',ACCESS,'secret')
            self.assertEqual(wait.call_count,expected)
            self.assertEqual(len(c.http.calls),expected+1)

    def test_wait_can_be_paused_without_retry(self):
        c=self.conn([Reply(429)])
        stop=threading.Event(); stop.set(); reports=[]
        c.configure_retry(stop,reports.append)
        with self.assertRaisesRegex(RuntimeError,'cancelada'): c.call('POST',ACCESS,'secret')
        self.assertTrue(reports)
        self.assertEqual(len(c.http.calls),1)

    def test_access_is_cached_in_memory_only_until_expiry_and_bound_to_grant(self):
        c=self.conn([Reply(data={'access_token':'one','expires_at':1500}),
                     Reply(data={'access_token':'two','expires_at':1500}),Reply(data={'access_token':'three','expires_at':1500})])
        with patch('connections.time.time',return_value=1000),patch('connections.time.monotonic',return_value=100) as monotonic:
            first=c.call('POST',ACCESS,'secret'); first['access_token']='tampered'
            self.assertEqual(c.call('POST',ACCESS,'secret')['access_token'],'one')
            self.assertEqual(c.call('POST',ACCESS,'different')['access_token'],'two')
            monotonic.return_value=401
            self.assertEqual(c.call('POST',ACCESS,'secret')['access_token'],'three')
        self.assertFalse(c.vault.path.exists())

    def test_missing_or_expired_expiry_never_caches(self):
        for expiry in [None,1010,float('nan'),True]:
            c=self.conn([Reply(data={'access_token':'first','expires_at':expiry}),Reply(data={'access_token':'second'})])
            with patch('connections.time.time',return_value=1000):
                c.call('POST',ACCESS,'secret')
                self.assertEqual(c.call('POST',ACCESS,'secret')['access_token'],'second')

    def test_save_and_disconnect_clear_memory_cache(self):
        c=self.conn([Reply(data={'access_token':'one','expires_at':1500}),Reply(data={'disconnected':True})])
        with patch('connections.time.time',return_value=1000): c.call('POST',ACCESS,'secret')
        c.save('tiktok',{'id':'account','grant_id':'g'*43,'grant_secret':'secret'})
        self.assertFalse(c._access_cache)
        c._access_cache[('dummy','secret')]=(999999999,{'access_token':'fixture'})
        c.disconnect('tiktok')
        self.assertFalse(c._access_cache)
        self.assertEqual(c.accounts(),{})

    def test_http_date_and_missing_retry_after(self):
        with patch('connections.time.time',return_value=0):
            self.assertEqual(retry_delay('Thu, 01 Jan 1970 00:00:30 GMT'),30)
        self.assertEqual(retry_delay(None),60)
        self.assertEqual(retry_delay('invalid'),60)

    def test_server_errors_and_timeouts_are_never_retried(self):
        import requests
        for reply in [Reply(503),requests.Timeout()]:
            c=self.conn([reply])
            with self.assertRaises(RuntimeError): c.call('POST',ACCESS,'secret')
            self.assertEqual(len(c.http.calls),1)
