const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const settingsSource = fs.readFileSync(
    path.join(__dirname, '../web/static/js/settings.js'), 'utf8');

function makeSettingsContext({serverSettings = {}, storedSettings = null} = {}) {
    const storage = new Map();
    if (storedSettings) {
        storage.set('librecrawl_settings', JSON.stringify(storedSettings));
    }
    const requests = [];
    const alerts = [];
    const context = {
        console: {log() {}, warn() {}, error() {}},
        document: {
            addEventListener() {},
            getElementById() { return null; },
            querySelector() { return null; },
            querySelectorAll() { return []; },
        },
        localStorage: {
            getItem(key) { return storage.has(key) ? storage.get(key) : null; },
            setItem(key, value) { storage.set(key, String(value)); },
            removeItem(key) { storage.delete(key); },
        },
        fetch: async (url, options = {}) => {
            requests.push({url, options});
            if (url === '/api/get_settings') {
                return {json: async () => ({success: true, settings: serverSettings})};
            }
            if (url === '/api/save_settings') {
                return {json: async () => ({success: true})};
            }
            throw new Error(`Unexpected fetch: ${url}`);
        },
        alert(message) { alerts.push(message); },
        fileContents: '',
        URL: {createObjectURL() { return 'blob:test'; }, revokeObjectURL() {}},
        Blob: class {},
        setTimeout,
        clearTimeout,
    };
    context.window = context;
    context.FileReader = class {
        readAsText() {
            this.onload({target: {result: context.fileContents}});
        }
    };
    vm.createContext(context);
    vm.runInContext(settingsSource, context);
    context.applyCustomCSS = () => {};
    context.populateSettingsForm = () => {};
    context.showNotification = () => {};
    context.setExtractorError = () => {};
    return {context, storage, requests, alerts};
}

function defaults(context) {
    return vm.runInContext('defaultSettings', context);
}

function currentSettings(context) {
    return vm.runInContext('currentSettings', context);
}

test('importSettings merges defaults before validating an older export', () => {
    const {context, alerts} = makeSettingsContext();
    context.fileContents = JSON.stringify({maxDepth: 4});
    context.importSettings({target: {files: [{}]}});

    const imported = currentSettings(context);
    assert.equal(imported.maxDepth, 4);
    assert.equal(imported.dataforseoLanguageCode, 'en');
    assert.deepEqual(alerts, []);
});

test('settings validation accepts region language codes', () => {
    const {context} = makeSettingsContext();
    const settings = {...defaults(context), dataforseoLanguageCode: 'zh-TW'};
    assert.equal(context.validateSettings(settings).valid, true);

    settings.dataforseoLanguageCode = 'zh-TW-x';
    assert.equal(context.validateSettings(settings).valid, false);
});

test('password survives a reload without entering localStorage', async () => {
    const serverSettings = {
        ...defaults(makeSettingsContext().context),
        dataforseoLogin: 'login',
        dataforseoPassword: 'secret',
        dataforseoLanguageCode: 'zh-TW',
    };
    const browserSettings = {...serverSettings, maxDepth: 7};
    delete browserSettings.dataforseoPassword;
    const {context, storage, requests} = makeSettingsContext({
        serverSettings,
        storedSettings: browserSettings,
    });

    await context.loadSettings();

    assert.equal(currentSettings(context).dataforseoPassword, 'secret');
    assert.equal(currentSettings(context).maxDepth, 7);
    const stored = JSON.parse(storage.get('librecrawl_settings'));
    assert.equal(Object.hasOwn(stored, 'dataforseoPassword'), false);
    const save = requests.find(request => request.url === '/api/save_settings');
    assert.ok(save);
    assert.equal(JSON.parse(save.options.body).dataforseoPassword, 'secret');
});
