'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const PLUGIN_PATH = path.resolve(__dirname, '..', 'web', 'static', 'plugins', 'e-e-a-t.js');
function loadEEATPlugin() {
  const source = fs.readFileSync(PLUGIN_PATH, 'utf8');
  let registeredPlugin = null;
  const sandbox = { console, URL, Set, Map, RegExp, Date, Math, JSON, Array, Object, String, Number, Boolean,
    LibreCrawlPlugin: { register(config) { registeredPlugin = config; } },
    document: { createElement: () => ({}), getElementById: () => null, querySelector: () => null, querySelectorAll: () => [] } };
  sandbox.window = sandbox; sandbox.self = sandbox; sandbox.globalThis = sandbox;
  vm.runInNewContext(source, sandbox, { filename: PLUGIN_PATH });
  assert.ok(registeredPlugin, 'Plugin did not call LibreCrawlPlugin.register()');
  assert.strictEqual(typeof registeredPlugin.analyzeEEAT, 'function');
  return registeredPlugin;
}
function makeRichHtmlPage(overrides = {}) {
  return { url: 'https://example.com/guides/local-seo-checklist', status_code: 200,
    content_type: 'text/html; charset=utf-8', meta_author: 'Mehmood Ahmad', word_count: 1450,
    json_ld: [{ '@context': 'https://schema.org', '@type': 'Article' }],
    og_tags: { title: 'Complete Local SEO Checklist' }, external_links: 3, ...overrides };
}
const plugin = loadEEATPlugin();
// 1 HTML + 3 non-HTML
{
  const htmlPage = makeRichHtmlPage();
  const assets = [
    { url: 'https://example.com/images/hero.png', content_type: 'image/png' },
    { url: 'https://example.com/static/main.css', content_type: 'text/css' },
    { url: 'https://example.com/files/brochure.pdf', content_type: 'application/pdf' }];
  const htmlOnly = plugin.analyzeEEAT([htmlPage], []);
  const mixed = plugin.analyzeEEAT([htmlPage, ...assets], []);
  assert.strictEqual(mixed.totalPages, 1);
  assert.strictEqual(mixed.overallScore, htmlOnly.overallScore);
  assert.ok(mixed.overallScore > 0);
  console.log(`PASS [1]: totalPages=${mixed.totalPages}, overallScore=${mixed.overallScore}`);
}
// Legacy fallback
{
  const res = plugin.analyzeEEAT([
    makeRichHtmlPage({ url: 'https://example.com/legacy-article', content_type: '' }),
    { url: 'https://example.com/about-us', status_code: 200 },
    { url: 'https://example.com/static/app.js?v=42', content_type: '' },
    { url: 'https://example.com/uploads/banner.webp' }], []);
  assert.strictEqual(res.totalPages, 2);
  console.log(`PASS [2]: legacy totalPages=${res.totalPages}`);
}
// Extensionless image excluded
{
  const res = plugin.analyzeEEAT([{ url: 'https://example.com/cdn/avatar?id=99', content_type: 'image/jpeg' }], []);
  assert.strictEqual(res.totalPages, 0);
  console.log('PASS [3]: extensionless image/jpeg excluded');
}
// Zero HTML, no NaN
{
  const res = plugin.analyzeEEAT([
    { url: 'https://example.com/a.png', content_type: 'image/png' },
    { url: 'https://example.com/b.css', content_type: 'text/css' }], []);
  assert.strictEqual(res.totalPages, 0);
  assert.strictEqual(res.overallScore, 0);
  assert.strictEqual(res.avgExternalLinks, 0);
  console.log('PASS [4]: zero HTML handled without NaN');
}
console.log('ALL TESTS PASSED (4/4)');
