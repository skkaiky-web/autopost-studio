"""Account availability reflects implemented connectors and bundled registration."""
from native_oauth import NativeConnections
from social_oauth import XConnections
from hosted_oauth import InstagramConnections, FacebookConnections
from tiktok_oauth import TikTokConnections

LOGIN_PROVIDERS = ('youtube', 'twitter', 'instagram', 'facebook', 'tiktok')
PUBLISH_PROVIDERS = ('youtube', 'twitter', 'instagram', 'facebook', 'tiktok')

NETWORKS = {
    'youtube': ('YouTube', 'Entre com sua conta Google e escolha o canal.'),
    'instagram': ('Instagram', 'Publicação disponível para contas de Criador ou Empresa. O login direto do Instagram não exige Página do Facebook.'),
    'facebook': ('Facebook', 'Entre com seu perfil e autorize uma Página que você administra. A API não publica no perfil pessoal.'),
    'tiktok': ('TikTok', 'A publicação depende da aprovação do aplicativo pelo TikTok e da revisão das opções de cada vídeo.'),
    'linkedin': ('LinkedIn', 'A publicação no perfil depende da liberação do produto de compartilhamento para o aplicativo.'),
    'twitter': ('X / Twitter', 'Entre com sua conta X e autorize. O aplicativo precisa ter acesso à API de publicação de vídeos.'),
    'threads': ('Threads', 'Entre com sua conta Threads. O aplicativo precisa estar cadastrado e autorizado na Meta.'),
}


class SocialAccounts:
    def __init__(self, folder, distribution):
        self.connectors, self.errors = {}, {}
        for provider, factory in [('youtube', NativeConnections), ('twitter', XConnections), ('instagram', InstagramConnections), ('facebook', FacebookConnections), ('tiktok', TikTokConnections)]:
            try:
                self.connectors[provider] = factory(folder, distribution)
            except (RuntimeError, ValueError, OSError) as exc:
                self.errors[provider] = str(exc)

    def connector(self, provider):
        if provider in self.errors:
            raise RuntimeError(self.errors[provider])
        if provider not in self.connectors:
            raise RuntimeError('A integração de ' + NETWORKS[provider][0] + ' ainda está em preparação. O login será por autorização no navegador, sem guardar sua senha.')
        return self.connectors[provider]

    def accounts(self):
        result = {}
        for provider, connection in self.connectors.items():
            try:
                result.update(connection.accounts())
            except (RuntimeError, ValueError, OSError):
                self.errors[provider] = 'Reconexão necessária; não foi possível abrir a autorização salva.'
        return result

    def state(self, provider, accounts):
        if provider in self.errors:
            return 'Configuração precisa de atenção'
        if provider in accounts:
            if provider not in PUBLISH_PROVIDERS:
                return accounts[provider]['name'] + ' • Conectado; publicação em preparação'
            return accounts[provider]['name']
        if provider not in self.connectors:
            return 'Integração em preparação'
        if not self.connectors[provider].client:
            return 'Aguardando ativação do aplicativo'
        return 'Não conectado' if provider in PUBLISH_PROVIDERS else 'Login disponível para testes • Publicação em preparação'
