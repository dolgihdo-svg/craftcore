import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ts from 'typescript';
import postcss from 'postcss';
import { sourceLoader } from '../helpers/sourceHarness.mjs';

const load = sourceLoader({ ...React,
  useState: initial => [initial, () => {}],
  useSyncExternalStore: () => ({ phase: 'stopped' }),
});
const { PlatformControlSettingsPanel } = load('PlatformControlSettingsPanel.tsx');
const { START_COMMAND } = load('platformControl.ts');
function elements(node) {
  if (!node || typeof node !== 'object') return [];
  return [node, ...React.Children.toArray(node.props?.children).flatMap(elements)];
}

test('stopped Platform Control renders shared recovery instructions and disables lifecycle requests', () => {
  // Call the actual component with a stopped store snapshot; no request or
  // browser effect runs and no real service is stopped or restarted.
  const tree = PlatformControlSettingsPanel();
  const nodes = elements(tree);
  const recovery = nodes.find(node => node.props?.['data-testid'] === 'platform-control-stopped');
  assert.equal(recovery?.props.className, 'platform-control-recovery');
  assert.equal(recovery.props.role, 'status');
  const html = renderToStaticMarkup(tree);
  assert.match(html, /The platform is stopped\./);
  assert.ok(html.includes(`<code>${START_COMMAND}</code>`));
  assert.match(html, /This page notices when the backend is available again\./);
  assert.doesNotMatch(html, /independent-console/);
  const buttons = nodes.filter(node => node.type === 'button');
  assert.deepEqual(buttons.map(node => node.props.children), ['Restart', 'Stop']);
  assert.ok(buttons.every(node => node.props.disabled));
});

test('all Platform Control class names have shared CSS coverage, including confirmation and recovery states', () => {
  const source = readFileSync(new URL('../../src/PlatformControlSettingsPanel.tsx', import.meta.url), 'utf8');
  const ast = ts.createSourceFile('Panel.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const classes = new Set();
  function visit(node) {
    if (ts.isJsxAttribute(node) && node.name.getText(ast) === 'className') {
      assert.ok(node.initializer && ts.isStringLiteral(node.initializer), 'Review nonliteral styling dependencies explicitly');
      node.initializer.text.split(/\s+/).forEach(name => classes.add(name));
    }
    ts.forEachChild(node, visit);
  }
  visit(ast);
  assert.ok(classes.has('platform-control-recovery'));
  const stylesheet = postcss.parse(readFileSync(new URL('../../src/styles.css', import.meta.url), 'utf8'));
  const selectors = [];
  stylesheet.walkRules(rule => selectors.push(rule.selector));
  const sharedClasses = new Set(selectors.join('\n').match(/\.[a-zA-Z_][\w-]*/g)?.map(name => name.slice(1)));
  for (const name of classes) {
    assert.doesNotMatch(name, /independent-console|device|target-server/);
    assert.ok(sharedClasses.has(name), `Missing shared CSS for ${name}`);
  }
});
