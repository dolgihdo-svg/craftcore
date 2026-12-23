import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ts from 'typescript';

// Execute the actual Settings shell, without mounting App or browser effects.
const filename = new URL('../../src/shared/app/App.tsx', import.meta.url);
const source = readFileSync(filename, 'utf8');
const ast = ts.createSourceFile('App.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
const shell = ast.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === 'SettingsOverlay');
assert.ok(shell);
const code = ts.transpileModule(shell.getText(ast) + '\nexports.SettingsOverlay = SettingsOverlay;', {
  compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, target: ts.ScriptTarget.ES2020 },
}).outputText;
function render(extra = {}, section = 'roles') {
  let slot = 0;
  const changes = [];
  const module = { exports: {} };
  new Function('React', 'useState', 'useRef', 'exports', code)(React,
    initial => [slot++ === 0 ? section : initial, value => changes.push(value)],
    initial => ({ current: initial }), module.exports);
  const tree = module.exports.SettingsOverlay({ roles: [], onClose() {}, ...extra });
  return { tree, changes, html: renderToStaticMarkup(tree) };
}
function elements(node) {
  if (!node || typeof node !== 'object') return [];
  return [node, ...React.Children.toArray(node.props?.children).flatMap(elements)];
}
test('public Settings has only live shared navigation; no empty private section', () => {
  const { tree, html } = render();
  const buttons = elements(tree).filter(n => n.type === 'button').map(n => n.props.children);
  assert.deepEqual(buttons.slice(1, 6), ['Roles', 'Secrets', 'MCP', 'Platform Capabilities', 'Platform Control']);
  assert.doesNotMatch(html, /Independent Console|independent-console/);
});
test('optional private Settings contribution keeps its label, click selection and panel', () => {
  const extra = { independentConsoleSettings: { label: 'Independent Console', panel: React.createElement('div', { 'data-private-settings': true }, 'private-panel') } };
  const { tree, changes } = render(extra);
  const button = elements(tree).find(n => n.type === 'button' && n.props.children === 'Independent Console');
  assert.ok(button);
  button.props.onClick();
  assert.deepEqual(changes, ['additional']);
  const { html } = render(extra, changes[0]);
  assert.match(html, /data-private-settings/);
  assert.match(html, /aria-current="page"[^>]*>Independent Console/);
});
