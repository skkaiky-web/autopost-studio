import json
from pathlib import Path
import sys
import tempfile
import unittest
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from hosted_oauth import InstagramConnections, FacebookConnections, load_hosted_client
from social_accounts import SocialAccounts, LOGIN_PROVIDERS, PUBLISH_PROVIDERS
from test_direct import Reply, Transport


class ImmediateStop:
    def __init__(self, stopped=False):
        self.stopped = stopped

    def is_set(self):
        return self.stopped

    def wait(self, _seconds):
        return self.stopped


class HostedOAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = {'auth_server': 'https://auth.example.test', 'instagram_client_id': '123'}
        (self.root / 'social-desktop.json').write_text(json.dumps(self.config))
        self.params = {'client_id': '123', 'redirect_uri': 'https://auth.example.test/oauth/callback/instagram/',
                       'response_type': 'code', 'scope': 'instagram_business_basic,instagram_business_content_publish', 'state': 's' * 43}
        self.account = {'provider': 'instagram', 'id': '42', 'name': 'criador', 'grant_id': 'g' * 43, 'grant_secret': 'p' * 43}

    def tearDown(self):
        self.temp.cleanup()

    def connection(self, *, url=None, account=None, extra=None):
        replies = [Reply(data={'instagram': {'login': True, 'publish': False}}),
                   Reply(data={'session_id': 'a' * 43, 'poll_secret': 'b' * 43,
                               'authorize_url': url or 'https://www.instagram.com/oauth/authorize?' + urlencode(self.params)}),
                   Reply(data={'status': 'ready', 'account': account or self.account}),
                   Reply(data={'account_id': '42', 'provider': 'instagram', 'access_token': 'private-access'})]
        http = Transport(replies + (extra or []))
        return InstagramConnections(self.root, self.root, http), http

    def test_success_verifies_identity_and_encrypts_ticket(self):
        conn, http = self.connection(extra=[Reply(data={'account_id': '42', 'provider': 'instagram', 'access_token': 'next'}), Reply(data={'disconnected': True})])
        opened = []
        account = conn.connect('instagram', ImmediateStop(), lambda url: opened.append(url))
        self.assertEqual(account, {'id': '42', 'name': 'criador'})
        self.assertEqual(conn.accounts(), {'instagram': account})
        saved = (self.root / 'meta-accounts.bin').read_bytes()
        self.assertNotIn(b'private-access', saved)
        self.assertNotIn(b'p' * 43, saved)
        self.assertEqual(conn.access('instagram', '42'), 'next')
        with self.assertRaisesRegex(RuntimeError, 'original'):
            conn.access('instagram', '99')
        conn.disconnect('instagram')
        self.assertEqual(conn.accounts(), {})
        self.assertEqual(len(opened), 1)

    def test_never_opens_untrusted_authorization_url(self):
        bad_urls = ['https://www.instagram.com.evil.test/oauth/authorize',
                    'https://www.instagram.com@evil.test/oauth/authorize',
                    'http://www.instagram.com/oauth/authorize',
                    'https://www.instagram.com/oauth/authorize?' + urlencode({**self.params, 'redirect_uri': 'https://evil.test'}),
                    'https://www.instagram.com/oauth/authorize?' + urlencode({**self.params, 'scope': 'instagram_business_manage_messages'}),
                    'https://www.instagram.com/oauth/authorize?' + urlencode({**self.params, 'client_id': '456'})]
        for url in bad_urls:
            with self.subTest(url=url):
                conn, _ = self.connection(url=url)
                with self.assertRaises(RuntimeError):
                    conn.connect('instagram', ImmediateStop(), lambda _: self.fail('Browser must not open'))

    def test_wrong_account_or_provider_never_saved(self):
        for account in [{**self.account, 'provider': 'facebook'}, {**self.account, 'id': '99'}]:
            conn, _ = self.connection(account=account)
            with self.assertRaises(RuntimeError):
                conn.connect('instagram', ImmediateStop(), lambda _: True)
            self.assertEqual(conn.accounts(), {})

    def test_cancel_does_not_open_browser(self):
        conn, _ = self.connection()
        with self.assertRaisesRegex(RuntimeError, 'cancelada'):
            conn.connect('instagram', ImmediateStop(True), lambda _: self.fail('Browser must not open'))

    def test_distribution_rejects_confidential_secret(self):
        (self.root / 'social-desktop.json').write_text(json.dumps({**self.config, 'client_secret': 'forbidden'}))
        with self.assertRaises(ValueError):
            load_hosted_client(self.root)

    def test_disabled_service_explains_activation(self):
        http = Transport([Reply(data={'instagram': {'login': False}})])
        conn = InstagramConnections(self.root, self.root, http)
        with self.assertRaisesRegex(RuntimeError, 'ativação'):
            conn.connect('instagram', ImmediateStop(), lambda _: self.fail('Browser must not open'))

    def test_social_registry_exposes_implemented_instagram_adapter(self):
        registry = SocialAccounts(self.root, self.root)
        self.assertIsInstance(registry.connector('instagram'), InstagramConnections)
        self.assertIn('instagram', LOGIN_PROVIDERS)
        self.assertIn('instagram', PUBLISH_PROVIDERS)
        self.assertEqual('Não conectado', registry.state('instagram', {}))
        account = {'instagram': {'id': '42', 'name': 'criador'}}
        self.assertEqual('criador', registry.state('instagram', account))

    def test_missing_or_bad_instagram_config_does_not_break_other_connections(self):
        config = self.root / 'social-desktop.json'
        config.unlink()
        registry = SocialAccounts(self.root, self.root)
        self.assertIn('Aguardando ativação', registry.state('instagram', {}))
        config.write_text('{"client_secret":"not-allowed"}')
        registry = SocialAccounts(self.root, self.root)
        self.assertIn('Configuração', registry.state('instagram', {}))
        self.assertIn('youtube', registry.connectors)
        self.assertIn('twitter', registry.connectors)


class FacebookOAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = {'auth_server': 'https://auth.example.test', 'instagram_client_id': '123', 'facebook_client_id': '456'}
        (self.root / 'social-desktop.json').write_text(json.dumps(self.config))
        self.params = {'client_id': '456', 'redirect_uri': 'https://auth.example.test/oauth/callback/facebook/', 'response_type': 'code',
                       'scope': 'pages_show_list,pages_read_engagement,pages_manage_posts', 'state': 's' * 43}
        self.account = {'provider': 'facebook', 'id': '20', 'name': 'Demo Cortes', 'grant_id': 'g' * 43, 'grant_secret': 'p' * 43}

    def tearDown(self):
        self.temp.cleanup()

    def connection(self, steps=(), url=None):
        replies = [Reply(data={'facebook': {'login': True}}), Reply(data={
            'session_id': 'a' * 43, 'poll_secret': 'b' * 43,
            'authorize_url': url or 'https://www.facebook.com/v26.0/dialog/oauth?' + urlencode(self.params)})]
        replies += [Reply(data=s) for s in steps]
        replies += [Reply(data={'status': 'ready', 'account': self.account}),
                    Reply(data={'provider': 'facebook', 'account_id': '20', 'access_token': 'private-token'})]
        http = Transport(replies)
        return FacebookConnections(self.root, self.root, http), http

    def test_login_persists_page_without_exposing_ticket(self):
        conn, _ = self.connection()
        opened = []
        self.assertEqual(conn.connect('facebook', ImmediateStop(), lambda url: opened.append(url)), {'id': '20', 'name': 'Demo Cortes'})
        self.assertEqual(len(opened), 1)
        self.assertEqual(conn.accounts()['facebook']['id'], '20')
        self.assertNotIn(b'private-token', (self.root / 'meta-accounts.bin').read_bytes())
        self.assertNotIn(b'p' * 43, (self.root / 'meta-accounts.bin').read_bytes())

    def test_multiple_pages_require_choice_from_authorized_list(self):
        pages = [{'id': '10', 'name': 'Other'}, {'id': '20', 'name': 'Demo Cortes'}]
        conn, _ = self.connection([{'status': 'select_page', 'pages': pages}, {'selected': True}])
        seen = []
        def choose(options):
            seen.extend(options)
            return '20'
        self.assertEqual(conn.connect('facebook', ImmediateStop(), lambda _: True, select_page=choose)['id'], '20')
        self.assertEqual(seen, pages)
        for selection in [None, '99']:
            conn, _ = self.connection([{'status': 'select_page', 'pages': pages}])
            with self.assertRaises(RuntimeError):
                conn.connect('facebook', ImmediateStop(), lambda _: True, select_page=lambda _: selection)

    def test_no_page_message_and_untrusted_login_rejected(self):
        conn, _ = self.connection([{'status': 'failed', 'reason': 'no_pages'}])
        with self.assertRaisesRegex(RuntimeError, 'Nenhuma Página'):
            conn.connect('facebook', ImmediateStop(), lambda _: True)
        for changes in [{'client_id': '999'}, {'redirect_uri': 'https://other.test'}, {'scope': 'email'}]:
            conn, _ = self.connection(url='https://www.facebook.com/v26.0/dialog/oauth?' + urlencode({**self.params, **changes}))
            with self.assertRaises(RuntimeError):
                conn.connect('facebook', ImmediateStop(), lambda _: self.fail('Untrusted URL opened'))

    def test_facebook_config_and_legacy_instagram_distribution(self):
        registry = SocialAccounts(self.root, self.root)
        self.assertIsInstance(registry.connector('facebook'), FacebookConnections)
        self.assertIn('facebook', LOGIN_PROVIDERS)
        config = {**self.config, 'facebook_config_id': '777'}
        (self.root / 'social-desktop.json').write_text(json.dumps(config))
        params = {k: v for k, v in self.params.items() if k != 'scope'}
        params.update(config_id='777', override_default_response_type='true')
        conn, _ = self.connection(url='https://www.facebook.com/v26.0/dialog/oauth?' + urlencode(params))
        self.assertEqual(conn.connect('facebook', ImmediateStop(), lambda _: True)['id'], '20')
        (self.root / 'social-desktop.json').write_text(json.dumps({'auth_server': config['auth_server'], 'instagram_client_id': '123'}))
        self.assertFalse(FacebookConnections(self.root, self.root).client)
        self.assertTrue(InstagramConnections(self.root, self.root).client)


if __name__ == '__main__':
    unittest.main()
