// Explicit, per-URL DataForSEO enrichment.
const DATAFORSEO_BATCH_LIMIT = 10;
let dataforseoSelectedUrls = new Set();

function initializeDataforseoTable() {
    const container = document.querySelector('#dataforseo-tab .table-container');
    if (!container || !container.querySelector('tbody') || virtualScrollers.dataforseo) return;
    virtualScrollers.dataforseo = new VirtualScroller(container, {
        rowHeight: 90,
        buffer: 25,
        renderRow: renderDataforseoRow
    });
    refreshDataforseoTable();
}

function isDataforseoTabActive() {
    const tab = document.getElementById('dataforseo-tab');
    return tab && tab.classList.contains('active');
}

function refreshDataforseoTable() {
    if (!virtualScrollers.dataforseo) return;
    if (isDataforseoTabActive()) virtualScrollers.dataforseo.setData(crawlState.urls);
    updateDataforseoSelectionCount();
}

function resetDataforseoTable() {
    dataforseoSelectedUrls.clear();
    if (virtualScrollers.dataforseo) virtualScrollers.dataforseo.clear();
    updateDataforseoSelectionCount();
}

function updateDataforseoSelectionCount() {
    const element = document.getElementById('dataforseoSelectionCount');
    if (element) element.textContent = `${dataforseoSelectedUrls.size} selected`;
}

function setDataforseoStatus(message) {
    const element = document.getElementById('dataforseoStatus');
    if (element) element.textContent = message;
}

function renderDataforseoRow(row, urlData) {
    const selectCell = document.createElement('td');
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.checked = dataforseoSelectedUrls.has(urlData.url);
    checkbox.addEventListener('change', () => {
        if (checkbox.checked) dataforseoSelectedUrls.add(urlData.url);
        else dataforseoSelectedUrls.delete(urlData.url);
        updateDataforseoSelectionCount();
    });
    selectCell.appendChild(checkbox);
    row.appendChild(selectCell);
    row.appendChild(makeTextCell(urlData.url || '', 'break-all'));

    const keywordCell = document.createElement('td');
    const enrichment = urlData.dataforseo;
    if (!enrichment) {
        keywordCell.textContent = 'Not enriched';
    } else if (!Array.isArray(enrichment.keywords) || !enrichment.keywords.length) {
        keywordCell.textContent = 'No ranked keywords';
    } else {
        enrichment.keywords.forEach(item => {
            if (!item || typeof item !== 'object') return;
            const line = document.createElement('div');
            const volume = item.search_volume === null || item.search_volume === undefined
                ? 'volume unknown' : `volume ${item.search_volume}`;
            const rank = item.rank === null || item.rank === undefined ? 'rank unknown' : `#${item.rank}`;
            line.textContent = `${item.keyword || 'Unknown keyword'} — ${volume} — ${rank}`;
            keywordCell.appendChild(line);
        });
    }
    row.appendChild(keywordCell);

    const backlinks = enrichment && typeof enrichment.backlinks === 'number'
        ? enrichment.backlinks : '—';
    const domains = enrichment && typeof enrichment.referring_domains === 'number'
        ? enrichment.referring_domains : '—';
    row.appendChild(makeTextCell(String(backlinks)));
    row.appendChild(makeTextCell(String(domains)));
}

function wildcardToRegExp(pattern) {
    const escaped = pattern.replace(/[.+^${}()|[\]\\]/g, '\\$&');
    // Unanchored so *librecrawl.com also matches pages below that domain.
    return new RegExp(escaped.replace(/\*/g, '.*').replace(/\?/g, '.'), 'i');
}

function selectDataforseoUrls() {
    const include = document.getElementById('dataforseoIncludePattern').value.trim();
    const exclude = document.getElementById('dataforseoExcludePattern').value.trim();
    if (!include && !exclude) {
        setDataforseoStatus('Enter a wildcard pattern or select URLs with the checkboxes.');
        return;
    }

    const includeMatcher = include ? wildcardToRegExp(include) : null;
    const excludeMatcher = exclude ? wildcardToRegExp(exclude) : null;
    dataforseoSelectedUrls.clear();
    crawlState.urls.forEach(urlData => {
        if (typeof urlData.url !== 'string') return;
        const included = !includeMatcher || includeMatcher.test(urlData.url);
        const excluded = excludeMatcher && excludeMatcher.test(urlData.url);
        if (included && !excluded) dataforseoSelectedUrls.add(urlData.url);
    });
    refreshDataforseoTable();
    setDataforseoStatus(`${dataforseoSelectedUrls.size} URLs match the patterns.`);
}

function clearDataforseoSelection() {
    dataforseoSelectedUrls.clear();
    refreshDataforseoTable();
    setDataforseoStatus('Selection cleared.');
}

async function enrichDataforseoUrls() {
    const urls = crawlState.urls
        .filter(urlData => dataforseoSelectedUrls.has(urlData.url))
        .map(urlData => urlData.url);
    if (!urls.length) {
        setDataforseoStatus('Select at least one URL first.');
        return;
    }
    if (urls.length > DATAFORSEO_BATCH_LIMIT) {
        setDataforseoStatus(`Select at most ${DATAFORSEO_BATCH_LIMIT} URLs per run.`);
        return;
    }
    if (!window.confirm(`Enrich ${urls.length} selected URL(s)? DataForSEO API charges apply.`)) return;

    const button = document.getElementById('dataforseoEnrichButton');
    if (button) button.disabled = true;
    setDataforseoStatus('Contacting DataForSEO…');
    try {
        const response = await fetch('/api/dataforseo/enrich', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({urls})
        });
        const data = await response.json();
        if (!response.ok || !data.success) {
            throw new Error(data.error || 'DataForSEO enrichment failed');
        }

        (data.results || []).forEach(result => {
            const index = crawlState.urls.findIndex(urlData => urlData.url === result.url);
            if (index >= 0) {
                crawlState.urls[index] = {...crawlState.urls[index], dataforseo: result.dataforseo};
            }
        });
        refreshDataforseoTable();
        const errors = data.errors || [];
        const errorText = errors.map(error => `${error.url}: ${error.error}`).join('; ');
        setDataforseoStatus(`Updated ${data.updated} URL(s).${errorText ? ` Errors: ${errorText}` : ''}`);
        showNotification(`DataForSEO enriched ${data.updated} URL(s)`, errors.length ? 'warning' : 'success');
    } catch (error) {
        setDataforseoStatus(error.message || 'DataForSEO enrichment failed');
        showNotification(error.message || 'DataForSEO enrichment failed', 'error');
    } finally {
        if (button) button.disabled = false;
    }
}

window.initializeDataforseoTable = initializeDataforseoTable;
window.resetDataforseoTable = resetDataforseoTable;
window.refreshDataforseoTable = refreshDataforseoTable;
