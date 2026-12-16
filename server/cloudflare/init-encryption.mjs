// Run only for a new deployment with no existing encryption secret/grants.
// The random key is piped directly to Cloudflare; never printed or written to disk.
import {randomBytes} from 'node:crypto';
import {spawnSync} from 'node:child_process';
const cli = new URL('./node_modules/wrangler/bin/wrangler.js', import.meta.url);
const {fileURLToPath} = await import('node:url');
const list = spawnSync(process.execPath, [fileURLToPath(cli), 'secret', 'list', '--format', 'json'], {encoding: 'utf8'});
if (list.status !== 0) { process.stderr.write('Não foi possível conferir os secrets existentes.\n'); process.exit(1); }
let existing;
try { existing = JSON.parse(list.stdout); } catch { process.stderr.write('Lista de secrets inválida; nenhuma chave criada.\n'); process.exit(1); }
if (existing.some(item => item.name === 'ENCRYPTION_KEY')) {
  process.stdout.write('Chave já configurada; preservada.\n');
} else {
  const key = randomBytes(32).toString('base64');
  const result = spawnSync(process.execPath, [fileURLToPath(cli), 'secret', 'put', 'ENCRYPTION_KEY'], {input: key + '\n', encoding: 'utf8'});
  // Print only an outcome, never the tool's output in a secret-bearing call.
  process.stdout.write(result.status === 0 ? 'Chave de criptografia criada na Cloudflare.\n' : 'Falha ao configurar a chave; verifique a implantação.\n');
  process.exitCode = result.status === 0 ? 0 : 1;
}
