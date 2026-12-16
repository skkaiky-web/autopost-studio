"""Public YouTube chart metadata. This is not a cross-platform virality ranking."""
from datetime import datetime, timezone
import re
import requests
import json
import csv
from pathlib import Path
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

CATEGORIES = {'Seleção do YouTube': '0', 'Música': '10', 'Games': '20', 'Filmes': '1'}

SOURCES = ['Critérios gerais', 'Google Trends (RSS)', 'YouTube público (API)', 'Google Trends + YouTube']


def imported_references(path):
    """Explicit user observations, never described as an automatic platform ranking."""
    file = Path(path)
    if file.stat().st_size > 500_000:
        raise ValueError('Referências: o CSV deve ter até 500 KB.')
    items, sources, stale = [], [], 0
    today = datetime.now(timezone.utc).date()
    with file.open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        if not {'title', 'url', 'observed_at', 'genre', 'editing_notes'} <= set(reader.fieldnames or []):
            raise ValueError('Use o modelo CSV de referências fornecido na aba Tendências.')
        for row in reader:
            if len(items) >= 50:
                raise ValueError('Use no máximo 50 referências atuais por arquivo.')
            url = (row.get('url') or '').strip()
            parsed = urlparse(url)
            host = parsed.hostname or ''
            if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port or not any(
                    host == domain or host.endswith('.' + domain) for domain in ('tiktok.com', 'instagram.com')):
                raise ValueError('Referência inválida: use um link HTTPS do TikTok ou Instagram.')
            try:
                date = datetime.fromisoformat(row['observed_at'].strip()).date()
            except (ValueError, TypeError):
                raise ValueError('Informe a data da observação no formato AAAA-MM-DD.') from None
            if date > today:
                raise ValueError('A data da observação não pode estar no futuro.')
            if (today-date).days > 30:
                stale += 1
                continue
            title = (row.get('title') or '').strip()[:200]
            if not title:
                raise ValueError('Cada referência precisa de um título.')
            item = {'title': title, 'url': url[:1500], 'published_at': date.isoformat(),
                    'genre': (row.get('genre') or '')[:100], 'editing_notes': (row.get('editing_notes') or '')[:600]}
            items.append(item)
            sources.append({'title': title, 'uri': item['url']})
    return {'mode': 'TikTok / Instagram • referências importadas pelo usuário', 'items': items, 'sources': sources,
            'checked_at': datetime.now(timezone.utc).isoformat(),
            'limitations': 'Observações manuais do usuário, sem confirmação automática de popularidade. '
                          'Data = observação, não publicação. Nenhum link foi acessado nem vídeo baixado. '
                          f'{stale} referência(s) com mais de 30 dias excluída(s).'}


class AccountYouTube:
    """Read-only metadata calls using the channel's existing authorization."""
    authenticated = True

    def __init__(self, connections):
        self.connections = connections

    def get(self, url, **kwargs):
        parsed = urlparse(url)
        if parsed.scheme != 'https' or parsed.netloc != 'www.googleapis.com' or not parsed.path.startswith('/youtube/v3/'):
            raise ValueError('Destino inválido para a autorização YouTube.')
        account = self.connections.accounts().get('youtube')
        if not account:
            raise ValueError('Conecte o YouTube em Contas e conexão.')
        token = self.connections.access('youtube', account['id'])
        headers = dict(kwargs.pop('headers', {}))
        headers['Authorization'] = 'Bearer ' + token
        return requests.get(url, headers=headers, allow_redirects=False, **kwargs)


def google_trends(region='BR', http=requests):
    if not re.fullmatch('[A-Z]{2}', region):
        raise ValueError('Use o código do país com duas letras, por exemplo BR.')
    url = 'https://trends.google.com/trending/rss?geo=' + region
    r = http.get(url, timeout=(10, 25))
    r.raise_for_status()
    content = r.content
    if len(content) > 2_000_000 or b'<!DOCTYPE' in content.upper() or b'<!ENTITY' in content.upper():
        raise ValueError('Feed RSS inválido ou grande demais.')
    root = ET.fromstring(content)
    ns = {'ht': 'https://trends.google.com/trending/rss'}
    rows = []
    for item in root.findall('./channel/item')[:100]:
        title = (item.findtext('title') or '').strip()[:300]
        if not title:
            continue
        articles = []
        for news in item.findall('ht:news_item', ns)[:3]:
            uri = news.findtext('ht:news_item_url', namespaces=ns) or ''
            if urlparse(uri).scheme == 'https':
                articles.append({'title': news.findtext('ht:news_item_title', namespaces=ns) or title, 'uri': uri})
        rows.append({'title': title, 'published_at': item.findtext('pubDate'),
                     'traffic_label': item.findtext('ht:approx_traffic', namespaces=ns), 'articles': articles})
    if not rows:
        raise ValueError('O feed não retornou assuntos para esse país.')
    return {'mode': 'Google Trends RSS', 'region': region, 'items': rows,
            'checked_at': datetime.now(timezone.utc).isoformat(),
            'sources': [{'title': 'Google Trends • ' + region, 'uri': url}],
            'limitations': 'Aumento de interesse em buscas; não mede vídeos, retenção ou estilo de edição. '
                          'A data de publicação de cada item deve ser considerada; não é um ranking completo das redes.'}


def youtube_search(key, query, region='BR', http=requests):
    if (not key and not getattr(http, 'authenticated', False)) or not query.strip():
        raise ValueError('Informe a chave YouTube e o tema da pesquisa.')
    from datetime import timedelta
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat().replace('+00:00', 'Z')
    headers = {'X-Goog-Api-Key': key} if key else {}
    r = http.get('https://www.googleapis.com/youtube/v3/search', headers=headers, params={
        'part': 'snippet', 'type': 'video', 'q': query[:150], 'regionCode': region,
        'publishedAfter': since, 'order': 'viewCount', 'maxResults': 20}, timeout=(10, 30))
    r.raise_for_status()
    ids = [x.get('id', {}).get('videoId', '') for x in r.json().get('items', [])]
    ids = [i for i in ids if re.fullmatch(r'[A-Za-z0-9_-]{11}', i)]
    videos = []
    if ids:
        r = http.get('https://www.googleapis.com/youtube/v3/videos', headers=headers, params={
            'part': 'snippet,statistics,contentDetails', 'id': ','.join(ids)}, timeout=(10, 30))
        r.raise_for_status()
        for item in r.json().get('items', []):
            if item.get('id') not in ids:
                continue
            videos.append({'title': item['snippet']['title'], 'published_at': item['snippet'].get('publishedAt'),
                           'views': item.get('statistics', {}).get('viewCount'),
                           'url': 'https://www.youtube.com/watch?v=' + item['id']})
    return {'mode': 'YouTube • pesquisa últimos 7 dias', 'query': query, 'region': region,
            'checked_at': datetime.now(timezone.utc).isoformat(), 'videos': videos,
            'sources': [{'title': v['title'], 'uri': v['url']} for v in videos],
            'limitations': 'Resultados de pesquisa, não ranking completo. Visualizações acumuladas não indicam '
                          'crescimento nem comprovam estilo de edição. Nenhum vídeo foi baixado.'}


def collect_trends(config, report=lambda _: None):
    source = config.get('trend_source', 'Critérios gerais')
    base = {'mode': source, 'sources': [], 'feeds': [], 'warnings': [],
            'summary': 'Preservar contexto e gênero. Assuntos populares não comprovam técnicas de edição. '
                       'Ignorar assuntos irrelevantes para o original. Não inventar métricas ou prometer viralização.'}
    if config.get('trend_references'):
        try:
            feed = imported_references(config['trend_references'])
            base['feeds'].append(feed)
            base['sources'].extend(feed['sources'])
        except (OSError, ValueError, csv.Error) as exc:
            base['warnings'].append('Referências importadas não usadas: ' + str(exc))
    if source == 'Critérios gerais':
        return base
    region = config.get('region', 'BR').upper()
    if not re.fullmatch('[A-Z]{2}', region):
        raise ValueError('Use o código do país com duas letras.')
    if source not in SOURCES:
        base['warnings'].append('Fonte antiga não disponível; usando critérios gerais.')
        return base
    collectors = []
    if 'Google Trends' in source:
        collectors.append(('Google Trends', lambda: google_trends(region)))
    if 'YouTube' in source:
        query = config.get('trend_query', '').strip()
        http = config.get('youtube_http', requests)
        collectors.append(('YouTube', lambda: youtube_search(config.get('youtube_key', ''), query, region, http)
                           if query else youtube_chart(config.get('youtube_key', ''), region, config.get('category', '0'), http)))
    for name, collect in collectors:
        report('Consultando tendências • ' + name + '…')
        try:
            feed = collect()
            base['feeds'].append(feed)
            base['sources'].extend(feed['sources'])
        except (requests.RequestException, ValueError, RuntimeError, ET.ParseError):
            # Never persist provider error bodies: they can contain credential-bearing URLs.
            base['warnings'].append(name + ' indisponível ou sem configuração. Essa fonte não foi usada.')
            report(name + ' indisponível • continuando com as outras fontes.')
    if not base['feeds']:
        base['mode'] = 'Critérios gerais • fontes online indisponíveis'
    return base


def youtube_chart(key, region='BR', category='0', http=requests):
    if not key.strip() and not getattr(http, 'authenticated', False):
        raise ValueError('Informe uma chave da YouTube Data API para consultar os dados públicos.')
    if not re.fullmatch('[A-Z]{2}', region):
        raise ValueError('Use o código do país com duas letras, por exemplo BR ou PT.')
    response = http.get('https://www.googleapis.com/youtube/v3/videos',
                        headers={'X-Goog-Api-Key': key} if key else {}, params={'part': 'snippet,statistics,contentDetails',
                        'chart': 'mostPopular', 'regionCode': region, 'videoCategoryId': category, 'maxResults': 30}, timeout=(15, 45))
    response.raise_for_status()
    items = response.json().get('items', [])
    if not items:
        raise ValueError('O YouTube não retornou um ranking para essa região/categoria. Escolha outra combinação.')
    videos = []
    for item in items:
        identifier = item.get('id', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}', identifier):
            continue
        snippet, stats = item.get('snippet', {}), item.get('statistics', {})
        videos.append({'title': snippet.get('title', ''), 'category_id': snippet.get('categoryId'),
                       'published_at': snippet.get('publishedAt'), 'channel': snippet.get('channelTitle'),
                       'duration_iso8601': item.get('contentDetails', {}).get('duration'),
                       'views': stats.get('viewCount'), 'likes': stats.get('likeCount'),
                       'url': 'https://www.youtube.com/watch?v=' + identifier})
    if not videos:
        raise ValueError('O ranking não contém vídeos válidos.')
    return {'mode': 'YouTube Data API · mostPopular', 'checked_at': datetime.now(timezone.utc).isoformat(),
            'region': region, 'category': category, 'videos': videos,
            'sources': [{'title': v['title'], 'uri': v['url']} for v in videos],
            'limitations': 'Ranking do YouTube de música, filmes e games; não representa todos os nichos, Shorts, TikTok ou Instagram. Métricas são acumuladas, não velocidade de crescimento. Metadados não demonstram estilo de edição nem causalidade. Ignore exemplos incompatíveis com o gênero do original. Nenhum vídeo de terceiros foi baixado ou analisado visualmente.'}
