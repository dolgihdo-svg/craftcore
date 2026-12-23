# Third-party notices — Community Edition installation scope

**Актуализировано для полного пакета Community 0.1.5, 23 декабря 2026.**
CraftCore Community License 1.0 принята 11 ноября 2026; действуют полные тексты
[LICENSE](LICENSE) и пояснения [LICENSING.md](LICENSING.md). Её политика и условия
этой сверкой не изменены. Сторонние материалы сохраняют собственные лицензии,
copyright и attribution независимо от условий CraftCore.

Сохранён ранее проверенный inventory для Ubuntu 24.04 x86_64 / CPython 3.12.
Проверки артефактов и принятие лицензии не переоткрываются. Их нельзя смешивать
с конкретными remaining third-party obligations, перечисленными в конце.

## Distribution and delivery boundaries

| Delivery | Applicable scope |
|---|---|
| Полный пакет 0.1.5 | Source payload и собственный executor, собранный frontend, bridge node_modules с Codex **0.144.3/Linux x64 binary**, 56 frozen Python artifacts, LICENSE и notices |
| Установка из полного пакета | Раздельные backend/MCP venv создаются из поставленных hash-locked Python inputs; frontend/bridge уже подготовлены builder. Готовые venv не переносятся |
| Browser delivery | Compiled frontend JavaScript/CSS and public `third-party/` notice assets; see frontend section |
| Independently obtained prerequisites | Python/venv/ensurepip, Node/npm, nginx, Git, systemd, bubblewrap, Docker/Compose and locally available `postgres:16` |
| Outside first-release installation | Independently installed optional providers/accounts/models, user projects, Playwright browsers, APK/MSI/EXE toolchains and private platform components |

Source-only архивы прежних этапов не включали dependency implementations;
это историческая граница, а не описание полного пакета 0.1.5. В нём binary
dependency bytes действительно поставляются и проверяются по lock/freeze.
Целостность не заменяет выполнение применимых third-party obligations.
PostgreSQL остаётся внешним локальным образом; используется `--pull never`.
Playwright browsers не поставляются и не устанавливаются. Provider accounts
и сервисные права не включены. Состав системных prerequisites не расширен.

## Included generated Codex source

`apps/server/app/codex_thread_history_schema.json` contains 59 definitions
reachable from `Thread`, with `codexVersion` 0.162.0 and a root selection.
The generating project is [OpenAI Codex, tag rust-v0.162.0](https://github.com/openai/codex/tree/rust-v0.162.0).
`apps/server/app/codex_thread_history_validation.py` documents extraction from
`codex app-server generate-json-schema --experimental`. Its separate validator
implementation is not thereby established to be copied from Codex.

Transformation notice: CraftCore retains the Thread-reachable subset of the
generated protocol definitions, wraps them with version/root metadata and
serializes the result as compact JSON for local validation. This is not the
complete upstream schema or CLI. The file is treated as third-party-derived
material, not exclusively original CraftCore intellectual property.
The schema is required by the retained Codex `thread/read` history validator:
`codex_app_server_protocol.py` calls `validate_thread`, which reads `definitions`
and `root` from this file. Removing the schema would break that validation path.

The earlier static comparison found 58 of 59 definitions equal to the published
[tagged bundle](https://github.com/openai/codex/blob/rust-v0.162.0/codex-rs/app-server-protocol/schema/json/codex_app_server_protocol.v2.schemas.json).
The four additional `Thread` properties are now traced to the same tag's
[Thread source](https://github.com/openai/codex/blob/rust-v0.162.0/codex-rs/app-server-protocol/src/protocol/v2/thread_data.rs):
`canAcceptDirectInput`, `daybreakEnabled`, `environments` and `extra` are marked
experimental there. Their source comments and optional types match the retained
property descriptions and shapes. The same tag's
[exporter](https://github.com/openai/codex/blob/rust-v0.162.0/codex-rs/app-server-protocol/src/export.rs)
filters experimental fields when `experimental_api` is false. This accounts
for their absence from the filtered bundle and supports the documented
`generate-json-schema --experimental` provenance. The fields are not established
to be independently authored CraftCore extensions. This is source-based evidence,
not a newly reproduced generator run or proof of the exact historical CLI build.
No CLI was downloaded, built or executed for this correction.

A prominent top-level `$comment` now travels inside the schema itself. It
identifies the upstream project/license, the subset and metadata transformation,
and this attribution-only correction for Apache-2.0 §4(b). Central notices alone
are not relied on as the modified-file notice. `definitions`, `root` and
`codexVersion` are preserved; the validator does not read `$comment`.
The schema remains third-party-derived material under Apache-2.0, outside the
proprietary restrictions of the adopted CraftCore license. Исторический запуск
генератора не воспроизводился; это ограничение воспроизводимости, а не новое
нарушение и не основание повторно исследовать уже объяснённые поля схемы.

Upstream licensing: [Apache-2.0](https://github.com/openai/codex/blob/rust-v0.162.0/LICENSE).
The [upstream NOTICE](https://github.com/openai/codex/blob/rust-v0.162.0/NOTICE)
identifies OpenAI Codex and Copyright 2025 OpenAI. Copies are supplied in
[Apache-2.0.txt](third_party/licenses/Apache-2.0.txt) and
[Codex-NOTICE.txt](third_party/licenses/Codex-NOTICE.txt).
The upstream NOTICE is preserved in full, including its Ratatui attribution;
this does not assert that Ratatui code is present in this schema. Принятые
schema provenance/modification notices сохранены; NOTICE схемы 0.162.0 не
подменяет отдельную атрибуцию бинарного Codex 0.144.3.

## Python backend and MCP dependencies

The two CPython 3.12 dependency selections remain separate: 31 backend packages
and 29 MCP packages. Direct pins are retained. Applicable transitive requirements
and activated extras were evaluated against installed distribution metadata for
Linux x86_64; затем original archives прошли отдельную проверку freeze.
The complete selected versions and available original license documents appear in
[PYTHON-NOTICES.txt](third_party/licenses/PYTHON-NOTICES.txt). Exact original
archive/hash and static build-input verification are complete as described below;
реальные сборки/установка подтверждены development acceptance. Практическая
приёмка конкретного production-пакета остаётся отдельной стадией.

HTTPX 0.28.1 and HTTPCore 1.0.9 are BSD-3-Clause, not MIT. Included notices cover
MIT, ISC, BSD, Apache, PSF and other package-specific terms without replacing
the original copyright holders. Backend asyncssh is excluded from the public
input graph; its presence in a private environment does not add it to this release.

Certifi 2026.7.22's package notice covers its modified Mozilla certificate bundle
under MPL-2.0 and retains the upstream source reference. Its exact original
notice is in PYTHON-NOTICES.txt; the full [MPL-2.0 text](third_party/licenses/MPL-2.0.txt)
is supplied. The certifi package and its source references are distinct from
CraftCore's own code. Preserve the applicable source-form availability obligations
when distributing covered executable forms; this package creates no private
source offer and does not declare those obligations already discharged.

### LGPL and native libraries

Psycopg 3.2.3 and its binary package declare LGPLv3. The accompanying
[LGPL-3.0](third_party/licenses/LGPL-3.0.txt) text was obtained from the exact
psycopg tag; the incorporated [GPL-3.0](third_party/licenses/GPL-3.0.txt) text
is also supplied. Their inclusion does not license CraftCore itself under GPL.
Respect the library's own modification and redistribution rights, including
applicable replacement/relinking and debugging rights. Redistribution of
covered binaries may require corresponding source and other materials under
the applicable terms; a project-homepage link alone is not a source offer.
Полный пакет 0.1.5 включает psycopg-binary wheel. Эта поставка не создаёт сама
по себе нового source offer; проверка SHA-256 не доказывает исполнения source/
replacement/relinking требований. Конкретный остаток указан в таблице ниже.

[NATIVE-NOTICES.txt](third_party/licenses/NATIVE-NOTICES.txt) records the exact
local SHA-256 identities of 14 bundled libraries in psycopg-binary 3.2.3.
Этот inventory фиксирует native identities; identity original wheel отдельно
проверена artifact freeze. Полноту upstream copyrights/versions он не доказывает.
Their exact native notices and
any applicable source/relinking materials remain unresolved. Do not reuse
licenses from unrelated system-library versions to imply coverage.
Cryptography, bcrypt, cffi, uvloop and native/Rust extensions also require exact
wheel embedded-component review beyond their collected package-level texts.

[PLAYWRIGHT-NOTICES.txt](third_party/licenses/PLAYWRIGHT-NOTICES.txt) preserves
all seven available driver license/NOTICE documents from Playwright 1.62.0,
including the embedded Node.js license, ThirdPartyNotices and bundled library
license files. This does not include or authorize distribution of browsers.

### Python artifact freeze

The separate selections retain 31 backend and 29 MCP packages plus the pinned
setuptools 84.2.1 build tool. All 56 unique original artifacts (55 wheels and
PyAES 1.6.1 sdist) have been verified against official PyPI SHA-256 metadata.
Original wheel METADATA/RECORD and target tags, sdist metadata and applicable
runtime closure were checked statically without executing package code.
Version selection is therefore no longer based solely on installed metadata.

[PYTHON-BUILD-NOTICES.txt](third_party/licenses/PYTHON-BUILD-NOTICES.txt)
preserves setuptools and vendored build-component notices. All 87 available
license/NOTICE files found in the selected archives match bytes already in the
Python, build or Playwright corpora; no upstream legal text was changed.
Exact native/source/relinking obligations described above remain unresolved.

Locks use exact artifact URLs and hashes, no index lookup, no dynamic dependency
resolution, no source-wheel cache and no build isolation. PyAES and local MCP
use fixed setuptools. Static build-input checks complete artifact readiness;
в исторической freeze-проверке downloaded code/build backend не исполнялся.
Позднейшая development acceptance подтвердила реальные build/Install/maintenance;
freeze readiness и эти результаты не объявляются licensing clearance.

## Frontend npm inventory

The public lockfile has 192 external entries: the established target inspection
covers 145 entries; 47 non-target platform variants are outside the Ubuntu x86_64
installation scope. Their absence is not an unresolved target-package audit.
Inventory основан на прежней целевой проверке. Builder дополнительно использует
npm lock integrity при сборке; для поставленного bridge final verifier сверяет
каждый member с точным upstream archive. Это не переименовывает metadata audit
в общий legal clearance.

[NPM-NOTICES.txt](third_party/licenses/NPM-NOTICES.txt) preserves the existing
146 original frontend documents unchanged, including React/xterm copyrights,
Vite's bundled licenses, TypeScript ThirdPartyNoticeText and nested Tailwind
notices. Original upstream contacts and copyright statements are retained.
Four package-specific files were absent in the established collection:
`@esbuild/linux-x64`, `@rollup/rollup-linux-x64-gnu`,
`@rollup/rollup-linux-x64-musl` and `dlv`. Their metadata declares MIT; this does
not invent missing copyright text or prove parent notices are sufficient.
The musl Rollup package does not run on the Ubuntu glibc target, but its
established local evidence is retained. Exact applicable artifact/parent-notice
coverage for the remaining cases requires independent clearance.

The official public Vite build emits `third-party/index.html`,
`third-party/NPM-NOTICES.txt` and `third-party/CC-BY-4.0.txt`, with an entry-page
link. The same nginx static root serves these assets. The build fails when the
public lock or notice bytes diverge from FRONTEND-NOTICES.json. This deliberately
conservative corpus retains build as well as runtime notices; it does not assert
that every build package is embedded in the browser bundle. Updating a snapshot
hash without checking dependency notice consequences is insufficient.

`caniuse-lite@1.0.30001799` declares CC-BY-4.0. Its package metadata identifies
Ben Briggs and the browserslist/caniuse-lite project. Its original
[license text](third_party/licenses/CC-BY-4.0.txt) is retained, also in the npm
corpus. If distributing its data or adaptations, preserve required attribution,
source/license references and change identification. Build-time use alone does
not establish that its database is embedded in every generated CSS file.

In the table, "local" means matching local metadata was inspected, not archive
integrity clearance. Non-target entries remain in the original lock and internal
inventory but are omitted below. A dev flag does not prove absence from outputs.

| Lockfile package path | Version | License evidence | Use / inspection |
|---|---|---|---|
| `node_modules/@alloc/quick-lru` | 5.2.0 | MIT | build/dev; local |
| `node_modules/@babel/code-frame` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/compat-data` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/core` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/generator` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/helper-compilation-targets` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/helper-globals` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/helper-module-imports` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/helper-module-transforms` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/helper-plugin-utils` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/helper-string-parser` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/helper-validator-identifier` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/helper-validator-option` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/helpers` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/parser` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/plugin-transform-react-jsx-self` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/plugin-transform-react-jsx-source` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/template` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/traverse` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@babel/types` | 7.29.7 | MIT | build/dev; local |
| `node_modules/@esbuild/linux-x64` | 0.24.0 | MIT | build/dev; local |
| `node_modules/@jridgewell/gen-mapping` | 0.3.13 | MIT | build/dev; local |
| `node_modules/@jridgewell/remapping` | 2.3.5 | MIT | build/dev; local |
| `node_modules/@jridgewell/resolve-uri` | 3.1.2 | MIT | build/dev; local |
| `node_modules/@jridgewell/source-map` | 0.3.11 | MIT | build/dev; local |
| `node_modules/@jridgewell/sourcemap-codec` | 1.5.5 | MIT | build/dev; local |
| `node_modules/@jridgewell/trace-mapping` | 0.3.31 | MIT | build/dev; local |
| `node_modules/@nodelib/fs.scandir` | 2.1.5 | MIT | build/dev; local |
| `node_modules/@nodelib/fs.stat` | 2.0.5 | MIT | build/dev; local |
| `node_modules/@nodelib/fs.walk` | 1.2.8 | MIT | build/dev; local |
| `node_modules/@rollup/rollup-linux-x64-gnu` | 4.62.2 | MIT | build/dev; local |
| `node_modules/@rollup/rollup-linux-x64-musl` | 4.62.2 | MIT | build/dev; local |
| `node_modules/@types/babel__core` | 7.20.5 | MIT | build/dev; local |
| `node_modules/@types/babel__generator` | 7.27.0 | MIT | build/dev; local |
| `node_modules/@types/babel__template` | 7.4.4 | MIT | build/dev; local |
| `node_modules/@types/babel__traverse` | 7.28.0 | MIT | build/dev; local |
| `node_modules/@types/estree` | 1.0.9 | MIT | build/dev; local |
| `node_modules/@types/prop-types` | 15.7.15 | MIT | build/dev; local |
| `node_modules/@types/react` | 18.3.18 | MIT | build/dev; local |
| `node_modules/@types/react-dom` | 18.3.5 | MIT | build/dev; local |
| `node_modules/@vitejs/plugin-react` | 4.3.4 | MIT | build/dev; local |
| `node_modules/@xterm/addon-fit` | 0.11.0 | MIT | runtime; local |
| `node_modules/@xterm/xterm` | 6.1.0-beta.302 | MIT | runtime; local |
| `node_modules/acorn` | 8.17.0 | MIT | build/dev; local |
| `node_modules/any-promise` | 1.3.0 | MIT | build/dev; local |
| `node_modules/anymatch` | 3.1.3 | ISC | build/dev; local |
| `node_modules/arg` | 5.0.2 | MIT | build/dev; local |
| `node_modules/autoprefixer` | 10.4.20 | MIT | build/dev; local |
| `node_modules/baseline-browser-mapping` | 2.10.40 | Apache-2.0 | build/dev; local |
| `node_modules/binary-extensions` | 2.3.0 | MIT | build/dev; local |
| `node_modules/braces` | 3.0.3 | MIT | build/dev; local |
| `node_modules/browserslist` | 4.28.4 | MIT | build/dev; local |
| `node_modules/buffer-from` | 1.1.2 | MIT | build/dev; local |
| `node_modules/camelcase-css` | 2.0.1 | MIT | build/dev; local |
| `node_modules/caniuse-lite` | 1.0.30001799 | CC-BY-4.0 | build/dev; local |
| `node_modules/chokidar` | 3.6.0 | MIT | build/dev; local |
| `node_modules/chokidar/node_modules/glob-parent` | 5.1.2 | ISC | build/dev; local |
| `node_modules/commander` | 4.1.1 | MIT | build/dev; local |
| `node_modules/convert-source-map` | 2.0.0 | MIT | build/dev; local |
| `node_modules/cssesc` | 3.0.0 | MIT | build/dev; local |
| `node_modules/csstype` | 3.2.3 | MIT | build/dev; local |
| `node_modules/debug` | 4.4.3 | MIT | build/dev; local |
| `node_modules/didyoumean` | 1.2.2 | Apache-2.0 | build/dev; local |
| `node_modules/dlv` | 1.1.3 | MIT | build/dev; local |
| `node_modules/electron-to-chromium` | 1.5.380 | ISC | build/dev; local |
| `node_modules/es-errors` | 1.3.0 | MIT | build/dev; local |
| `node_modules/esbuild` | 0.24.0 | MIT | build/dev; local |
| `node_modules/escalade` | 3.2.0 | MIT | build/dev; local |
| `node_modules/fast-glob` | 3.3.3 | MIT | build/dev; local |
| `node_modules/fast-glob/node_modules/glob-parent` | 5.1.2 | ISC | build/dev; local |
| `node_modules/fastq` | 1.20.1 | ISC | build/dev; local |
| `node_modules/fill-range` | 7.1.1 | MIT | build/dev; local |
| `node_modules/fraction.js` | 4.3.7 | MIT | build/dev; local |
| `node_modules/function-bind` | 1.1.2 | MIT | build/dev; local |
| `node_modules/gensync` | 1.0.0-beta.2 | MIT | build/dev; local |
| `node_modules/glob-parent` | 6.0.2 | ISC | build/dev; local |
| `node_modules/hasown` | 2.0.4 | MIT | build/dev; local |
| `node_modules/is-binary-path` | 2.1.0 | MIT | build/dev; local |
| `node_modules/is-core-module` | 2.16.2 | MIT | build/dev; local |
| `node_modules/is-extglob` | 2.1.1 | MIT | build/dev; local |
| `node_modules/is-glob` | 4.0.3 | MIT | build/dev; local |
| `node_modules/is-number` | 7.0.0 | MIT | build/dev; local |
| `node_modules/jiti` | 1.21.7 | MIT | build/dev; local |
| `node_modules/js-tokens` | 4.0.0 | MIT | runtime; local |
| `node_modules/jsesc` | 3.1.0 | MIT | build/dev; local |
| `node_modules/json5` | 2.2.3 | MIT | build/dev; local |
| `node_modules/lilconfig` | 3.1.3 | MIT | build/dev; local |
| `node_modules/lines-and-columns` | 1.2.4 | MIT | build/dev; local |
| `node_modules/loose-envify` | 1.4.0 | MIT | runtime; local |
| `node_modules/lru-cache` | 5.1.1 | ISC | build/dev; local |
| `node_modules/merge2` | 1.4.1 | MIT | build/dev; local |
| `node_modules/micromatch` | 4.0.8 | MIT | build/dev; local |
| `node_modules/ms` | 2.1.3 | MIT | build/dev; local |
| `node_modules/mz` | 2.7.0 | MIT | build/dev; local |
| `node_modules/nanoid` | 3.3.15 | MIT | build/dev; local |
| `node_modules/node-releases` | 2.0.50 | MIT | build/dev; local |
| `node_modules/normalize-path` | 3.0.0 | MIT | build/dev; local |
| `node_modules/normalize-range` | 0.1.2 | MIT | build/dev; local |
| `node_modules/object-assign` | 4.1.1 | MIT | build/dev; local |
| `node_modules/object-hash` | 3.0.0 | MIT | build/dev; local |
| `node_modules/path-parse` | 1.0.7 | MIT | build/dev; local |
| `node_modules/picocolors` | 1.1.1 | ISC | build/dev; local |
| `node_modules/picomatch` | 2.3.2 | MIT | build/dev; local |
| `node_modules/pify` | 2.3.0 | MIT | build/dev; local |
| `node_modules/pirates` | 4.0.7 | MIT | build/dev; local |
| `node_modules/postcss` | 8.4.49 | MIT | build/dev; local |
| `node_modules/postcss-import` | 15.1.0 | MIT | build/dev; local |
| `node_modules/postcss-js` | 4.1.0 | MIT | build/dev; local |
| `node_modules/postcss-load-config` | 4.0.2 | MIT | build/dev; local |
| `node_modules/postcss-nested` | 6.2.0 | MIT | build/dev; local |
| `node_modules/postcss-selector-parser` | 6.1.4 | MIT | build/dev; local |
| `node_modules/postcss-value-parser` | 4.2.0 | MIT | build/dev; local |
| `node_modules/queue-microtask` | 1.2.3 | MIT | build/dev; local |
| `node_modules/react` | 18.3.1 | MIT | runtime; local |
| `node_modules/react-dom` | 18.3.1 | MIT | runtime; local |
| `node_modules/react-refresh` | 0.14.2 | MIT | build/dev; local |
| `node_modules/read-cache` | 1.0.0 | MIT | build/dev; local |
| `node_modules/readdirp` | 3.6.0 | MIT | build/dev; local |
| `node_modules/resolve` | 1.22.12 | MIT | build/dev; local |
| `node_modules/reusify` | 1.1.0 | MIT | build/dev; local |
| `node_modules/rollup` | 4.62.2 | MIT | build/dev; local |
| `node_modules/run-parallel` | 1.2.0 | MIT | build/dev; local |
| `node_modules/scheduler` | 0.23.2 | MIT | runtime; local |
| `node_modules/semver` | 6.3.1 | ISC | build/dev; local |
| `node_modules/source-map` | 0.6.1 | BSD-3-Clause | build/dev; local |
| `node_modules/source-map-js` | 1.2.1 | BSD-3-Clause | build/dev; local |
| `node_modules/source-map-support` | 0.5.21 | MIT | build/dev; local |
| `node_modules/sucrase` | 3.35.1 | MIT | build/dev; local |
| `node_modules/supports-preserve-symlinks-flag` | 1.0.0 | MIT | build/dev; local |
| `node_modules/tailwindcss` | 3.4.17 | MIT | build/dev; local |
| `node_modules/terser` | 5.48.0 | BSD-2-Clause | build/dev; local |
| `node_modules/terser/node_modules/commander` | 2.20.3 | MIT | build/dev; local |
| `node_modules/thenify` | 3.3.1 | MIT | build/dev; local |
| `node_modules/thenify-all` | 1.6.0 | MIT | build/dev; local |
| `node_modules/tinyglobby` | 0.2.17 | MIT | build/dev; local |
| `node_modules/tinyglobby/node_modules/fdir` | 6.5.0 | MIT | build/dev; local |
| `node_modules/tinyglobby/node_modules/picomatch` | 4.0.4 | MIT | build/dev; local |
| `node_modules/to-regex-range` | 5.0.1 | MIT | build/dev; local |
| `node_modules/ts-interface-checker` | 0.1.13 | Apache-2.0 | build/dev; local |
| `node_modules/typescript` | 5.7.2 | Apache-2.0 | build/dev; local |
| `node_modules/update-browserslist-db` | 1.2.3 | MIT | build/dev; local |
| `node_modules/util-deprecate` | 1.0.2 | MIT | build/dev; local |
| `node_modules/vite` | 6.0.5 | MIT | build/dev; local |
| `node_modules/yallist` | 3.1.1 | ISC | build/dev; local |
| `node_modules/yaml` | 2.9.0 | ISC | build/dev; local |

## Codex ACP bridge npm inventory

The bridge lock has 24 external entries; 19 apply to Linux x64. Five other
platform binary aliases are outside this installation scope. Matching installed
package metadata has been checked read-only. Available original files are
preserved in [ACP-NOTICES.txt](third_party/licenses/ACP-NOTICES.txt), including
vscode-jsonrpc's additional third-party notices. Полный пакет 0.1.5 содержит
bridge dependency bytes; прежнее source-only описание к нему не применяется.

The installed **Codex 0.144.3** wrapper and **0.144.3-linux-x64** binary package
are present and automatically selected by the bridge lock. They do not supply
license/NOTICE files in their installed trees. Their metadata declares Apache-2.0;
[Apache-2.0.txt](third_party/licenses/Apache-2.0.txt) is provided, but the exact
version's upstream NOTICE and embedded/native component attribution remain
pending. The 0.162.0 schema provenance and its Codex-NOTICE.txt are preserved;
they must not be described as verified 0.144.3 binary notice coverage.

| Lockfile package path | Version | Declared license | Available evidence |
|---|---|---|---|
| `node_modules/@agentclientprotocol/codex-acp` | 1.1.2 | Apache-2.0 | Original files collected |
| `node_modules/@agentclientprotocol/sdk` | 1.2.1 | Apache-2.0 | Original files collected |
| `node_modules/@openai/codex` | 0.144.3 | Apache-2.0 | Exact upstream notices unresolved |
| `node_modules/@openai/codex-linux-x64` | 0.144.3-linux-x64 | Apache-2.0 | Exact upstream notices unresolved |
| `node_modules/bundle-name` | 4.1.0 | MIT | Original files collected |
| `node_modules/default-browser` | 5.5.0 | MIT | Original files collected |
| `node_modules/default-browser-id` | 5.0.1 | MIT | Original files collected |
| `node_modules/define-lazy-prop` | 3.0.0 | MIT | Original files collected |
| `node_modules/diff` | 9.0.0 | BSD-3-Clause | Original files collected |
| `node_modules/is-docker` | 3.0.0 | MIT | Original files collected |
| `node_modules/is-in-ssh` | 1.0.0 | MIT | Original files collected |
| `node_modules/is-inside-container` | 1.0.0 | MIT | Original files collected |
| `node_modules/is-wsl` | 3.1.1 | MIT | Original files collected |
| `node_modules/open` | 11.0.0 | MIT | Original files collected |
| `node_modules/powershell-utils` | 0.1.0 | MIT | Original files collected |
| `node_modules/run-applescript` | 7.1.0 | MIT | Original files collected |
| `node_modules/vscode-jsonrpc` | 9.0.1 | MIT | Original files collected |
| `node_modules/wsl-utils` | 0.3.1 | MIT | Original files collected |
| `node_modules/zod` | 4.4.3 | MIT | Original files collected |

## System packages, containers and optional tools

The Compose definition references `postgres:16`; it does not redistribute that
image. [PostgreSQL's license](https://www.postgresql.org/about/licence/) does not
describe every component of the container image. Record the actual digest and
component notices if an image is ever included in a distribution.
nginx, Python, Node.js, Docker/Compose, Git, systemd and bubblewrap are external
installation prerequisites, not bundled implementations. Their package-specific
licenses and notices apply; a future offline/VM/container distribution must
inventory them rather than apply Community restrictions to them.

Кроме поставленного bridge Codex 0.144.3, самостоятельно установленные provider
CLIs, accounts и services рассматриваются отдельно. Лицензия на код не заменяет
service/subscription terms и не разрешает передачу credentials. Этот документ
не устанавливает совместимость или contractual clearance внешнего сервиса.
Android SDK, Gradle, Wine, .NET SDK, WiX and Go are separately obtained optional
toolchains, not bundled in this source selection. Existing build executors do
not establish toolchain distribution rights. Android SDK acceptance and
redistribution terms, and each toolchain version's own notices, need separate
review before claiming support or supplying those tools.

## Состояние принятых проверок и конкретные оставшиеся требования

Принятие CraftCore Community License 1.0 закрыто. Проверка 56 original Python
artifacts, 87 найденных в них legal documents и static build inputs завершена;
локальный source offer для всех сторонних библиотек этим не утверждался.
Schema provenance и modification notice сохранены. Реальные development
Install/Upgrade/Backup/Restore/Resume и позднейшая техническая release build
также выполнены; их не нужно повторять как лицензионный аудит.

Источники статуса — принятие лицензии 11 ноября и завершённый artifact-freeze
от 10 ноября. Последний явно отделял artifact readiness от оставшихся
Codex/native/frontend notice gaps. Новых нарушений этой сверкой не установлено.
Для следующих конкретных пунктов в сохранённых evidence закрытие не подтверждено:

| Компонент | Сохранённое evidence / чего оно не устанавливает | Минимальное действие перед публичной поставкой |
|---|---|---|
| Codex 0.144.3 wrapper и 0.144.3-linux-x64 binary | В прежней проверке оба package trees не содержали LICENSE/NOTICE; Apache-2.0 metadata есть. Codex-NOTICE.txt относится к схеме 0.162.0, не доказывает покрытия binary 0.144.3 | Сопоставить exact 0.144.3 upstream/binary notices с поставкой и сохранить применимые attribution texts; не заменять их NOTICE другой версии |
| psycopg / psycopg-binary 3.2.3 и 14 native libraries | LGPL/GPL texts, package notices, original wheel integrity и native hashes сохранены. Полной связки exact native copyright/source/replacement/relinking evidence нет | Для перечисленных в NATIVE-NOTICES.txt библиотек установить применимые тексты и способ выполнения source/replacement/relinking требований, если они применимы; сохранить соответствующие материалы/ссылки, не придумывая source offer |
| cryptography 43.0.3 и 50.0.0, bcrypt 4.2.1, cffi 2.1.1, uvloop 0.22.1 | Package-level notices и original wheel verification сохранены; прежняя проверка не объявляла полный embedded-component/source coverage | Закрыть только относящееся к точным поставляемым wheels embedded-component evidence; это не утверждение отсутствия прав у каждого пакета и не повтор полной dependency проверки |
| @esbuild/linux-x64 0.24.0, @rollup/rollup-linux-x64-gnu и -musl 4.62.2, dlv 1.1.3 | В прежнем корпусе отсутствовали четыре package-specific файла; metadata указывает MIT. Musl variant не исполняется на Ubuntu glibc. Наличие build dependency само по себе не доказывает включение в browser output | Для фактически распространяемого содержимого подтвердить применимость exact artifact/parent notices и включить нужные тексты. Не требовать распространения notices непоставляемого toolchain только из-за строки lock |

Certifi/MPL и caniuse-lite/CC-BY attribution/source obligations продолжают
действовать; соответствующие тексты и ссылки сохранены. Это постоянные условия,
а не вновь выявленный дефект. Optional provider accounts, browser downloads,
внешний PostgreSQL image и прочие непоставляемые tools остаются вне этого пакета.

Таблица не отменяет завершённые проверки, не требует нового полного аудита и
не объявляет incompatibility. Полнота notices не выводится только из integrity
или отсутствия обнаруженного нарушения. Практическая приёмка точного production
artifact и явное разрешение публикации — отдельные оставшиеся release stages.
