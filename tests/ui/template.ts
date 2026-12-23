import { execFile } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { promisify } from 'node:util';
import { python } from './python';

// Every journey starts its own instance on its own database. Running the whole migration history
// for each took most of a journey's time (#1008), so the first launches publish a migrated,
// unseeded database under this run's key and later ones copy it (scripts/ui_instance.py). The key
// is random, so no run ever reuses another's template. Workers inherit the environment set here.
export default async function shareMigratedTemplate() {
  const key = randomBytes(16).toString('hex');
  process.env.UI_TEMPLATE_KEY = key;
  return async () => {
    await promisify(execFile)(python, ['-c', 'import sys; from scripts import ui_instance; ui_instance.template_path(sys.argv[1]).unlink(missing_ok=True)', key], { windowsHide: true });
  };
}
