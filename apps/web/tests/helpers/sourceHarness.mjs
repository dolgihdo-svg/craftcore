import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import React from 'react';
import ts from 'typescript';

const require = createRequire(import.meta.url);
export const src = fileURLToPath(new URL('../../src/', import.meta.url));

// Execute repository TS/TSX in memory. No compiler outputs or network calls.
export function sourceLoader(react = React) {
  const cache = new Map();
  function load(file) {
    if (cache.has(file)) return cache.get(file).exports;
    const module = { exports: {} };
    cache.set(file, module);
    const code = ts.transpileModule(readFileSync(file, 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020 },
      fileName: file,
    }).outputText;
    const localRequire = specifier => {
      if (specifier === 'react') return react;
      if (specifier.endsWith('/diagnostics')) return { Diagnostics: { log() {} } };
      if (!specifier.startsWith('.')) return require(specifier);
      const resolved = ts.resolveModuleName(specifier, file, { moduleResolution: ts.ModuleResolutionKind.Node10 }, ts.sys).resolvedModule;
      assert.ok(resolved, `Unresolved ${specifier} from ${file}`);
      return load(resolved.resolvedFileName);
    };
    new Function('require', 'module', 'exports', code)(localRequire, module, module.exports);
    return module.exports;
  }
  return relative => load(path.resolve(src, relative));
}

// Small deterministic hook driver: state/ref slots, dependency-aware effects
// and cleanup, React-style re-renders until queued state changes settle.
// This verifies hook I/O and selected real App effects, not browser layout.
export function hooksHarness() {
  const slots = [];
  let cursor = 0, dirty = false, effects = [];
  const changed = (previous, next) => !previous || !next || previous.length !== next.length || next.some((v, i) => !Object.is(v, previous[i]));
  const react = { ...React,
    useState(initial) {
      const i = cursor++;
      if (!slots[i]) {
        const slot = { value: typeof initial === 'function' ? initial() : initial };
        slot.set = update => {
          const value = typeof update === 'function' ? update(slot.value) : update;
          if (!Object.is(value, slot.value)) { slot.value = value; dirty = true; }
        };
        slots[i] = slot;
      }
      return [slots[i].value, slots[i].set];
    },
    useRef(initial) {
      const i = cursor++;
      return slots[i] ?? (slots[i] = { current: initial });
    },
    useCallback(callback, deps) { return react.useMemo(() => callback, deps); },
    useMemo(factory, deps) {
      const i = cursor++;
      if (!slots[i] || changed(slots[i].deps, deps)) slots[i] = { value: factory(), deps };
      return slots[i].value;
    },
    useEffect(callback, deps) {
      const i = cursor++;
      if (!slots[i] || changed(slots[i].deps, deps)) {
        const previous = slots[i];
        slots[i] = { deps, cleanup: previous?.cleanup };
        effects.push(() => { slots[i].cleanup?.(); slots[i].cleanup = callback(); });
      }
    },
  };
  return { react,
    render(callback) {
      let value, attempts = 0;
      do {
        assert.ok(attempts++ < 30, 'Hook update loop');
        dirty = false; cursor = 0; effects = [];
        value = callback();
        const pending = effects; effects = [];
        pending.forEach(effect => effect());
      } while (dirty);
      return value;
    },
    unmount() { slots.forEach(slot => slot?.cleanup?.()); },
  };
}

export const flush = async () => { for (let i = 0; i < 40; i++) await Promise.resolve(); };
export function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
export const response = (data, ok = true, status = ok ? 200 : 409) => ({ ok, status, json: async () => data });
export function elements(node) {
  if (!node || typeof node !== 'object') return [];
  if (Array.isArray(node)) return node.flatMap(elements);
  return [node, ...React.Children.toArray(node.props?.children).flatMap(elements)];
}
