"""Durable fan-out: one publication per content, account and platform."""
import json
from pathlib import Path
import re
import uuid

from core import published, PLATFORMS
from vault import Vault


def queue_profile(accounts):
    # Keep the pre-existing YouTube queue identity for single-network jobs.
    if set(accounts) == {'youtube'}:
        return 'direct:youtube:' + accounts['youtube']['id']
    return 'direct:multi:' + json.dumps({p: a['id'] for p, a in accounts.items()}, sort_keys=True, separators=(',', ':'))


class MultiProvider:
    def __init__(self, folder, providers, store=None):
        self.folder = Path(folder)
        self.providers = providers
        self.store = store

    def journal(self, job_id):
        if not re.fullmatch(r'[a-f0-9-]{36}', job_id):
            raise ValueError('Identificador de pedido inválido')
        return Vault(self.folder / 'multi-uploads' / (job_id + '.bin'))

    def resume_priority(self, job):
        # Consult local journals only. A Reel already being processed may hold
        # the account's sole temporary-media slot, even if another network waits.
        entry = self.journal(job['id']).read().get('entries', {}).get('instagram')
        provider = self.providers.get('instagram')
        if entry and provider and entry['account_id'] == provider.account_id:
            record = provider.journal(entry['job']['id']).read()
            if record.get('stage') in ('processing', 'posting', 'verifying'):
                return 0
        return 1 if job['state'] == 'submitted' else 2

    def validate_pending(self, config):
        if not self.store or 'instagram' not in self.providers:
            return
        rows = self.store.db.execute("SELECT * FROM jobs WHERE state='submitted' ORDER BY updated,id")
        for row in rows:
            job = dict(row)
            if self.resume_priority(job) != 0:
                continue
            if (job['profile'] != config['profile'] or
                    set(json.loads(job['platforms'])) != set(config['platforms']) or
                    Path(job['source']).resolve().parent != Path(config['source']).resolve()):
                labels = {v:k for k,v in PLATFORMS.items()}
                destinations = ', '.join(labels.get(p,p) for p in json.loads(job['platforms']))
                raise RuntimeError('Existe um Reel pendente de outra configuração: ' + Path(job['source']).name +
                    '. Retome com as contas e a pasta originais e os destinos: ' + destinations +
                    '. Consulte o Histórico. Nenhum envio novo foi iniciado; não é necessário reconectar.')

    def submit(self, job):
        platforms = json.loads(job['platforms'])
        if not platforms or set(platforms) != set(self.providers):
            raise ValueError('Os destinos do pedido não correspondem às conexões selecionadas.')
        vault = self.journal(job['id'])
        if vault.read():
            raise RuntimeError('Pedido já registrado; consulte o mesmo envio.')
        entries = {}
        for platform in sorted(platforms):
            provider = self.providers[platform]
            identity = json.dumps([platform, provider.account_id, job['fingerprint']], separators=(',', ':'))
            child = dict(job, id=str(uuid.uuid5(uuid.NAMESPACE_URL, 'autopost:' + identity)), platforms=json.dumps([platform]))
            ledger = Vault(self.folder / 'publication-identities' / (child['id'] + '.bin'))
            prior = ledger.read()
            if prior:
                entries[platform] = prior
                continue
            entry = {'account_id': provider.account_id, 'job': child, 'allow_prepare': True}
            # Adopt prior YouTube-only work, including lost responses, instead of duplicating it.
            if platform == 'youtube' and self.store:
                row = self.store.db.execute('SELECT * FROM jobs WHERE fingerprint=? AND profile=? AND platforms=? AND id!=? ORDER BY updated DESC LIMIT 1',
                    (job['fingerprint'], 'direct:youtube:' + provider.account_id, '["youtube"]', job['id'])).fetchone()
                old = dict(row) if row else None
                if old and old['id'] != job['id']:
                    entry.update(job=old, allow_prepare=old['state'] == 'prepared')
                    result = json.loads(old['response'])
                    if old['state'] in ('confirmed', 'archived') and published(result, ['youtube']):
                        entry['result'] = result
                    prior_parent = self.journal(old['id']).read()
                    if prior_parent:
                        entry = prior_parent['entries']['youtube']
            ledger.write(entry)
            entries[platform] = entry
        vault.write({'entries': entries})
        return {'status': 'processing', 'results': []}

    def status(self, job_id):
        vault = self.journal(job_id)
        record = vault.read()
        if not record and self.store:
            row = self.store.db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            old = dict(row) if row else None
            if old and json.loads(old['extras']).get('publishing_protocol') == 'multi-v1':
                # submit is a local-only transaction; recover an interrupted parent preparation.
                self.submit(old)
                record = vault.read()
            elif old and json.loads(old['platforms']) == ['youtube'] and set(self.providers) == {'youtube'}:
                return self.providers['youtube'].status(job_id)
        if not record:
            return {'status': 'failed', 'results': [], 'detail': 'Pedido sem registro local. Nenhum reenvio automático foi realizado.'}
        entries = record['entries']
        if set(entries) != set(self.providers) or any(entries[p]['account_id'] != self.providers[p].account_id for p in entries):
            raise RuntimeError('Restaure as contas e os destinos originais deste pedido para continuar.')
        for platform, entry in entries.items():
            if entry.get('result', {}).get('status') in ('completed', 'failed'):
                continue
            provider = self.providers[platform]
            child = entry['job']
            if not provider.journal(child['id']).read():
                if not entry['allow_prepare']:
                    entry['result'] = {'status': 'failed', 'results': [{'platform': platform, 'success': False,
                        'detail': 'Pedido anterior sem comprovante local. Revise a rede; não será feito um reenvio automático.'}]}
                    vault.write(record)
                    continue
                # submit only writes a local journal. A network mutation belongs exclusively to status.
                provider.submit(child)
            entry['result'] = provider.status(child['id'])
            vault.write(record)
        results = []
        terminal = True
        for platform, entry in entries.items():
            result = entry.get('result', {'status': 'processing', 'results': []})
            terminal &= result.get('status') in ('completed', 'failed')
            rows = [r for r in result.get('results', []) if r.get('platform') == platform]
            # A missing, duplicate or contradictory result never authorizes moving the original.
            if len(rows) == 1:
                row = dict(rows[0])
                row['success'] = published(result, [platform])
                results.append(row)
            else:
                results.append({'platform': platform, 'success': False, 'detail': 'Aguardando confirmação válida da rede.'})
        complete = all(published(entries[p].get('result', {}), [p]) for p in entries)
        return {'status': 'completed' if complete else ('failed' if terminal else 'processing'), 'results': results}
