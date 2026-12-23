import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import test from 'node:test';
import ts from 'typescript';
import { build } from 'vite';

const root = process.env.CRAFTCORE_PUBLIC_TEST_WEB_ROOT ?? fileURLToPath(new URL('../../', import.meta.url));
process.chdir(root);
process.env.NODE_ENV = 'production';
const excluded = /(?:^|\/)private(?:\/|$)|(?:^|\/)private-build(?:\/|$)/;
const markers = ['/api/devices', '/api/targets', '/api/credentials', '/api/build-jobs',
  '/api/independent-console', '/ws/device/', '/ws/independent-console',
  'managed_machine_destination', 'device_ops', 'server_ops', 'environment_ops'];

const diagnostics = (config, program) => [...config.errors, ...ts.getPreEmitDiagnostics(program)]
  .map(d => ts.flattenDiagnosticMessageText(d.messageText, '\n'));

test('configuration errors cannot be lost when the source program has no errors', () => {
  const config = ts.parseJsonConfigFileContent({ compilerOptions: { noEmit: true, unknownCompilerOption: true }, files: [] }, ts.sys, root);
  const program = ts.createProgram(config.fileNames, config.options);
  assert.deepEqual(ts.getPreEmitDiagnostics(program), []);
  assert.ok(diagnostics(config, program).some(message => message.includes('unknownCompilerOption')));
});

test('TypeScript resolves the public source graph and reports every diagnostic', () => {
  const config = ts.getParsedCommandLineOfConfigFile(path.join(root, 'tsconfig.public.json'), {}, {
    ...ts.sys, onUnRecoverableConfigFileDiagnostic(d) { throw Error(ts.flattenDiagnosticMessageText(d.messageText, '\n')); },
  });
  assert.ok(config);
  const program = ts.createProgram(config.fileNames, config.options);
  assert.deepEqual(diagnostics(config, program), []);
  const files = program.getSourceFiles().filter(f => f.fileName.startsWith(path.join(root, 'src') + '/'));
  assert.ok(files.some(f => f.fileName.endsWith('/src/public/entry.tsx')));
  for (const file of files) {
    assert.doesNotMatch(file.fileName, excluded);
    function visit(node) {
      if (ts.isCallExpression(node) && (node.expression.kind === ts.SyntaxKind.ImportKeyword || node.expression.getText(file) === 'require')) {
        assert.equal(node.arguments.length, 1);
        assert.ok(ts.isStringLiteral(node.arguments[0]), 'Unexplained dynamic import');
      }
      ts.forEachChild(node, visit);
    }
    visit(file);
  }
});

test('production Vite modules and all emitted assets omit excluded surfaces', async () => {
  let modules = [];
  const result = await build({ root, configFile: path.join(root, 'vite.config.ts'), mode: 'production', logLevel: 'error',
    build: { write: false }, plugins: [{ name: 'public-closure-evidence', generateBundle() { modules = [...this.getModuleIds()]; } }],
  });
  for (const id of modules) assert.doesNotMatch(id, excluded);
  const assets = result.output.map(x => x.type === 'chunk' ? x.code : String(x.source)).join('\n');
  for (const marker of markers) assert.equal(assets.includes(marker), false, marker);
  assert.ok(result.output.some(x => x.fileName.endsWith('.css')));
  assert.ok(assets.includes('.platform-control-recovery'), 'Shared recovery styles must survive production build');
});
