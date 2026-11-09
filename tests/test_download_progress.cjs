// Run with: node --test tests/test_download_progress.cjs
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const { test } = require('node:test');
const source = fs.readFileSync(process.env.SEARCH_JS || 'static/js/main.js', 'utf8');

function setup() {
    const streams = [];
    const requests = [];
    const latestStatus = new Map();
    const context = {
        APP_BASE: '/mouse', hashToElementMap: new Map(), console,
        EventSource: class {
            constructor(url) { this.url = url; streams.push(this); }
        },
        fetch: async (url, options) => {
            requests.push({ url, options });
            return { ok: true, json: async () => latestStatus.get(url.split('/').pop()) };
        },
        document: {
            getElementById: id => id === 'bookDetailsModal' ? { classList: { contains: () => false } } : null,
            querySelector: () => null,
        },
        formatDuration: seconds => `${seconds}s`,
        applyHideDownloadedResultsFilter: () => {},
    };
    vm.createContext(context);
    for (const [start, end] of [
        ['function initializeEventStream()', 'function renderJsonTree('],
        ['function updateTorrentUI(', 'function getSettingsCategoryOptions('],
        ['async function fetchAndUpdateTorrentStatus(', 'function copyTextWithFeedback('],
    ]) {
        vm.runInContext(source.slice(source.indexOf(start), source.indexOf(end)), context);
    }
    context.initializeEventStream();
    return { context, stream: streams[0], requests, latestStatus };
}

function row() {
    const container = { innerHTML: '' };
    return { dataset: {}, container, querySelectorAll: () => [container] };
}

test('reconnecting catches completion missed while the stream was disconnected', async () => {
    const { context, stream, requests, latestStatus } = setup();
    const item = row();
    context.pollTorrentStatus('abc', item);
    stream.onmessage({ data: JSON.stringify({
        event: 'torrent-progress', torrents: { abc: { progress: 0.42, state: 'downloading', eta: 20 } },
    }) });
    assert.match(item.container.innerHTML, /42%/);

    // The torrent finishes during a disconnect and leaves the server's monitor.
    // No completion event will ever arrive, even after EventSource reconnects.
    latestStatus.set('abc', { progress: 1, state: 'stalledUP' });
    stream.onopen?.();
    await new Promise(resolve => setImmediate(resolve));
    assert.match(item.container.innerHTML, /Seeding/);
    assert.equal(item.dataset.clientProgress, '1');
    assert.equal(requests[0].url, '/mouse/client/info/abc');
    assert.equal(requests[0].options.cache, 'no-store');
});

test('every connection open resyncs all currently tracked rows and live events continue', async () => {
    const { context, stream, requests, latestStatus } = setup();
    stream.onopen?.();
    assert.equal(requests.length, 0);
    for (const hash of ['abc', 'def']) {
        context.pollTorrentStatus(hash, row());
        latestStatus.set(hash, { progress: 0.2, state: 'downloading' });
    }
    stream.onopen?.();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(requests.length, 2);
    stream.onmessage({ data: JSON.stringify({
        event: 'torrent-progress', torrents: { def: { progress: 0.6, state: 'downloading' } },
    }) });
    assert.match(context.hashToElementMap.get('def').container.innerHTML, /60%/);
    latestStatus.set('def', { progress: 1, state: 'stalledUP' });
    stream.onopen?.();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(requests.length, 4);
    assert.match(context.hashToElementMap.get('def').container.innerHTML, /Seeding/);
});
