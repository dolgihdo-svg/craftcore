import type { Plugin } from 'vite';
import { readFileSync, existsSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { resolve } from 'node:path';

// Only imported by the public profile. Both the development source layout
// and the eventual approved flat source release use these same reviewed bytes.
export function publicNotices(): Plugin {
  const root = fileURLToPath(new URL('../../../', import.meta.url));
  const prepared = existsSync(resolve(root, 'distribution/manifest.json'));
  const legalRoot = prepared ? resolve(root, 'distribution/public') : root;
  const licenseRoot = resolve(legalRoot, 'third_party/licenses');
  const hash = (data: Buffer) => createHash('sha256').update(data).digest('hex');
  const documents = ['NPM-NOTICES.txt', 'CC-BY-4.0.txt'];
  return {
    name: 'craftcore-public-notices',
    apply: 'build',
    buildStart() {
      const license = readFileSync(resolve(legalRoot, 'LICENSE'));
      const notices = readFileSync(resolve(legalRoot, 'THIRD_PARTY_NOTICES.md'));
      const escape = (value: string) => value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
      this.emitFile({ type: 'asset', fileName: 'LICENSE', source: license });
      this.emitFile({ type: 'asset', fileName: 'THIRD_PARTY_NOTICES.md', source: notices });
      this.emitFile({ type: 'asset', fileName: 'license/index.html', source:
        '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">' +
        '<title>License — About CraftCore Community Edition</title>' +
        '<style>body{font-family:system-ui;margin:2rem;max-width:90ch}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style>' +
        '<nav aria-label="About CraftCore"><a href="../index.html">CraftCore Community Edition</a> · ' +
        '<a href="../third-party/index.html">Third-party notices</a></nav>' +
        '<h1>CraftCore Community License 1.0</h1>' +
        '<p>Русский и английский тексты имеют равную юридическую силу. ' +
        'The Russian and English texts are equally authoritative.</p>' +
        '<p><a href="../LICENSE" download>Download complete bilingual LICENSE</a></p>' +
        '<pre>' + escape(license.toString('utf8')) + '</pre></html>'
      });
      const inventory = JSON.parse(readFileSync(resolve(licenseRoot, 'FRONTEND-NOTICES.json'), 'utf8'));
      const lock = readFileSync(resolve(legalRoot, 'package-lock.json'));
      if (inventory.schema !== 1 || hash(lock) !== inventory.lock_sha256 ||
          JSON.stringify(Object.keys(inventory.documents).sort()) !== JSON.stringify([...documents].sort())) {
        throw new Error('Frontend dependency notices need review: lock or document selection changed.');
      }
      for (const name of documents) {
        const source = readFileSync(resolve(licenseRoot, name));
        if (hash(source) !== inventory.documents[name]) {
          throw new Error(`Frontend notice changed without inventory review: ${name}`);
        }
        this.emitFile({ type: 'asset', fileName: `third-party/${name}`, source });
      }
      this.emitFile({ type: 'asset', fileName: 'third-party/index.html', source:
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>Third-party notices</title>' +
        '<h1>CraftCore frontend third-party notices</h1>' +
        '<p>Third-party materials retain their own licenses and copyright holders.</p>' +
        '<ul>' + documents.map(name => `<li><a href="${name}">${name}</a></li>`).join('') + '</ul>' +
        '<p>This conservative corpus includes build dependencies; inclusion does not assert that every package is in the browser bundle.</p>' +
        '<p><a href="../THIRD_PARTY_NOTICES.md">Source licensing inventory and remaining clearance requirements</a></p></html>'
      });
    },
    transformIndexHtml(html) {
      return html.replace('</body>', '<nav aria-label="About CraftCore"><a href="./license/index.html">About CraftCore → License</a> · <a href="./third-party/index.html">Third-party notices</a></nav>\n</body>');
    },
  };
}
