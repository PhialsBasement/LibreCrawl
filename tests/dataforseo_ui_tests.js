const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(
    path.join(__dirname, '../web/static/js/dataforseo.js'), 'utf8');

function makeContext(urls, include = '', exclude = '') {
    const elements = {
        dataforseoIncludePattern: {value: include},
        dataforseoExcludePattern: {value: exclude},
        dataforseoSelectionCount: {textContent: ''},
        dataforseoStatus: {textContent: ''},
    };
    const context = {
        console: {log() {}, warn() {}, error() {}},
        document: {getElementById(id) { return elements[id] || null; }},
        virtualScrollers: {dataforseo: null},
        crawlState: {urls: urls.map(url => ({url}))},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(source, context);
    return context;
}

function selected(context) {
    const json = vm.runInContext(
        'JSON.stringify(Array.from(dataforseoSelectedUrls))', context);
    return JSON.parse(json);
}

test('domain wildcard selects pages with paths and optional www or port', () => {
    const context = makeContext([
        'https://librecrawl.com/',
        'https://www.librecrawl.com/features',
        'http://librecrawl.com:5000/blog/post',
        'https://librecrawlXcom/',
        'https://example.com/',
    ], '*librecrawl.com');

    context.selectDataforseoUrls();
    assert.deepEqual(selected(context), [
        'https://librecrawl.com/',
        'https://www.librecrawl.com/features',
        'http://librecrawl.com:5000/blog/post',
    ]);
});

test('subdomain wildcard lets the user choose the exact pattern', () => {
    const context = makeContext([
        'https://librecrawl.com/',
        'https://www.librecrawl.com/',
        'https://blog.librecrawl.com/path',
    ], '*.librecrawl');

    context.selectDataforseoUrls();
    assert.deepEqual(selected(context), [
        'https://www.librecrawl.com/',
        'https://blog.librecrawl.com/path',
    ]);
});

test('exclude wildcard removes matching URLs from the selection', () => {
    const context = makeContext([
        'https://librecrawl.com/',
        'https://librecrawl.com/public',
        'https://librecrawl.com/private',
    ], '*librecrawl.com', '*/private*');

    context.selectDataforseoUrls();
    assert.deepEqual(selected(context), [
        'https://librecrawl.com/',
        'https://librecrawl.com/public',
    ]);
});
