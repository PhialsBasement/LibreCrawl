"""Deterministic crawler tests against local fixture sites.

Runs WebCrawler in-process against tiny HTTP servers started by this script,
so every behaviour is checked without touching a third-party site. No test
framework and no network access required:

    python tests/fixture_tests.py

Each test pins down a bug that reached production once, so a failure here
means a real regression rather than a flaky expectation:

  1. relative links on a page reached through a cross-domain redirect resolve
     against the site that served the content, not the URL that was requested
  2. images hosted off-domain (CDNs) and external links are HEAD-checked and
     listed even while "crawl external links" is off, without crawling
     off-domain pages
  3. sitemap discovery does not block start_crawl, and a crawl does not
     finish while discovery is still feeding the queue
  4. max_urls budgets pages actually fetched, not the rows synthesized from
     image HEAD checks
  5. the event journal never announces an update before the row it refers to,
     and never repeats a row, even while a client polls during the crawl
"""
import http.server
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.crawler import WebCrawler  # noqa: E402

# Fixture servers bind here upward. Override if these clash locally.
BASE_PORT = int(os.environ.get('FIXTURE_BASE_PORT', '8911'))

PASSED, FAILED = [], []


def result(name, ok, detail=''):
    (PASSED if ok else FAILED).append(name)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{(' - ' + detail) if detail else ''}")


def serve(handler, port):
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', port), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def html(body):
    return f'<html><head><title>t</title></head><body>{body}</body></html>'


def png():
    return b'\x89PNG\r\n\x1a\n' + b'x' * 40


BYTES_CONTENT_TYPES = {'.png': 'image/png', '.css': 'text/css', '.js': 'application/javascript'}


def make_handler(routes, hits=None, slow_paths=(), slow_seconds=0.0):
    """Build a handler serving `routes`: path -> html str, bytes, (code, location),
    or {'body': html str, 'headers': {name: value}} for extra response headers."""

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def _send(self, code, body=b'', ctype='text/html'):
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            if body and self.command == 'GET':
                self.wfile.write(body)

        def do_GET(self):
            if hits is not None:
                hits.append(f'{self.command} {self.path}')
            if any(self.path.startswith(p) for p in slow_paths):
                time.sleep(slow_seconds)

            route = routes.get(self.path)
            if route is None:
                self._send(404, b'not found')
            elif isinstance(route, tuple):
                self.send_response(route[0])
                self.send_header('Location', route[1])
                self.send_header('Content-Length', '0')
                self.end_headers()
            elif isinstance(route, bytes):
                ctype = BYTES_CONTENT_TYPES.get(os.path.splitext(self.path)[1], 'application/octet-stream')
                self._send(200, route, ctype)
            elif isinstance(route, dict):
                body = route['body'].encode()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.send_header('Content-Length', str(len(body)))
                for name, value in route.get('headers', {}).items():
                    self.send_header(name, value)
                self.end_headers()
                if self.command == 'GET':
                    self.wfile.write(body)
            else:
                self._send(200, route.encode())

        do_HEAD = do_GET

    return Handler


def crawl(url, timeout=120, url_list=None, **config):
    """Run a crawl to completion and return the crawler for inspection."""
    crawler = WebCrawler()
    crawler.config.update({
        'delay': 0.02, 'concurrency': 5, 'max_urls': 200, 'max_depth': 4,
        'crawl_external': False, 'crawl_images': False,
        'discover_sitemaps': False, 'respect_robots': False,
    })
    # Same path as the app, so session settings such as the proxy are applied
    crawler.update_config(config)

    ok, message = crawler.start_crawl(url, url_list=url_list)
    assert ok, message
    deadline = time.time() + timeout
    while crawler.is_running and time.time() < deadline:
        time.sleep(0.1)
    assert not crawler.is_running, 'crawl did not finish within timeout'
    return crawler


def test_cross_domain_redirect():
    """A page that redirects off-domain must not mint internal URLs."""
    site_a, site_b = BASE_PORT, BASE_PORT + 1
    a = serve(make_handler({
        '/': html(f'<a href="/go">offsite</a><a href="/local.html">local</a>'),
        '/local.html': html('<p>local page</p>'),
        '/go': (302, f'http://127.0.0.1:{site_b}/landing'),
    }), site_a)
    b_hits = []
    b = serve(make_handler({
        '/landing': html('<a href="/issues">issues</a><a href="/pulls">pulls</a>'),
    }, hits=b_hits), site_b)
    try:
        crawler = crawl(f'http://127.0.0.1:{site_a}/')
        urls = {r['url'] for r in crawler.crawl_results}
        targets = {l['target_url'] for l in crawler.link_manager.all_links}

        phantoms = [u for u in urls
                    if f':{site_a}' in u and ('/issues' in u or '/pulls' in u)]
        result('redirect: no phantom internal URLs', not phantoms, str(phantoms[:2]))

        go = next(r for r in crawler.crawl_results if r['url'].endswith('/go'))
        result('redirect: chain and destination recorded',
               bool(go.get('redirects'))
               and go.get('redirected_to', '').endswith('/landing'))

        result('redirect: offsite links attributed to the other host',
               f'http://127.0.0.1:{site_b}/issues' in targets)
        # (with crawl_external off, offsite links are HEAD-checked for the
        # External tab, but never fetched)
        result('redirect: offsite content does not enter the queue',
               'GET /issues' not in b_hits, str(b_hits))
    finally:
        a.shutdown()
        b.shutdown()


def test_external_images():
    """With crawl_external off, off-domain images (CDNs) and external links are
    HEAD-checked and listed, but the external site is never crawled."""
    site, other = BASE_PORT + 2, BASE_PORT + 3
    other_hits = []
    off = f'http://127.0.0.1:{other}'
    a = serve(make_handler({
        '/': html(f'<img src="/in.png"><img src="{off}/out.png">'
                  f'<a href="{off}/page">offsite page</a>'
                  f'<a href="{off}/gone">dead link</a>'
                  f'<a href="{off}/no-head">HEAD refused</a>'
                  f'<a href="javascript:void(0)">js</a>'),
        '/in.png': png(),
    }), site)

    class NoHead(make_handler({'/out.png': png(), '/page': html('<a href="/deeper">x</a>'),
                               '/no-head': html('')}, hits=other_hits)):
        def do_HEAD(self):
            if self.path == '/no-head':
                other_hits.append(f'HEAD {self.path}')
                self._send(405)
            else:
                self.do_GET()

    b = serve(NoHead, other)
    try:
        crawler = crawl(f'http://127.0.0.1:{site}/')
        rows = {r['url']: r for r in crawler.crawl_results}
        result('images: offsite image listed as a row', f'{off}/out.png' in rows)
        result('images: offsite image HEAD-checked', 'HEAD /out.png' in other_hits, str(other_hits))
        result('images: same-domain image still listed',
               f'http://127.0.0.1:{site}/in.png' in rows)

        ext = rows.get(f'{off}/page')
        result('external: link listed as an external row',
               ext is not None and ext['is_internal'] is False and ext['status_code'] == 200,
               str(ext and (ext['is_internal'], ext['status_code'])))
        result('external: link HEAD-checked, never fetched',
               'HEAD /page' in other_hits and 'GET /page' not in other_hits
               and not any('/deeper' in h for h in other_hits), str(other_hits))
        result('external: dead link reports 404',
               rows.get(f'{off}/gone', {}).get('status_code') == 404)
        result('external: HEAD 405 falls back to GET',
               rows.get(f'{off}/no-head', {}).get('status_code') == 200, str(other_hits))
        link_statuses = {l['target_url']: l['target_status'] for l in crawler.link_manager.all_links}
        result('external: link status shown in Links tab',
               link_statuses.get(f'{off}/gone') == 404, str(link_statuses))
        result('external: link rows flagged link_check_only (left out of Overview)',
               ext is not None and ext.get('link_check_only') is True)
        result('external: offsite image rows not flagged (stay in Overview)',
               rows.get(f'{off}/out.png', {}).get('link_check_only') is False)
        result('external: crawled pages not flagged',
               not rows[f'http://127.0.0.1:{site}/'].get('link_check_only'))
        result('external: non-http links ignored',
               not any(u.startswith('javascript:') for u in rows))

        other_hits.clear()
        crawler = crawl(f'http://127.0.0.1:{site}/', crawl_external=True)
        result('external: crawled for real when crawl_external is on',
               'GET /page' in other_hits and 'GET /deeper' in other_hits, str(other_hits))
    finally:
        a.shutdown()
        b.shutdown()


def test_sitemap_discovery_is_async():
    """Discovery runs in the background but still gates completion."""
    site = BASE_PORT + 4
    sitemap = ('<?xml version="1.0" encoding="UTF-8"?><urlset>'
               f'<url><loc>http://127.0.0.1:{site}/only-in-sitemap.html</loc></url>'
               '</urlset>')
    a = serve(make_handler({
        '/': html('<p>root</p>'),
        '/only-in-sitemap.html': html('<p>reachable only via sitemap</p>'),
        '/sitemap.xml': sitemap,
    }, slow_paths=('/sitemap',), slow_seconds=2.0), site)
    try:
        crawler = WebCrawler()
        crawler.config.update({'delay': 0.02, 'max_urls': 50, 'max_depth': 3,
                               'respect_robots': False, 'discover_sitemaps': True})
        started = time.time()
        ok, message = crawler.start_crawl(f'http://127.0.0.1:{site}/')
        latency = time.time() - started
        assert ok, message

        deadline = time.time() + 60
        while crawler.is_running and time.time() < deadline:
            time.sleep(0.1)
        urls = {r['url'] for r in crawler.crawl_results}

        result('sitemap: start_crawl returns immediately',
               latency < 0.5, f'{latency * 1000:.0f}ms')
        result('sitemap: crawl waits for slow discovery',
               f'http://127.0.0.1:{site}/only-in-sitemap.html' in urls)
    finally:
        a.shutdown()


def test_max_urls_counts_pages_not_images():
    """Synthesized image rows must not consume the crawl budget."""
    site = BASE_PORT + 5
    routes = {'/': html(''.join(f'<img src="/img{i}.png">' for i in range(30))
                        + ''.join(f'<a href="/p{i}.html">page</a>' for i in range(10)))}
    for i in range(30):
        routes[f'/img{i}.png'] = png()
    for i in range(10):
        routes[f'/p{i}.html'] = html(f'<p>page {i}</p><a href="/">home</a>')

    a = serve(make_handler(routes), site)
    try:
        limit, concurrency = 5, 5
        crawler = crawl(f'http://127.0.0.1:{site}/', max_urls=limit, concurrency=concurrency)
        pages = [r for r in crawler.crawl_results
                 if (r.get('content_type') or '').startswith('text/html')]
        # The submit loop fills every worker slot before rechecking the budget,
        # so a crawl may overshoot by up to `concurrency` pages. What must not
        # happen is image rows eating the budget, which used to leave a single
        # real page crawled no matter how high the limit was.
        result('max_urls: budgets fetched pages, not image rows',
               limit <= len(pages) <= limit + concurrency,
               f'{len(pages)} pages, {len(crawler.crawl_results)} rows total')
        result('max_urls: image rows still captured',
               len(crawler.crawl_results) > len(pages))
    finally:
        a.shutdown()


def test_event_ordering_under_polling():
    """The journal stays consistent while a client polls mid-crawl."""
    site = BASE_PORT + 6
    routes = {'/': html(''.join(f'<a href="/p{i}.html">p</a>' for i in range(40)))}
    for i in range(40):
        routes[f'/p{i}.html'] = html(
            f'<img src="/i{i}.png">'
            f'<a href="/p{(i + 1) % 40}.html">next</a><a href="/">home</a>')
        routes[f'/i{i}.png'] = png()

    a = serve(make_handler(routes), site)
    try:
        crawler = WebCrawler()
        crawler.config.update({'delay': 0.0, 'concurrency': 8, 'max_urls': 40,
                               'max_depth': 3, 'respect_robots': False,
                               'discover_sitemaps': False})
        problems = []
        seen_urls, seen_links = set(), set()
        cursor = {'seq': 0}

        def poll():
            """Mirror what the browser client does on every poll."""
            while crawler.is_running or cursor['seq'] < len(crawler.event_log._events):
                _, events, latest, _ = crawler.event_log.events_since(
                    cursor['seq'], crawler.event_log.epoch)
                cursor['seq'] = latest
                for event in events:
                    kind, data = event['kind'], event['data']
                    if kind == 'url':
                        if data['url'] in seen_urls:
                            problems.append(('duplicate url', data['url']))
                        seen_urls.add(data['url'])
                    elif kind == 'url_update':
                        if data['url'] not in seen_urls:
                            problems.append(('url_update before url', data['url']))
                    elif kind == 'link':
                        key = data['source_url'] + '|' + data['target_url']
                        if key in seen_links:
                            problems.append(('duplicate link', key))
                        seen_links.add(key)
                    elif kind == 'link_update':
                        key = data['source_url'] + '|' + data['target_url']
                        if key not in seen_links:
                            problems.append(('link_update before link', key))
                # this is the call the status route makes, and it emits events
                crawler.get_status_light()
                time.sleep(0.05)

        ok, message = crawler.start_crawl(f'http://127.0.0.1:{site}/')
        assert ok, message
        poller = threading.Thread(target=poll, daemon=True)
        poller.start()

        deadline = time.time() + 90
        while crawler.is_running and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(1.5)  # let the poller drain the tail

        result('events: no ordering violations under concurrent polling',
               not problems, f'{len(problems)} found: {problems[:3]}')
        result('events: replayed client state matches the crawler',
               seen_urls == {r['url'] for r in crawler.crawl_results},
               f'{len(seen_urls)} client rows vs {len(crawler.crawl_results)} crawler rows')
    finally:
        a.shutdown()


def test_discovered_counts_image_rows():
    """Issue #94: the discovered counter ignored synthesized image rows."""
    site = BASE_PORT + 7
    routes = {'/': html(''.join(f'<img src="/i{i}.png">' for i in range(6))
                        + '<a href="/p1.html">p</a>'),
              '/p1.html': html('<p>page</p>')}
    for i in range(6):
        routes[f'/i{i}.png'] = png()

    a = serve(make_handler(routes), site)
    try:
        crawler = crawl(f'http://127.0.0.1:{site}/')
        status = crawler.get_status_light()
        discovered = status['stats']['discovered']
        crawled = status['stats']['crawled']
        rows = len(crawler.crawl_results)

        result('discovered counts every row, images included',
               discovered >= rows,
               f'discovered={discovered} crawled={crawled} rows={rows}')
        result('discovered is never behind crawled',
               discovered >= crawled, f'{discovered} vs {crawled}')
        result('image rows were actually synthesized',
               rows > 2, f'{rows} rows')
    finally:
        a.shutdown()


def test_js_response_time_excludes_render_wait():
    """Issue #93: response_time included js_wait_time, flagging every page."""
    if not _playwright_available():
        result('js response time excludes the render wait', True,
               'skipped, playwright not installed')
        return

    site = BASE_PORT + 8
    a = serve(make_handler({'/': html('<h1>fast</h1>')}), site)
    try:
        wait = 3
        crawler = crawl(f'http://127.0.0.1:{site}/', max_urls=1, enable_javascript=True,
                        js_wait_time=wait, js_max_concurrent_pages=1, timeout=180)
        pages = [r for r in crawler.crawl_results
                 if (r.get('content_type') or '').startswith('text/html')]
        if not pages:
            result('js response time excludes the render wait', False, 'no page crawled')
            return

        page = pages[0]
        response_ms = page.get('response_time') or 0
        render_ms = page.get('render_time') or 0

        result('response_time excludes the render wait',
               response_ms < wait * 1000, f'{response_ms}ms with a {wait}s wait')
        result('response_time stays under the slow threshold for a fast page',
               response_ms < 3000, f'{response_ms}ms')
        result('render_time is reported separately and includes the wait',
               render_ms >= wait * 1000, f'{render_ms}ms')

        from src.core.issue_detector import IssueDetector
        detector = IssueDetector([])
        detector.detect_issues(page)
        slow = [i for i in detector.detected_issues
                if i.get('issue') == 'Slow Response Time']
        result('a fast page is not flagged as slow',
               not slow, str(slow[:1]))
    finally:
        a.shutdown()


def test_duplicate_detection_is_linear():
    """A site of N near-identical pages (suburb "doorway" pages) used to hold
    the crawl in "finishing up" for minutes and produce N² duplicate issues
    (700k rows for 1,000 pages), locking SQLite while they were saved. It must
    finish promptly with exactly one issue per page."""
    from collections import Counter
    from src.core.issue_detector import IssueDetector

    site = BASE_PORT + 9
    count = 60
    routes = {'/': html(''.join(f'<a href="/area-{i}/">{i}</a>' for i in range(count)))}
    for i in range(count):
        routes[f'/area-{i}/'] = (
            f'<html><head><title>Asbestos Removal Area{i} | Get a Free Quote Today!</title>'
            f'<meta name="description" content="Proudly known as the best Asbestos Removal '
            f'experts in Area{i}! Enjoy peace of mind."></head>'
            f'<body><h1>Asbestos Removal Area{i}</h1><p>{"word " * 300}</p></body></html>')
    a = serve(make_handler(routes), site)
    try:
        started = time.time()
        crawler = crawl(f'http://127.0.0.1:{site}/', max_urls=count + 1,
                        enable_duplication_check=True, duplication_threshold=0.85)
        elapsed = time.time() - started
        dupes = [i for i in crawler.issue_detector.get_issues()
                 if i.get('issue') == 'Duplicate Content Detected']
        per_url = Counter(i['url'] for i in dupes)
        result('one duplicate issue per templated page',
               len(dupes) == count and per_url and max(per_url.values()) == 1,
               f'{len(dupes)} issues for {count} pages')
        result('each issue counts the other templated pages',
               bool(dupes) and all(f'{count - 1} similar pages' in i['details'] for i in dupes),
               dupes[0]['details'][:100] if dupes else 'no issues')
        result('the unrelated index page is not flagged',
               f'http://127.0.0.1:{site}/' not in per_url)
        result('crawl finished promptly', elapsed < 60, f'{elapsed:.1f}s')
    finally:
        a.shutdown()

    # Scale check on the detector alone: 1,500 templated pages used to take
    # ~10 minutes of pairwise SequenceMatcher calls.
    pages = [{'url': f'https://x.au/p{i}/', 'status_code': 200, 'content_type': 'text/html',
              'title': f'Asbestos Removal Area{i} | Get a Free Quote Today!',
              'meta_description': f'Proudly known as the best Asbestos Removal experts in Area{i}!',
              'h1': f'Asbestos Removal Area{i}', 'word_count': 1000 + i % 9} for i in range(1500)]
    detector = IssueDetector()
    started = time.time()
    detector.detect_duplication_issues(pages, 0.85)
    elapsed = time.time() - started
    result('1,500 templated pages produce 1,500 issues quickly',
           len(detector.get_issues()) == 1500 and elapsed < 30 and not detector.duplication_truncated,
           f'{len(detector.get_issues())} issues in {elapsed:.1f}s')


def test_export_formats_apply_to_every_data_type():
    """The format picked in Settings must apply to URLs, links AND issues.
    Links/issues used to fall back to CSV for XML, and "Excel (XLSX)" was
    offered in the UI but never implemented, so it silently produced CSV."""
    import base64
    import json
    import types
    import xml.etree.ElementTree as ET
    from io import BytesIO

    os.environ.setdefault('LOCAL_MODE', 'true')
    import main as app_module
    from openpyxl import load_workbook
    from src.core.issue_detector import IssueDetector

    urls = [{'url': 'https://e.au/', 'status_code': 200, 'title': 'Home', 'h2': ['a', 'b']},
            {'url': 'https://e.au/p', 'status_code': 404, 'title': 'Gone', 'h2': []}]
    links = [{'source_url': 'https://e.au/', 'target_url': 'https://e.au/p', 'anchor_text': 'p',
              'is_internal': True, 'target_domain': 'e.au', 'target_status': 404, 'placement': 'body'}]
    issues = [{'url': 'https://e.au/p', 'type': 'error', 'category': 'HTTP', 'issue': 'Not Found',
               'details': '404'}]
    formats = (('csv', 'text/csv'), ('json', 'application/json'),
               ('xml', 'application/xml'), ('xlsx', app_module.XLSX_MIMETYPE))

    def parses(fmt, data, expect_rows):
        if fmt == 'xlsx':
            rows = list(load_workbook(BytesIO(data)).active.iter_rows(values_only=True))
            return len(rows) == expect_rows + 1
        if fmt == 'xml':
            root = ET.fromstring(data)
            return len(root[0]) == expect_rows
        if fmt == 'json':
            return len(json.loads(data)['data']) == expect_rows
        return data.decode().count('\n') == expect_rows + 1

    client = app_module.app.test_client()
    with client.session_transaction() as s:
        s['user_id'] = 1
        s['username'] = 'fixture'
        s['tier'] = 'admin'

    # Streaming endpoint (active or loaded crawl): seed this session's crawler.
    client.get('/api/crawl_status?stats_only=1')
    with client.session_transaction() as s:
        crawler = app_module.crawler_instances[s['session_id']]['crawler']
    crawler.crawl_results = urls
    crawler.issue_detector = IssueDetector()
    crawler.issue_detector.detected_issues = list(issues)
    crawler.link_manager = types.SimpleNamespace(all_links=[dict(l) for l in links])
    for data_type, expect_rows in (('urls', 2), ('links', 1), ('issues', 1)):
        for fmt, mimetype in formats:
            resp = client.get(f'/api/export_stream?format={fmt}&type={data_type}&fields=url,title,h2')
            disposition = resp.headers.get('Content-Disposition', '')
            ok = (resp.status_code == 200 and resp.mimetype == mimetype
                  and disposition.endswith('.' + fmt) and parses(fmt, resp.data, expect_rows))
            result(f'streaming {data_type} export honours {fmt}', ok,
                   f'{resp.status_code} {resp.mimetype} {disposition}')

    # Legacy endpoint (crawl loaded from a file, data lives in the browser).
    for fmt, mimetype in formats:
        resp = client.post('/api/export_data', json={
            'format': fmt, 'fields': ['url', 'title', 'links_detailed', 'issues_detected'],
            'localData': {'urls': urls, 'links': links, 'issues': issues}})
        body = resp.get_json() or {}
        files = body.get('files') or []
        ok = body.get('success') and len(files) == 3 and all(
            f['mimetype'] == mimetype and f['filename'].endswith('.' + fmt) for f in files)
        if ok and fmt == 'xlsx':
            ok = all(f.get('encoding') == 'base64'
                     and parses('xlsx', base64.b64decode(f['content']), 1 if 'export' not in f['filename'] else 2)
                     for f in files)
        result(f'legacy export honours {fmt} for every file', bool(ok),
               ', '.join(f['filename'] for f in files) if files else str(body)[:120])


def test_empty_alt_is_not_missing_alt():
    """Issue #95: alt="" is correct for decorative images, not a defect."""
    site = BASE_PORT + 11
    page = html('<img src="/a.png" alt="A hand holding a crawler report">'
                '<img src="/b.png" alt="">'
                '<img src="/c.png">')
    routes = {'/': page}
    for name in ('a', 'b', 'c'):
        routes[f'/{name}.png'] = png()

    a = serve(make_handler(routes), site)
    try:
        crawler = crawl(f'http://127.0.0.1:{site}/')
        root = next((r for r in crawler.crawl_results
                     if r['url'].rstrip('/').endswith(str(site))), None)
        if root is None:
            root = next(r for r in crawler.crawl_results
                        if (r.get('content_type') or '').startswith('text/html'))

        images = {img['src'].rsplit('/', 1)[-1]: img for img in root.get('images', [])}
        result('alt extraction keeps all three images',
               len(images) == 3, str(sorted(images)))

        result('described image records its alt',
               images['a.png'].get('alt') == 'A hand holding a crawler report'
               and images['a.png'].get('has_alt') is True)
        result('decorative image is marked as having an alt',
               images['b.png'].get('alt') == '' and images['b.png'].get('has_alt') is True)
        result('image with no attribute is marked as missing',
               images['c.png'].get('has_alt') is False)

        from src.core.issue_detector import IssueDetector
        detector = IssueDetector([])
        detector.detect_issues(root)
        alt_issues = [i for i in detector.detected_issues
                      if i.get('issue') == 'Images Without Alt Text']

        result('exactly one image is reported, not two',
               len(alt_issues) == 1 and '1 of 3' in alt_issues[0]['details'],
               alt_issues[0]['details'] if alt_issues else 'no issue raised')
        result('the decorative image is called out as fine',
               bool(alt_issues) and 'decorative' in alt_issues[0]['details'],
               alt_issues[0]['details'] if alt_issues else '')

        # a page where every image is correctly marked must raise nothing
        clean = dict(root)
        clean['images'] = [images['a.png'], images['b.png']]
        detector.detected_issues = []
        detector.detect_issues(clean)
        result('correct markup raises no alt warning at all',
               not [i for i in detector.detected_issues
                    if i.get('issue') == 'Images Without Alt Text'])
    finally:
        a.shutdown()


def test_crawl_delay_is_honoured():
    """The delay setting must space out page fetches without JS too."""
    site = BASE_PORT + 12
    stamps = []
    pages = {'/': html(''.join(f'<a href="/p{i}">p{i}</a>' for i in range(9)))}
    pages.update({f'/p{i}': html('leaf') for i in range(9)})

    class Timed(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.command == 'GET':
                stamps.append(time.time())
            body = pages.get(self.path, 'not found').encode()
            self.send_response(200 if self.path in pages else 404)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            if self.command == 'GET':
                self.wfile.write(body)

        do_HEAD = do_GET

    srv = serve(Timed, site)
    try:
        crawler = crawl(f'http://127.0.0.1:{site}/', delay=0.5, concurrency=5)
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        result('delay: every page was fetched', len(crawler.crawl_results) == 10,
               f'{len(crawler.crawl_results)} rows')
        result('delay: fetches spaced by the configured 0.5s', min(gaps) >= 0.45,
               f'smallest gap {min(gaps):.3f}s over {len(stamps)} GETs')
    finally:
        srv.shutdown()


def test_head_checks_honour_crawl_delay():
    """Image and external link HEAD checks hit the site too, so they must
    wait under the same delay as page fetches rather than run 5 at once."""
    site = BASE_PORT + 24
    stamps = []
    routes = {'/': html(''.join(f'<img src="/i{i}.png">' for i in range(6)))}
    routes.update({f'/i{i}.png': png() for i in range(6)})

    class Timed(make_handler(routes)):
        def do_GET(self):
            if self.path.endswith('.png'):
                stamps.append(time.time())
            super().do_GET()

        do_HEAD = do_GET

    srv = serve(Timed, site)
    try:
        crawl(f'http://127.0.0.1:{site}/', delay=0.3)
        # Measured over the whole run: the server notes when it handles a
        # request, which jitters under load, while the spacing is on sending
        span = max(stamps) - min(stamps) if stamps else 0
        result('delay: every image was HEAD-checked', len(stamps) == 6, f'{len(stamps)} requests')
        result('delay: HEAD checks spaced by the configured 0.3s', span >= 5 * 0.3 * 0.9,
               f'6 checks took {span:.3f}s')
    finally:
        srv.shutdown()


def test_list_mode_fetches_only_the_list():
    """List mode fetches the listed URLs across any number of sites,
    follows no links, skips sitemaps and honours robots.txt."""
    site_a, site_b = BASE_PORT + 13, BASE_PORT + 14
    a_hits, b_hits = [], []
    a = serve(make_handler({
        '/robots.txt': 'User-agent: *\nDisallow: /private\n',
        '/a': html('<a href="/b">b</a><a href="/c">c</a><img src="/i.png">'),
        '/b': html('never listed'),
        '/c': html('<a href="/b">b</a>'),
        '/private': html('secret'),
        '/i.png': png(),
    }, hits=a_hits), site_a)
    b = serve(make_handler({
        '/x': html(f'<a href="http://127.0.0.1:{site_a}/b">b</a>'),
    }, hits=b_hits), site_b)
    base_a, base_b = f'http://127.0.0.1:{site_a}', f'http://127.0.0.1:{site_b}'
    listed = [f'{base_a}/a', f'{base_a}/c', f'{base_b}/x', f'{base_a}/a',
              '', f'{base_a}/private', f'{base_a}/missing']
    try:
        crawler = crawl(listed[0], url_list=listed, respect_robots=True,
                        discover_sitemaps=True, max_depth=4)
        rows = {r['url']: r for r in crawler.crawl_results}
        expected = {f'{base_a}/a', f'{base_a}/c', f'{base_b}/x',
                    f'{base_a}/private', f'{base_a}/missing'}
        result('list: one row per listed URL, duplicates and blanks dropped',
               set(rows) == expected and len(crawler.crawl_results) == 5,
               str(sorted(rows)))
        result('list: links are recorded but never followed',
               'GET /b' not in a_hits
               and any(l['target_url'].endswith('/b') for l in crawler.link_manager.all_links),
               str(a_hits))
        result('list: pages on a second site are crawled too',
               rows.get(f'{base_b}/x', {}).get('status_code') == 200)
        result('list: sitemap discovery is skipped',
               all('sitemap' not in h for h in a_hits + b_hits), str(a_hits))
        private = rows.get(f'{base_a}/private', {})
        result('list: robots.txt disallowed URL is reported, not fetched',
               private.get('error_type') == 'blocked_by_robots'
               and 'GET /private' not in a_hits, str(private.get('error_type')))
        result('list: broken listed URL reports its status',
               rows.get(f'{base_a}/missing', {}).get('status_code') == 404)
        result('list: crawl is flagged as list mode in the config snapshot',
               crawler.config.get('list_mode') is True)

        empty = WebCrawler()
        ok, message = empty.start_crawl('', url_list=['', '   '])
        result('list: an empty list is rejected', not ok, message)
    finally:
        a.shutdown()
        b.shutdown()


def test_custom_extraction():
    """CSS and XPath rules pull values from every page, show up as one
    export column each, and bad selectors are refused when saving."""
    os.environ.setdefault('LOCAL_MODE', 'true')
    import main as app_module
    from src.settings_manager import SettingsManager

    site = BASE_PORT + 15
    product = html(
        '<h1 class="name">Blue <em>Mug</em></h1>'
        '<span class="price" data-currency="EUR"> 9.50 </span>'
        '<ul><li class="tag">kitchen</li><li class="tag">gift</li></ul>'
        '<a href="/other">other</a>')
    srv = serve(make_handler({'/': product, '/other': html('<p>no product</p>')}), site)
    rules = [
        {'name': 'Name', 'type': 'css', 'selector': 'h1.name', 'mode': 'text'},
        {'name': 'Name HTML', 'type': 'css', 'selector': 'h1.name', 'mode': 'inner_html'},
        {'name': 'Currency', 'type': 'xpath', 'mode': 'attribute', 'attribute': 'data-currency',
         'selector': '//span[@class="price"]'},
        {'name': 'Price', 'type': 'xpath', 'selector': 'normalize-space(//span[@class="price"])'},
        {'name': 'Tags', 'type': 'xpath', 'selector': '//li[@class="tag"]/text()'},
        {'name': 'Tag count', 'type': 'xpath', 'selector': 'count(//li[@class="tag"])'},
    ]
    try:
        crawler = crawl(f'http://127.0.0.1:{site}/', custom_extractors=rules)
        rows = {r['url'].rsplit('/', 1)[-1]: r for r in crawler.crawl_results}
        got = rows.get('', {}).get('custom_extraction', {})
        want = {'Name': ['Blue Mug'], 'Name HTML': ['Blue <em>Mug</em>'],
                'Currency': ['EUR'], 'Price': ['9.50'], 'Tags': ['kitchen', 'gift'],
                'Tag count': ['2']}
        result('extract: css and xpath rules return the expected values', got == want, str(got))
        other = rows.get('other', {}).get('custom_extraction', {})
        result('extract: a page without matches gets empty lists, not errors',
               other.get('Name') == [] and other.get('Tag count') == ['0'], str(other))

        flat, fields = app_module.flatten_custom_extraction(
            crawler.crawl_results, ['url', 'custom_extraction', 'title'])
        result('extract: export gets one column per extractor, in rule order',
               fields == ['url', 'extract_name', 'extract_name_html', 'extract_currency',
                          'extract_price', 'extract_tags', 'extract_tag_count', 'title'],
               str(fields))
        home = next(r for r in flat if r['url'].endswith(f'{site}/'))
        result('extract: multiple matches are joined in tabular exports',
               home['extract_tags'] == 'kitchen | gift', home['extract_tags'])

        manager = SettingsManager(tier='admin')
        settings = manager.get_settings()
        settings['customExtractors'] = [{'name': 'Bad', 'type': 'xpath', 'selector': '//div['}]
        ok, message = manager.save_settings(settings)
        result('extract: an invalid XPath is refused with its name',
               not ok and '"Bad"' in message, message)
        settings['customExtractors'] = rules
        ok, message = manager.save_settings(settings)
        result('extract: valid rules save', ok, message)
    finally:
        srv.shutdown()


def test_ngram_analyzer():
    """N-grams count body text, headings, title, inlink anchors and alt text."""
    from src.core.ngram_analyzer import NgramAnalyzer

    urls = [
        {
            'url': 'http://example.com/',
            'body_text': 'broken links are broken links',
            'heading_texts': ['broken links'],
            'title': 'broken links guide',
        },
        {
            'url': 'http://example.com/other',
            'body_text': 'broken link',
            'heading_texts': [],
            'title': 'other',
        },
    ]
    links = [
        {'target_url': 'http://example.com/', 'anchor_text': 'broken links', 'anchor_alt': ''},
        {'target_url': 'http://example.com/', 'anchor_text': '', 'anchor_alt': 'broken links image'},
    ]

    rows = NgramAnalyzer().aggregate(urls, links, ['http://example.com/'], 2)
    row = next(r for r in rows if r['gram'] == 'broken links')
    result('ngrams: body, headings, title, anchor and alt counts',
           row['body'] == 2 and row['headings'] == 1 and row['title'] == 1
           and row['inlinks_anchor'] == 1 and row['inlinks_alt'] == 1,
           str(row))
    result('ngrams: unlinked body occurrences subtract anchor text',
           row['body_unlinked'] == 1, str(row['body_unlinked']))
    result('ngrams: density uses body-text total',
           row['density'] == 50.0, str(row['density']))
    result('ngrams: selected URL changes the result set',
           any(r['gram'] == 'broken link' for r in
               NgramAnalyzer().aggregate(urls, links, ['http://example.com/other'], 2)))


def test_ngram_extraction():
    """The crawler stores body text, headings, and image-anchor alt text."""
    from src.core.ngram_analyzer import NgramAnalyzer

    site = BASE_PORT + 20
    base = f'http://127.0.0.1:{site}'
    srv = serve(make_handler({
        '/': (
            '<html><head><title>Broken links guide</title></head><body>'
            '<h1>Broken links</h1>'
            '<p>broken links are broken links</p>'
            '<a href="/other">other</a>'
            '<a href="/alt">alt</a>'
            '</body></html>'
        ),
        '/other': html('<a href="/">broken links</a>'),
        '/alt': html('<a href="/"><img alt="broken links image" src="/pic.png"></a>'),
        '/pic.png': png(),
    }), site)

    try:
        crawler = crawl(base + '/')
        home = next(r for r in crawler.crawl_results if r['url'] == base + '/')
        result('ngrams: crawler stores body text', 'broken links' in home.get('body_text', ''))
        result('ngrams: crawler stores heading text',
               home.get('heading_texts') == ['Broken links'], str(home.get('heading_texts')))

        alt_link = next(
            l for l in crawler.link_manager.all_links
            if l.get('target_url') == base + '/' and l.get('anchor_alt')
        )
        result('ngrams: image-only anchor records alt text',
               alt_link.get('anchor_alt') == 'broken links image',
               str(alt_link.get('anchor_alt')))

        rows = NgramAnalyzer().aggregate(
            crawler.crawl_results, crawler.link_manager.all_links, [home['url']], 2
        )
        row = next(r for r in rows if r['gram'] == 'broken links')
        result('ngrams: crawler text feeds analyzer counts',
               row['body'] == 3 and row['headings'] == 1 and row['title'] == 1
               and row['inlinks_anchor'] == 1 and row['inlinks_alt'] == 1,
               str(row))
        result('ngrams: crawler unlinked count',
               row['body_unlinked'] == 2, str(row['body_unlinked']))
    finally:
        srv.shutdown()


def test_self_hosted_accounts_without_email():
    """Discussion #100: on a self-hosted server without SMTP, a registered
    account sat unverified on the guest tier forever, with a login message
    telling the owner to wait for an admin that didn't exist."""
    import tempfile
    import manage
    from src import auth_db, crawl_db, email_service

    saved = (auth_db.DB_FILE, crawl_db.DB_FILE, email_service.SMTP_USER, email_service.SMTP_PASSWORD)
    tmp = tempfile.TemporaryDirectory()
    try:
        # Placeholder values from .env.example are "not configured".
        email_service.SMTP_USER, email_service.SMTP_PASSWORD = 'your-email@gmail.com', 'your-app-password'
        placeholders_off = not email_service.is_email_configured()
        email_service.SMTP_USER, email_service.SMTP_PASSWORD = 'me@example.com', 'hunter22'
        real_on = email_service.is_email_configured()
        email_service.SMTP_USER, email_service.SMTP_PASSWORD = '', ''
        result('placeholder SMTP values count as not configured', placeholders_off and real_on)

        def fresh_db(name):
            auth_db.DB_FILE = crawl_db.DB_FILE = os.path.join(tmp.name, name)
            auth_db.init_db()

        def row(username):
            with auth_db.get_db() as conn:
                return conn.execute('SELECT verified, tier FROM users WHERE username = ?',
                                    (username,)).fetchone()

        # A fresh install that once ran in local mode: the synthetic
        # local@localhost admin must not count as "already has an admin".
        fresh_db('fresh.db')
        with auth_db.get_db() as conn:
            conn.execute("INSERT INTO users (username, email, password_hash, verified, tier) "
                         "VALUES ('local', 'local@localhost', 'x', 1, 'admin')")
        ok, _, owner_id = auth_db.create_user('owner', 'owner@example.com', 'password123')
        claimed = ok and auth_db.claim_first_admin(owner_id)
        r = row('owner')
        result('first account becomes a verified admin',
               claimed and r['verified'] == 1 and r['tier'] == 'admin', str(dict(r)))

        ok, msg, user = auth_db.authenticate_user('owner', 'password123', email_configured=False)
        result('first admin can log in', ok and user['tier'] == 'admin', msg)

        _, _, second_id = auth_db.create_user('second', 'second@example.com', 'password123')
        second_claimed = auth_db.claim_first_admin(second_id)
        ok, msg, _ = auth_db.authenticate_user('second', 'password123', email_configured=False)
        result('later accounts are not promoted and get an honest message',
               not second_claimed and not ok and msg == auth_db.UNVERIFIED_NO_EMAIL_MESSAGE
               and 'admin approval' not in msg, msg)

        manage.main(['approve', 'second'])
        ok, msg, user = auth_db.authenticate_user('second', 'password123', email_configured=False)
        result('manage.py approve lets the account log in as tier user',
               ok and user['tier'] == 'user', msg)

        # An install that registered before this fix: the owner's account is
        # unverified with no admin anywhere. Logging in claims admin.
        fresh_db('stuck.db')
        auth_db.create_user('stuck', 'stuck@example.com', 'password123')
        ok, msg, user = auth_db.authenticate_user('stuck', 'password123', email_configured=False)
        r = row('stuck')
        result('existing stuck account claims admin on login',
               ok and user['tier'] == 'admin' and r['verified'] == 1, msg)

        # Servers that verify by email are unaffected.
        fresh_db('smtp.db')
        auth_db.create_user('mailer', 'mailer@example.com', 'password123')
        ok, msg, _ = auth_db.authenticate_user('mailer', 'password123', email_configured=True)
        r = row('mailer')
        result('with SMTP, unverified accounts are told to check email and stay unverified',
               not ok and msg == auth_db.UNVERIFIED_EMAIL_MESSAGE and r['verified'] == 0, msg)

        # Two registrations racing for the empty admin seat: exactly one wins.
        fresh_db('race.db')
        ids = [auth_db.create_user(f'racer{i}', f'racer{i}@example.com', 'password123')[2]
               for i in range(8)]
        wins = []
        threads = [threading.Thread(target=lambda uid=uid: wins.append(auth_db.claim_first_admin(uid)))
                   for uid in ids]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        with auth_db.get_db() as conn:
            admins = conn.execute("SELECT count(*) FROM users WHERE tier = 'admin'").fetchone()[0]
        result('concurrent registrations produce exactly one admin',
               wins.count(True) == 1 and admins == 1, f'{wins.count(True)} claims, {admins} admins')
    finally:
        auth_db.DB_FILE, crawl_db.DB_FILE, email_service.SMTP_USER, email_service.SMTP_PASSWORD = saved
        tmp.cleanup()


def _page(title, body='', head=''):
    return f'<html><head><title>{title}</title>{head}</head><body>{body}</body></html>'


def _analysis_site(port, external_port):
    """Routes for the site-wide analysis fixtures. Returned as a dict so a
    test can change the site between two crawls."""
    links = ''.join(f'<a href="{p}">{p}</a>' for p in (
        '/a', '/b', '/dup1', '/dup2', '/noindex-hdr', '/canon', '/canon2', '/canon-target',
        '/redir1', '/redir-bad', '/loop1', '/broken', '/multi-h1'))
    dup_head = '<meta name="description" content="The same description on two pages">'
    return {
        '/': _page('Home', '<h1>Home</h1>' + links
                   + f'<a href="http://127.0.0.1:{external_port}/gone">gone</a>'),
        '/a': _page('Page A', '<h1>A</h1><a href="/">home</a>'),
        '/b': _page('Page B', '<h1>B</h1><a href="/a">a</a>'),
        '/dup1': _page('Same Title Here', '<h1>Same H1</h1>', dup_head),
        '/dup2': _page('Same Title Here', '<h1>Same H1</h1>', dup_head),
        '/noindex-hdr': {'body': _page('Header Noindex', '<h1>N</h1>'),
                         'headers': {'X-Robots-Tag': 'googlebot: noindex'}},
        '/canon': _page('Canon', '<h1>C</h1>', '<link rel="canonical" href="/canon-target">'),
        '/canon2': _page('Canon Two', '<h1>C2</h1>', '<link rel="canonical" href="/canon">'),
        '/redir1': (301, '/redir2'),
        '/redir2': (301, '/a'),
        '/redir-bad': (301, '/nowhere'),
        '/loop1': (302, '/loop2'),
        '/loop2': (302, '/loop1'),
        '/multi-h1': _page('Multi', '<h1>One</h1><h1>Two</h1>'),
        '/orphan': _page('Orphan', '<h1>O</h1>'),
        '/sitemap.xml': ('<?xml version="1.0" encoding="UTF-8"?>'
                         '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                         + ''.join(f'<url><loc>http://127.0.0.1:{port}{p}</loc></url>'
                                   for p in ('/', '/a', '/orphan', '/noindex-hdr', '/redir1'))
                         + '</urlset>'),
    }


def test_site_wide_analysis():
    """Screaming Frog style crawl analysis: indexability (incl. X-Robots-Tag),
    duplicate title/meta/H1, redirect chains and loops, inlinks and Link
    Score, broken-link sources, canonical and sitemap checks."""
    from collections import Counter

    site, external = BASE_PORT + 16, BASE_PORT + 17
    a = serve(make_handler(_analysis_site(site, external)), site)
    b = serve(make_handler({}), external)
    base = f'http://127.0.0.1:{site}'
    try:
        crawler = crawl(base + '/', discover_sitemaps=True)
        rows = {r['url']: r for r in crawler.crawl_results}
        issues = crawler.issue_detector.get_issues()

        def has(path, name, contains=''):
            return any(i['url'] == base + path and i['issue'] == name and contains in i['details']
                       for i in issues)

        def flagged(name):
            return sorted(i['url'].replace(base, '') for i in issues if i['issue'] == name)

        def index_of(path):
            r = rows.get(base + path, {})
            return r.get('indexability'), r.get('indexability_status')

        result('indexability: plain page is indexable', index_of('/a') == ('Indexable', ''),
               str(index_of('/a')))
        result('indexability: X-Robots-Tag noindex is read',
               index_of('/noindex-hdr') == ('Non-Indexable', 'noindex (X-Robots-Tag)'),
               str(index_of('/noindex-hdr')))
        result('indexability: canonicalised, redirected and 404 pages',
               index_of('/canon')[1] == 'Canonicalised' and index_of('/redir1')[1] == 'Redirected'
               and index_of('/broken')[1] == 'Client Error',
               f"{index_of('/canon')} {index_of('/redir1')} {index_of('/broken')}")
        result('X-Robots-Tag noindex raises the noindex issue',
               has('/noindex-hdr', 'Noindex Tag Present', 'X-Robots-Tag'))

        result('duplicate title: exactly the two pages sharing it',
               flagged('Duplicate Title') == ['/dup1', '/dup2'], str(flagged('Duplicate Title')))
        result('duplicate meta description and H1 are reported too',
               flagged('Duplicate Meta Description') == ['/dup1', '/dup2']
               and flagged('Duplicate H1') == ['/dup1', '/dup2'],
               f"{flagged('Duplicate Meta Description')} {flagged('Duplicate H1')}")
        result('multiple H1 tags', flagged('Multiple H1 Tags') == ['/multi-h1']
               and rows[base + '/multi-h1'].get('h1_count') == 2, str(flagged('Multiple H1 Tags')))

        result('redirect chain of two hops', has('/redir1', 'Redirect Chain', '2 hops'),
               str(flagged('Redirect Chain')))
        result('redirect to a broken URL', flagged('Redirect to Broken URL') == ['/redir-bad'],
               str(flagged('Redirect to Broken URL')))
        result('redirect loop', flagged('Redirect Loop') == ['/loop1'], str(flagged('Redirect Loop')))

        # /canon-target, /broken and /redir-bad end in 404, /loop1 never answers
        result('broken internal links reported on the linking page',
               flagged('Broken Internal Links') == ['/'] and has('/', 'Broken Internal Links', '4 links'),
               next((i['details'] for i in issues if i['issue'] == 'Broken Internal Links'), 'none'))
        result('broken external links reported on the linking page',
               has('/', 'Broken External Links', '/gone'), str(flagged('Broken External Links')))
        result('internal links to redirects reported on the linking page',
               has('/', 'Internal Links to Redirects', '/redir1'))

        result('canonical pointing at a 404', flagged('Canonical Points to Non-Indexable URL') == ['/canon'],
               str(flagged('Canonical Points to Non-Indexable URL')))
        result('canonical chain', flagged('Canonical Chain') == ['/canon2'], str(flagged('Canonical Chain')))

        inlinks_a = rows[base + '/a'].get('inlinks')
        result('unique inlinks counted (redirect rows pass on no links)',
               inlinks_a == 2 and rows[base + '/'].get('inlinks') == 1,
               f"/a={inlinks_a} /={rows[base + '/'].get('inlinks')}")
        scores = [r.get('link_score') for r in rows.values()
                  if r.get('is_internal') and r.get('link_score') is not None]
        result('link score is 0-100 and favours better linked pages',
               scores and max(scores) == 100 and min(scores) >= 0
               and rows[base + '/a']['link_score'] > rows[base + '/multi-h1']['link_score'],
               f"/a={rows[base + '/a'].get('link_score')} /multi-h1={rows[base + '/multi-h1'].get('link_score')}")

        result('sitemap membership recorded',
               rows[base + '/'].get('in_sitemap') is True and rows[base + '/b'].get('in_sitemap') is False)
        result('orphan page found from the sitemap only', flagged('Orphan Page (Sitemap Only)') == ['/orphan'],
               str(flagged('Orphan Page (Sitemap Only)')))
        result('non-indexable URLs in the sitemap',
               flagged('Non-Indexable URL in Sitemap') == ['/noindex-hdr', '/redir1'],
               str(flagged('Non-Indexable URL in Sitemap')))
        result('indexable pages missing from the sitemap include /b',
               '/b' in flagged('Indexable Page Not in Sitemap')
               and '/a' not in flagged('Indexable Page Not in Sitemap'))

        repeated = [k for k, n in Counter((i['url'], i['issue']) for i in issues).items() if n > 1]
        result('no issue repeated for the same URL', not repeated, str(repeated[:3]))

        # Journal: analysis results go out as small patches, never for a
        # row the client has not been sent
        sent, bad, patches = set(), [], 0
        for event in crawler.event_log._events:
            if event['kind'] == 'url':
                sent.add(event['data']['url'])
            elif event['kind'] == 'url_patch':
                patches += 1
                if event['data']['url'] not in sent:
                    bad.append(event['data']['url'])
        result('analysis patches follow their rows in the journal', patches > 0 and not bad,
               f'{patches} patches, {len(bad)} orphaned')

        # Redirects not followed: chains and loops traced through the rows
        listed = [base + p for p in ('/redir1', '/redir2', '/a', '/loop1', '/loop2',
                                     '/redir-bad', '/nowhere')]
        crawler = crawl(base + '/', url_list=listed, follow_redirects=False)
        issues = crawler.issue_detector.get_issues()
        result('unfollowed: chain traced through the 3xx rows', has('/redir1', 'Redirect Chain', '2 hops'),
               str(flagged('Redirect Chain')))
        result('unfollowed: loop traced through the 3xx rows',
               flagged('Redirect Loop') == ['/loop1', '/loop2'], str(flagged('Redirect Loop')))
        result('unfollowed: redirect ending in a 404',
               flagged('Redirect to Broken URL') == ['/redir-bad'], str(flagged('Redirect to Broken URL')))
    finally:
        a.shutdown()
        b.shutdown()


def test_crawl_analysis_scales_linearly():
    """The end-of-crawl analysis must not hold a large crawl in "finishing
    up": 20,000 pages and ~200,000 links, all templated alike."""
    from src.core.crawl_analysis import CrawlAnalyzer

    count = 20000
    rows = [{'url': f'https://x.au/p{i}', 'status_code': 200, 'content_type': 'text/html',
             'is_internal': True, 'title': f'Product {i % 500}', 'meta_description': 'Same for all',
             'h1': f'Product {i}', 'canonical_url': f'https://x.au/p{i}'} for i in range(count)]
    links = []
    for i in range(count):
        for step in (1, 7, 31, 101, 499, 997, 1999, 4999, 9973, 13):
            links.append({'source_url': f'https://x.au/p{i}', 'target_url': f'https://x.au/p{(i + step) % count}',
                          'is_internal': True, 'placement': 'body', 'target_status': 200})
    started = time.time()
    analyzer = CrawlAnalyzer()
    patches, issues = analyzer.analyze(rows, links, sitemap_urls={f'https://x.au/p{i}' for i in range(0, count, 2)},
                                       start_url='https://x.au/p0')
    elapsed = time.time() - started
    # ~2s on a laptop; an O(group²) slip (examples listed per duplicate
    # page) once made this 27s
    result('20k pages / 200k links analysed quickly', elapsed < 10 and not analyzer.link_score_truncated,
           f'{elapsed:.1f}s, {len(patches)} patches, {len(issues)} issues')
    per_page = sum(1 for i in issues if i['issue'] == 'Duplicate Meta Description')
    result('one duplicate issue per page, not per pair', per_page == count, f'{per_page}')


def test_analysis_persists_and_crawls_compare():
    """Analysis fields survive a save and reload, and two saved crawls of a
    site can be compared through the API."""
    import tempfile
    os.environ.setdefault('LOCAL_MODE', 'true')
    import main as app_module
    from src import auth_db, crawl_db

    site, external = BASE_PORT + 18, BASE_PORT + 19
    routes = _analysis_site(site, external)
    a = serve(make_handler(routes), site)
    b = serve(make_handler({}), external)
    base = f'http://127.0.0.1:{site}'
    saved = (auth_db.DB_FILE, crawl_db.DB_FILE)
    tmp = tempfile.TemporaryDirectory()
    try:
        auth_db.DB_FILE = crawl_db.DB_FILE = os.path.join(tmp.name, 'compare.db')
        auth_db.init_db()

        def saved_crawl():
            crawler = WebCrawler()
            crawler.config.update({
                'delay': 0.02, 'concurrency': 5, 'max_urls': 200, 'max_depth': 4,
                'crawl_external': False, 'discover_sitemaps': True, 'respect_robots': False})
            # Save every row as it arrives, so rows are in SQLite before the
            # analysis runs and only the end-of-crawl UPDATE can fill it in
            crawler.batch_save_size = 1
            ok, message = crawler.start_crawl(base + '/', user_id=1, session_id='fixture-session')
            assert ok, message
            deadline = time.time() + 120
            while crawler.is_running and time.time() < deadline:
                time.sleep(0.1)
            return crawler

        first = saved_crawl()
        loaded = {r['url']: r for r in crawl_db.load_crawled_urls(first.crawl_id)}
        page_a = loaded.get(base + '/a', {})
        result('reloaded rows keep indexability, inlinks, link score, sitemap flag',
               page_a.get('indexability') == 'Indexable' and page_a.get('inlinks') == 2
               and isinstance(page_a.get('link_score'), int) and page_a.get('in_sitemap') is True,
               str({k: page_a.get(k) for k in ('indexability', 'inlinks', 'link_score', 'in_sitemap')}))
        result('reloaded rows keep X-Robots-Tag and the final linked_from',
               loaded.get(base + '/noindex-hdr', {}).get('x_robots_tag') == 'googlebot: noindex'
               and sorted(page_a.get('linked_from') or []) == sorted([base + '/', base + '/b']),
               str(page_a.get('linked_from')))

        # The site changes: a page goes, one appears, a title changes, a page
        # turns noindex and the homepage gains a broken link
        routes['/'] = routes['/'].replace('<a href="/b">/b</a>', '<a href="/new">/new</a>'
                                           '<a href="/also-broken">x</a>')
        routes['/new'] = _page('New Page', '<h1>New</h1>')
        routes['/a'] = _page('Page A Renamed', '<h1>A</h1><a href="/">home</a>')
        routes['/multi-h1'] = _page('Multi', '<h1>One</h1>', '<meta name="robots" content="noindex">')
        second = saved_crawl()

        client = app_module.app.test_client()
        with client.session_transaction() as s:
            s['user_id'] = 1
            s['username'] = 'fixture'
            s['tier'] = 'admin'
        resp = client.get(f'/api/crawls/compare?previous={first.crawl_id}&current={second.crawl_id}')
        data = resp.get_json() or {}
        changes = data.get('changes') or []

        def changed(kind, path):
            return [c for c in changes if c['change'] == kind and c['url'] == base + path]

        result('compare: added and removed URLs',
               bool(changed('added', '/new')) and bool(changed('removed', '/b')),
               str(data.get('summary', data.get('error'))))
        title = changed('title', '/a')
        result('compare: title change with both values',
               bool(title) and title[0]['previous'] == 'Page A' and title[0]['current'] == 'Page A Renamed',
               str(title))
        result('compare: indexability change',
               any(c['current'].startswith('Non-Indexable (noindex)') for c in changed('indexability', '/multi-h1')),
               str(changed('indexability', '/multi-h1')))
        result('compare: new issue on an existing URL',
               any(c['current'] == 'Noindex Tag Present' for c in changed('new_issue', '/multi-h1')),
               str(changed('new_issue', '/multi-h1')))
        result('compare: resolved issue on an existing URL',
               any(c['previous'] == 'Multiple H1 Tags' for c in changed('resolved_issue', '/multi-h1')))
        result('compare: issue totals per issue name',
               any(i['issue'] == 'Noindex Tag Present' and i['delta'] == 1
                   for i in data.get('issue_changes') or []))
        result('compare: unchanged pages produce no rows', not [c for c in changes
                                                               if c['url'] == base + '/dup1'])

        csv_resp = client.get(f'/api/crawls/compare?previous={first.crawl_id}'
                              f'&current={second.crawl_id}&format=csv')
        lines = csv_resp.data.decode().strip().splitlines()
        result('compare: CSV has a header and one line per change',
               csv_resp.status_code == 200 and lines[0] == 'url,change,previous,current'
               and len(lines) == data.get('total_changes', -1) + 1, f'{len(lines)} lines')

        with client.session_transaction() as s:
            s['user_id'] = 2
        denied = client.get(f'/api/crawls/compare?previous={first.crawl_id}&current={second.crawl_id}')
        result("compare: another user's crawls are refused", denied.status_code == 403,
               str(denied.status_code))

        # Resuming a crawl whose analysis already ran recomputes the
        # site-wide issues instead of saving them a second time
        from collections import Counter
        before = Counter((i['url'], i['issue']) for i in crawl_db.load_crawl_issues(second.crawl_id))
        crawl_db.set_crawl_status(second.crawl_id, 'paused')
        resumed = WebCrawler()
        ok, message = resumed.resume_from_database(second.crawl_id, user_id=1)
        deadline = time.time() + 120
        while ok and resumed.is_running and time.time() < deadline:
            time.sleep(0.1)
        after = Counter((i['url'], i['issue']) for i in crawl_db.load_crawl_issues(second.crawl_id))
        repeated = [k for k, n in after.items() if n > 1 and before.get(k, 0) < n]
        result('resume: site-wide issues are recomputed, not duplicated',
               ok and not repeated and after[(base + '/', 'Broken Internal Links')] == 1,
               message if not ok else str(repeated[:3]))
    finally:
        auth_db.DB_FILE, crawl_db.DB_FILE = saved
        a.shutdown()
        b.shutdown()
        tmp.cleanup()


def test_hostile_input_regressions():
    """Bugs found by fuzzing the crawler and the analysis with malformed input."""
    import tempfile
    from src.crawler import _header_text
    from src.core.crawl_analysis import CrawlAnalyzer, indexability
    from src.core.crawl_compare import compare_crawls
    from src import auth_db, crawl_db

    site = BASE_PORT + 20
    base = f'http://127.0.0.1:{site}'
    routes = {
        '/': html('<a href="http://[bad/">bad</a><a href="/after">after</a>'
                  '<a href="/bad-location">r</a><a href="/nocontent">n</a><a href="/jscanon">j</a>'),
        '/after': html('after'),
        '/bad-location': (302, 'http://[bad/x'),
        '/jscanon': '<html><head><title>J</title><link rel="canonical" href="javascript:void(0)"></head></html>',
        '/sitemap.xml': ('<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                         '<url><loc>http://[bad</loc></url>'
                         f'<url><loc>{base}/listed-only</loc></url></urlset>'),
        '/listed-only': html('listed'),
    }

    class NoContent(make_handler(routes)):
        def do_GET(self):
            if self.path == '/nocontent':
                self.send_response(204)
                self.end_headers()
                return
            super().do_GET()
        do_HEAD = do_GET

    srv = serve(NoContent, site)
    try:
        crawler = crawl(base + '/', follow_redirects=False, discover_sitemaps=True)
        rows = {r['url']: r for r in crawler.crawl_results}
        home = rows.get(base + '/', {})
        result('a malformed href does not turn the page into a failed fetch',
               home.get('status_code') == 200 and base + '/after' in rows,
               f"{home.get('status_code')} {home.get('error')}")
        bad = rows.get(base + '/bad-location', {})
        result('a malformed Location is kept, not turned into an error row',
               bad.get('status_code') == 302 and bad.get('redirect_target') == 'http://[bad/x',
               f"{bad.get('status_code')} {bad.get('error')}")
        result('204 No Content is not indexable',
               rows.get(base + '/nocontent', {}).get('indexability_status') == 'Non-200 Status (204)')
        result('a javascript: canonical does not canonicalise the page',
               rows.get(base + '/jscanon', {}).get('indexability') == 'Indexable')
        result('a malformed sitemap <loc> does not stop the rest being queued',
               base + '/listed-only' in rows and all(u.startswith('http') for u in crawler.sitemap_urls),
               str(sorted(crawler.sitemap_urls)))
    finally:
        srv.shutdown()

    result('UTF-8 header bytes are decoded as UTF-8', _header_text('nÃ¶index') == 'nöindex'
           and _header_text('noindex') == 'noindex' and _header_text('ü') == 'ü')

    def scores(n, edges):
        rows = [{'url': f'https://x.au/{i}', 'status_code': 200, 'content_type': 'text/html',
                 'is_internal': True} for i in range(n)]
        links = [{'source_url': f'https://x.au/{a}', 'target_url': f'https://x.au/{b}',
                  'is_internal': True, 'placement': 'body'} for a, b in edges]
        CrawlAnalyzer().analyze(rows, links)
        return [r['link_score'] for r in rows]
    complete = scores(7, [(a, b) for a in range(7) for b in range(7) if a != b])
    result('equally linked pages share one Link Score, not 0', set(complete) == {100}, str(complete))

    try:
        compare_crawls([{'url': 'https://x.au/a'}], [{'url': 'https://x.au/a'}, {'url': None}],
                       [('https://x.au/a', None, None)], [('https://x.au/a', 'X', 'error')])
        result('compare tolerates NULL issue names and URL-less rows', True)
    except Exception as e:
        result('compare tolerates NULL issue names and URL-less rows', False, repr(e))

    result('indexability of a row with no status is "No Response"',
           indexability({'url': 'https://x.au/', 'status_code': None}) == ('Non-Indexable', 'No Response'))

    saved = (auth_db.DB_FILE, crawl_db.DB_FILE)
    tmp = tempfile.TemporaryDirectory()
    try:
        auth_db.DB_FILE = crawl_db.DB_FILE = os.path.join(tmp.name, 'corrupt.db')
        auth_db.init_db()
        cid = crawl_db.create_crawl(1, 's', 'https://x.au', 'x.au', {})
        crawl_db.save_url_batch(cid, [{'url': f'https://x.au/{i}', 'status_code': 200} for i in range(3)])
        with crawl_db.get_db() as conn:
            conn.execute("UPDATE crawled_urls SET analysis = 'null' WHERE url = 'https://x.au/0'")
            conn.execute("""UPDATE crawled_urls SET analysis = '{"url": "https://evil/"}' WHERE url = 'https://x.au/1'""")
        loaded = crawl_db.load_crawled_urls(cid)
        result('a corrupt analysis value loses nothing and overrides nothing',
               sorted(r['url'] for r in loaded) == ['https://x.au/0', 'https://x.au/1', 'https://x.au/2'],
               str([r['url'] for r in loaded]))
    finally:
        auth_db.DB_FILE, crawl_db.DB_FILE = saved
        tmp.cleanup()


def test_canonicals_and_titles():
    """Multiple and conflicting canonicals (HTML tags and Link headers), and
    title counting that skips embedded documents/graphics."""
    site = BASE_PORT + 21
    base = f'http://127.0.0.1:{site}'

    def canon(*hrefs, rel='canonical'):
        return ''.join(f'<link rel="{rel}" href="{h}">' for h in hrefs)

    pages = {
        '/same': _page('Same', head=canon('/same', f'{base}/same')),
        '/conflict': _page('Conflict', head=canon('/a', '/b')),
        '/mixed': {'body': _page('Mixed', head=canon('/a')),
                   'headers': {'Link': f'<{base}/b>; rel="canonical"'}},
        '/header-only': {'body': _page('Header only'),
                         'headers': {'Link': f'<{base}/a>; rel="canonical", <{base}/x.css>; rel="preload"'}},
        '/junk-first': _page('Junk first', head=canon('', '/a')),
        '/case': _page('Case', head=canon('/a', rel='CANONICAL') + canon('/a', rel='alternate canonical')),
        '/twohead': '<html><head><title>One</title></head><head><title>Two</title></head><body></body></html>',
        '/embedded': _page('Real', '<svg><title>icon</title></svg><object><title>obj</title></object>'
                                   '<iframe><title>frame</title></iframe>'),
        # <embed> is a void element: nothing can be inside it, so a title
        # written after it is an ordinary (second) title, in browsers too
        '/after-embed': _page('Real', '<embed src="x.swf"><title>stray</title>'),
        '/svg-only': '<html><head></head><body><svg><title>icon</title></svg></body></html>',
        '/a': _page('A'), '/b': _page('B'),
    }
    pages['/'] = _page('Home', ''.join(f'<a href="{p}">{p}</a>' for p in pages))
    srv = serve(make_handler(pages), site)
    try:
        crawler = crawl(base + '/')
        rows = {r['url'].replace(base, ''): r for r in crawler.crawl_results}
        issues = crawler.issue_detector.get_issues()

        def flagged(name):
            return sorted(i['url'].replace(base, '') for i in issues if i['issue'] == name)

        result('same URL declared twice: info, page stays indexable',
               flagged('Multiple Canonical Tags') == ['/case', '/junk-first', '/same']
               and rows['/same']['indexability'] == 'Indexable',
               str(flagged('Multiple Canonical Tags')))
        result('conflicting tags, and tag vs Link header, are errors',
               flagged('Conflicting Canonicals') == ['/conflict', '/mixed'],
               str(flagged('Conflicting Canonicals')))
        result('conflicting canonicals are ignored, as search engines do',
               rows['/conflict']['indexability'] == 'Indexable'
               and '/conflict' not in flagged('Canonical URL Different'),
               str((rows['/conflict']['indexability'], rows['/conflict']['indexability_status'])))
        result('Link header canonical is used when the HTML has none',
               rows['/header-only'].get('canonical_url') == f'{base}/a'
               and rows['/header-only']['indexability_status'] == 'Canonicalised'
               and '/header-only' not in flagged('Missing Canonical URL')
               and rows['/mixed'].get('canonical_header') == f'{base}/b',
               str(rows['/header-only'].get('canonical_url')))
        result('an empty href among canonicals defers to the valid one',
               rows['/junk-first']['indexability_status'] == 'Canonicalised')
        result('rel is matched case-insensitively and as a token list',
               rows['/case'].get('canonical_count') == 2)

        result('titles in a second <head> count', rows['/twohead'].get('title_count') == 2
               and '/twohead' in flagged('Multiple Title Tags'))
        result('titles inside svg, object and iframe do not count',
               rows['/embedded'].get('title_count') == 1 and rows['/embedded']['title'] == 'Real',
               str(rows['/embedded'].get('title_count')))
        result('a title after a (void) <embed> is a real second title',
               rows['/after-embed'].get('title_count') == 2)
        result('an SVG title is not the page title',
               rows['/svg-only']['title'] == '' and '/svg-only' in flagged('Missing Title Tag'))
    finally:
        srv.shutdown()


def test_headless_crawl_saves_the_same_rows_without_holding_them():
    """A headless crawl (an API client that reads results from the database)
    must save exactly what a normal crawl saves, analysis included, while
    holding no links, source pages, journal or issues in memory: holding every
    link is what grew large crawls past 10 GB until the process was killed.

    Also pins a bug in normal crawls: a link saved before its target was
    crawled kept a null target_status in the database, because the backfill
    only reached the in-memory copy.
    """
    import json
    import tempfile
    from collections import Counter
    from src import auth_db, crawl_db

    site, external = BASE_PORT + 22, BASE_PORT + 23
    a = serve(make_handler(_analysis_site(site, external)), site)
    b = serve(make_handler({}), external)
    base = f'http://127.0.0.1:{site}'
    saved = (auth_db.DB_FILE, crawl_db.DB_FILE)
    tmp = tempfile.TemporaryDirectory()
    try:
        auth_db.DB_FILE = crawl_db.DB_FILE = os.path.join(tmp.name, 'headless.db')
        auth_db.init_db()

        def saved_crawl(headless):
            crawler = WebCrawler()
            crawler.config.update({
                'delay': 0.02, 'concurrency': 1, 'max_urls': 200, 'max_depth': 4,
                'crawl_external': False, 'discover_sitemaps': True, 'respect_robots': False})
            # Save every row as it arrives, so links reach SQLite before
            # their targets are crawled
            crawler.batch_save_size = 1
            ok, message = crawler.start_crawl(base + '/', user_id=1, session_id='fixture-session',
                                              headless=headless)
            assert ok, message
            deadline = time.time() + 120
            while crawler.is_running and time.time() < deadline:
                time.sleep(0.1)
            assert not crawler.is_running, 'crawl did not finish within timeout'

            with crawl_db.get_db() as conn:
                links = {(r['source_url'], r['target_url']): r['target_status'] for r in conn.execute(
                    'SELECT source_url, target_url, target_status FROM crawl_links WHERE crawl_id = ?',
                    (crawler.crawl_id,))}
                rows = {r['url']: (sorted(json.loads(r['linked_from'] or '[]')),
                                   json.loads(r['analysis'] or '{}')) for r in conn.execute(
                    'SELECT url, linked_from, analysis FROM crawled_urls WHERE crawl_id = ?',
                    (crawler.crawl_id,))}
                issues = Counter((r['url'], r['issue']) for r in conn.execute(
                    'SELECT url, issue FROM crawl_issues WHERE crawl_id = ?', (crawler.crawl_id,)))
                unfilled = conn.execute('''
                    SELECT COUNT(*) FROM crawl_links l
                    WHERE l.crawl_id = ? AND l.target_status IS NULL AND EXISTS (
                        SELECT 1 FROM crawled_urls u WHERE u.crawl_id = l.crawl_id
                        AND u.url = l.target_url AND u.status_code IS NOT NULL)
                ''', (crawler.crawl_id,)).fetchone()[0]
            return crawler, links, rows, issues, unfilled

        _, links, rows, issues, unfilled = saved_crawl(headless=False)
        result('saved links carry the status of targets crawled after them', unfilled == 0,
               f'{unfilled} links saved without a known target status')
        result('a link to a broken page is saved with its status',
               links.get((base + '/', base + '/broken')) == 404,
               str(links.get((base + '/', base + '/broken'))))

        crawler, h_links, h_rows, h_issues, h_unfilled = saved_crawl(headless=True)
        result('headless crawl saves the same links and statuses', h_links == links and h_unfilled == 0,
               f'{len(h_links)} links vs {len(links)}, {h_unfilled} unfilled')
        mismatched = sorted(url for url in set(rows) | set(h_rows) if rows.get(url) != h_rows.get(url))
        result('headless crawl saves the same linked_from and analysis for every row', not mismatched,
               ', '.join(mismatched[:5]))
        result('headless crawl saves the same issues', h_issues == issues,
               f'only normal: {dict(issues - h_issues)}, only headless: {dict(h_issues - issues)}')

        lm = crawler.link_manager
        held = (len(lm.all_links), len(lm.links_set), len(lm.source_pages),
                len(crawler.event_log._events), len(crawler.issue_detector.detected_issues))
        result('headless crawl holds no links, source pages, journal or issues',
               held == (0, 0, 0, 0, 0), f'links, link keys, source pages, events, issues = {held}')
        extra = set().union(*(r.keys() for r in crawler.crawl_results)) - WebCrawler.SLIM_RESULT_FIELDS
        result('headless crawl keeps only the row fields the end-of-crawl steps read',
               not extra, ', '.join(sorted(extra)))
    finally:
        a.shutdown()
        b.shutdown()
        auth_db.DB_FILE, crawl_db.DB_FILE = saved
        tmp.cleanup()


def test_saved_row_completion_is_linear():
    """Completing link statuses and rebuilding linked_from at the end of a
    crawl were single correlated UPDATEs on which SQLite chose the wrong
    index, scanning every URL per link and every link per URL. A crawl of
    55,000 URLs ran for a day holding the write lock, so every other write
    failed with "database is locked". Both must stay linear in the crawl and
    give the same answers."""
    import json
    import random
    import tempfile
    from src import crawl_db

    saved = crawl_db.DB_FILE
    tmp = tempfile.TemporaryDirectory()
    try:
        crawl_db.DB_FILE = os.path.join(tmp.name, 'scale.db')
        crawl_db.init_crawl_tables()
        crawl_id = crawl_db.create_crawl(None, 'fixture-session', 'https://x.au', 'x.au', {})

        pages, nav = 3000, 40
        urls = [f'https://x.au/p{i}/' for i in range(pages)]
        rng = random.Random(7)
        with crawl_db.get_db() as conn:
            conn.executemany(
                'INSERT INTO crawled_urls (crawl_id, url, status_code, linked_from) VALUES (?, ?, ?, ?)',
                [(crawl_id, url, 404 if i % 100 == 0 else 200, '[]') for i, url in enumerate(urls)])
            # Every page links to the navigation pages and a few others, all
            # saved before their targets' statuses were known
            conn.executemany(
                'INSERT INTO crawl_links (crawl_id, source_url, target_url, is_internal, target_status, placement) '
                'VALUES (?, ?, ?, 1, NULL, ?)',
                [(crawl_id, source, target, 'navigation' if j < nav else 'body')
                 for source in urls
                 for j, target in enumerate(urls[:nav] + rng.sample(urls, 10))])

        started = time.time()
        crawl_db.complete_link_statuses(crawl_id)
        crawl_db.rebuild_linked_from(crawl_id)
        elapsed = time.time() - started

        with crawl_db.get_db() as conn:
            unfilled = conn.execute('SELECT COUNT(*) FROM crawl_links WHERE crawl_id = ? AND target_status IS NULL',
                                    (crawl_id,)).fetchone()[0]
            not_404 = conn.execute(
                'SELECT COUNT(*) FROM crawl_links WHERE crawl_id = ? AND target_url = ? AND target_status != 404',
                (crawl_id, urls[0])).fetchone()[0]
            home_sources = json.loads(conn.execute(
                'SELECT linked_from FROM crawled_urls WHERE crawl_id = ? AND url = ?',
                (crawl_id, urls[0])).fetchone()[0])

        result('every saved link gets its target status', unfilled == 0 and not_404 == 0,
               f'{unfilled} unfilled, {not_404} links to the 404 page not marked 404')
        result('linked_from lists every page linking to a URL, in the order found',
               home_sources == urls, f'{len(home_sources)} sources')
        result('completing 150,000 saved links takes seconds, not hours', elapsed < 30, f'{elapsed:.1f}s')
    finally:
        crawl_db.DB_FILE = saved
        tmp.cleanup()
def read_warc(path):
    """(record type, target URI, HTTP headers, body) for every record in a WARC file."""
    from warcio.archiveiterator import ArchiveIterator
    records = []
    with open(path, 'rb') as warc_file:
        for record in ArchiveIterator(warc_file):
            headers = dict(record.http_headers.headers) if record.http_headers else {}
            records.append((record.rec_type, record.rec_headers.get_header('WARC-Target-URI'),
                            headers, record.content_stream().read()))
    return records


def test_warc_archive_appends_across_resume():
    import tempfile
    from src.core.warc_archiver import WarcArchiver
    page_body = b'<html><title>page</title></html>'
    gzip_served_headers = [('Content-Type', 'text/html'), ('Content-Encoding', 'gzip'),
                           ('Transfer-Encoding', 'chunked'), ('Content-Length', '20')]

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'crawl.warc.gz')
        WarcArchiver(path).write_response('http://site.test/', 200, gzip_served_headers, page_body)
        # A resumed crawl builds a new archiver on the same file
        WarcArchiver(path).write_response('http://site.test/next', 404, [('Content-Type', 'text/html')], b'gone')
        records = read_warc(path)

    types = [r[0] for r in records]
    result('warc: one warcinfo first, then one response per write, across a resume',
           types == ['warcinfo', 'response', 'response'], str(types))
    first_headers, first_body = records[1][2], records[1][3]
    result('warc: decoded body is stored as-is, with no encoding headers',
           first_body == page_body and 'Content-Encoding' not in first_headers
           and 'Transfer-Encoding' not in first_headers
           and first_headers.get('Content-Length') == str(len(page_body)), str(first_headers))


def test_warc_archive_survives_concurrent_writes():
    import tempfile
    from src.core.warc_archiver import WarcArchiver
    writer_threads, records_per_thread = 8, 50

    with tempfile.TemporaryDirectory() as tmp:
        archiver = WarcArchiver(os.path.join(tmp, 'crawl.warc.gz'))

        def write_batch(thread_index):
            for i in range(records_per_thread):
                archiver.write_response(f'http://site.test/{thread_index}/{i}', 200, [], f'{thread_index}-{i}'.encode())

        threads = [threading.Thread(target=write_batch, args=(t,)) for t in range(writer_threads)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        responses = [r for r in read_warc(archiver.path) if r[0] == 'response']

    expected = writer_threads * records_per_thread
    bodies_match = all(r[3] == r[1].removeprefix('http://site.test/').replace('/', '-').encode() for r in responses)
    result(f'warc: {expected} records from {writer_threads} threads are all readable and intact',
           len(responses) == expected and bodies_match, f'{len(responses)} records')


def _crawl_into_temp_archive_dir(port, routes, **config):
    """Crawl a fixture site with archives written to a temporary directory.

    Returns the crawler and the archive files found there.
    """
    import tempfile
    import src.crawler as crawler_module
    saved_dir = crawler_module.ARCHIVES_DIR
    site = serve(make_handler(routes), port)
    with tempfile.TemporaryDirectory() as tmp:
        crawler_module.ARCHIVES_DIR = tmp
        try:
            crawler = crawl(f'http://127.0.0.1:{port}/', **config)
        finally:
            crawler_module.ARCHIVES_DIR = saved_dir
            site.shutdown()
        archives = {name: read_warc(os.path.join(tmp, name)) for name in os.listdir(tmp)}
    return crawler, archives


ARCHIVE_SITE = {
    '/': html('<a href="/old">old</a> <a href="/about">about</a>'),
    '/old': (301, '/new'),
    '/new': html('<h1>new home</h1>'),
    '/about': html('<h1>about</h1>'),
}


def test_warc_records_pages_and_redirect_hops():
    port = BASE_PORT + 32
    _, archives = _crawl_into_temp_archive_dir(port, ARCHIVE_SITE, archive_warc=True)
    if len(archives) != 1:
        result('warc: crawl writes one archive with every page and redirect hop', False, f'archives: {list(archives)}')
        return
    records = next(iter(archives.values()))
    base = f'http://127.0.0.1:{port}'
    status_of = {r[1]: r for r in records if r[0] == 'response'}
    expected_pages = {f'{base}/', f'{base}/new', f'{base}/about'}
    redirect = status_of.get(f'{base}/old')
    result('warc: crawl writes one archive with every page and redirect hop',
           records[0][0] == 'warcinfo' and expected_pages <= set(status_of)
           and redirect is not None and redirect[2].get('Location') == '/new',
           f'uris: {sorted(status_of)}')
    about = status_of.get(f'{base}/about')
    result('warc: archived page body is the HTML the site served',
           about is not None and about[3] == ARCHIVE_SITE['/about'].encode(), repr(about[3][:60]) if about else 'missing')


def test_warc_is_off_by_default():
    _, archives = _crawl_into_temp_archive_dir(BASE_PORT + 33, ARCHIVE_SITE)
    result('warc: no archive is written unless archiving is turned on', archives == {}, f'archives: {list(archives)}')


def test_page_requisite_urls_found_in_html():
    from bs4 import BeautifulSoup
    from src.core.page_requisites import page_requisite_urls
    page = '''<html><head>
      <link rel="stylesheet" href="/site.css"><link rel="icon" href="/favicon.ico">
      <link rel="canonical" href="/not-a-requisite"><script src="app.js#v2"></script>
      <style>@import "print.css"; body { background: url('/bg.png') }</style>
    </head><body style="background-image: url(/body.png)">
      <img src="/a.png" srcset="/a-2x.png 2x, /a-3x.png 3x">
      <picture><source srcset="/b.webp 640w"></picture>
      <img src="data:image/png;base64,xyz"><img src="/a.png">
    </body></html>'''
    found = page_requisite_urls(BeautifulSoup(page, 'html.parser'), 'http://site.test/dir/page')
    expected = {f'http://site.test{p}' for p in ('/site.css', '/favicon.ico', '/dir/app.js', '/dir/print.css',
                                                  '/bg.png', '/body.png', '/a.png', '/a-2x.png', '/a-3x.png', '/b.webp')}
    result('requisites: stylesheets, icons, scripts, images, srcset and CSS urls are found once each',
           set(found) == expected and len(found) == len(expected), str(sorted(set(found) ^ expected)))


def test_css_requisite_urls_found_in_stylesheets():
    from src.core.page_requisites import css_requisite_urls
    css = '''@import url("base.css"); @import 'theme.css';
             @font-face { src: url(/fonts/inter.woff2) format("woff2"); }
             .hero { background: url( "img/hero.jpg" ) } .x { background: url(data:image/gif;base64,R0) }'''
    found = css_requisite_urls(css, 'http://cdn.test/css/site.css')
    expected = ['http://cdn.test/css/base.css', 'http://cdn.test/css/theme.css',
                'http://cdn.test/fonts/inter.woff2', 'http://cdn.test/css/img/hero.jpg']
    result('requisites: CSS imports, fonts and images resolve against the stylesheet', found == expected, str(found))


def test_issue_exclusion_pattern_types():
    from src.core.issue_detector import matches_exclusion_pattern
    # (url, pattern, should match)
    cases = [
        ('https://site.test/wp-admin/edit.php', '/wp-admin/*', True),       # path glob, as before
        ('https://site.test/data/feed.json', '*.json', True),               # path glob, as before
        ('https://site.test/wp-admin', '/wp-admin/*', False),
        ('https://site.test/?s=shoes', '?s=*', True),                       # query parameter
        ('https://site.test/page?lang=en&s=x', '?s=*', True),               # ...anywhere in the query
        ('https://site.test/sale', '?s=*', False),
        ('https://what3words.com/a.b.c', 'what3words.com', True),           # bare domain
        ('https://map.what3words.com/x', 'what3words.com', True),           # ...and its subdomains
        ('https://what3words.com.au/', 'what3words.com', False),            # ...but not lookalikes
        ('https://what3words.com/a.b.c', 'https://what3words.com', True),   # scheme is ignored
        ('https://what3words.com/x', 'what3words.com/*', True),             # domain plus path
        ('https://other.test/what3words.com/x', 'what3words.com/*', False),
        ('https://example.com/blog/post', 'example.com/blog/', True),       # prefix without a wildcard
        ('https://example.com/shop', 'example.com/blog/', False),
    ]
    wrong = [(url, pattern) for url, pattern, expected in cases
             if matches_exclusion_pattern(url, pattern) != expected]
    result('issue exclusion: path, query, domain and domain/path patterns match as documented', not wrong, str(wrong))


def test_excluded_link_targets_raise_no_link_issues():
    """Issue #122: excluding what3words.com didn't stop broken-link issues about links to it."""
    site_port, external_port = BASE_PORT + 42, BASE_PORT + 43
    # The same external server under two hostnames: one excluded, one not
    excluded_target = f'http://localhost:{external_port}/gone'
    reported_target = f'http://127.0.0.1:{external_port}/also-gone'
    external = serve(make_handler({}), external_port)
    site = serve(make_handler({
        '/': html(f'<a href="{excluded_target}">w3w</a> <a href="{reported_target}">x</a>'
                  '<a href="/only-excluded">next</a>'),
        '/only-excluded': html(f'<a href="{excluded_target}">w3w</a>'),
    }), site_port)
    try:
        crawler = crawl(f'http://127.0.0.1:{site_port}/', issue_exclusion_patterns=['localhost'])
    finally:
        site.shutdown()
        external.shutdown()
    broken_link_issues = {i['url'].rsplit('/', 1)[-1] or 'home': i['details']
                          for i in crawler.issue_detector.detected_issues if i['issue'] == 'Broken External Links'}
    home = broken_link_issues.get('home', '')
    result('issue exclusion: an excluded link target is left out of broken link issues',
           reported_target in home and excluded_target not in home and 'only-excluded' not in broken_link_issues,
           str(broken_link_issues))


def test_word_count_is_page_content_only():
    from bs4 import BeautifulSoup
    from src.core.seo_extractor import SEOExtractor
    content_words = 'Five real words of content'
    page = f'''<html><head><style>.menu {{ color: red }}</style><title>t</title></head><body>
      <header>Site name and tagline</header>
      <nav><a href="/a">Home</a> <a href="/b">Products and services</a></nav>
      <aside>Related posts sidebar</aside>
      <main><p>{content_words}</p></main>
      <template>Hidden template text</template><noscript>Enable JavaScript please</noscript>
      <script>var menu = "lots of script words";</script>
      <footer>Copyright footer links</footer>
    </body></html>'''
    result_row = {}
    SEOExtractor.extract_basic_seo_data(BeautifulSoup(page, 'html.parser'), result_row)
    expected_words = len(content_words.split())
    result('word count: only page content counts, not scripts, styles, nav, header, footer or aside',
           result_row.get('word_count') == expected_words and result_row.get('body_text') == content_words,
           f"word_count={result_row.get('word_count')} body_text={result_row.get('body_text')!r}")


def test_stylesheet_recognised_by_extension_when_served_generically():
    from src.core.page_requisites import _is_stylesheet
    result('requisites: a .css file sent as application/octet-stream still counts as a stylesheet',
           _is_stylesheet('http://site.test/site.css?v=3', 'application/octet-stream')
           and not _is_stylesheet('http://site.test/logo.png', 'image/png'))


def test_warc_archives_each_page_requisite_once():
    port, cdn_port = BASE_PORT + 34, BASE_PORT + 35
    cdn = f'http://127.0.0.1:{cdn_port}'
    page = ('<link rel="stylesheet" href="/site.css"><script src="/app.js"></script>'
            f'<img src="/logo.png" srcset="/logo-2x.png 2x"><img src="{cdn}/cdn-photo.png">')
    routes = {
        '/': html(page + '<a href="/second">second</a>'),
        '/second': html(page),
        '/site.css': b'@font-face { src: url(/font.woff2) } body { background: url(/bg.png) }',
        '/app.js': b'console.log(1)',
        '/logo.png': png(), '/logo-2x.png': png(), '/bg.png': png(), '/font.woff2': b'wOF2',
    }
    cdn_hits = []
    cdn_site = serve(make_handler({'/cdn-photo.png': png()}, hits=cdn_hits), cdn_port)
    try:
        crawler, archives = _crawl_into_temp_archive_dir(port, routes, archive_warc=True)
        cdn_gets = [hit for hit in cdn_hits if hit.startswith('GET')]
        crawler_without_archive, _ = _crawl_into_temp_archive_dir(port + 2, routes)
    finally:
        cdn_site.shutdown()
    records = next(iter(archives.values()), [])
    base = f'http://127.0.0.1:{port}'
    archived = [r[1] for r in records if r[0] == 'response']
    requisites = [f'{base}{p}' for p in ('/site.css', '/app.js', '/logo.png', '/logo-2x.png', '/bg.png', '/font.woff2')]
    requisites.append(f'{cdn}/cdn-photo.png')

    missing_or_repeated = {u: archived.count(u) for u in requisites if archived.count(u) != 1}
    result('warc: each requisite of two pages is archived exactly once, CDN and CSS fonts included',
           not missing_or_repeated and cdn_gets == ['GET /cdn-photo.png'], f'counts off: {missing_or_repeated}, cdn GETs: {cdn_gets}')

    def crawled_paths(crawler_run, run_port):
        return {(r.get('url') or '').replace(f':{run_port}', ':PORT') for r in crawler_run.crawl_results}
    with_archive, without_archive = crawled_paths(crawler, port), crawled_paths(crawler_without_archive, port + 2)
    result('warc: archiving adds no rows to the crawl results',
           with_archive == without_archive, str(sorted(with_archive ^ without_archive)))


def test_warc_skips_requisites_of_offsite_redirect_targets():
    port, other_port = BASE_PORT + 40, BASE_PORT + 41
    other = f'http://127.0.0.1:{other_port}'
    other_hits = []
    other_site = serve(make_handler({
        '/repo': html('<script src="/heavy.js"></script>'),
        '/heavy.js': b'console.log("off-site")',
    }, hits=other_hits), other_port)
    try:
        _, archives = _crawl_into_temp_archive_dir(port, {
            '/': html('<a href="/app">app</a>'),
            '/app': (301, f'{other}/repo'),
        }, archive_warc=True)
    finally:
        other_site.shutdown()
    archived = [r[1] for r in next(iter(archives.values()), []) if r[0] == 'response']
    result('warc: an off-site redirect target is archived, but not its assets',
           f'{other}/repo' in archived and f'{other}/heavy.js' not in archived
           and 'GET /heavy.js' not in other_hits, f'archived: {archived}')


def test_warc_javascript_mode_archives_what_the_browser_loads():
    if not _playwright_available():
        result('warc js: pages and every network response are archived once', True, 'skipped, playwright not installed')
        return
    port = BASE_PORT + 37
    # The image only exists once the page's JavaScript runs
    page = ('<link rel="stylesheet" href="/site.css">'
            '<script>var i = new Image(); i.src = "/dynamic.png"; document.body.appendChild(i);</script>')
    routes = {
        '/': html('<a href="/second">second</a>' + page),
        '/second': html(page),
        '/site.css': b'body { color: black }',
        '/dynamic.png': png(),
    }
    _, archives = _crawl_into_temp_archive_dir(port, routes, archive_warc=True, enable_javascript=True,
                                               js_wait_time=1, js_max_concurrent_pages=1, timeout=180)
    records = next(iter(archives.values()), [])
    base = f'http://127.0.0.1:{port}'
    archived = [r[1] for r in records if r[0] == 'response']
    expected_once = [f'{base}/', f'{base}/second', f'{base}/site.css', f'{base}/dynamic.png']
    counts = {url: archived.count(url) for url in expected_once}
    result('warc js: pages and every network response are archived once, script-loaded image included',
           all(count == 1 for count in counts.values()), str(counts))


def test_warc_setting_needs_the_javascript_tier():
    from src.settings_manager import SettingsManager

    def archiving_after_save(tier):
        manager = SettingsManager(tier=tier)
        manager.save_settings({**manager.get_settings(), 'archiveWarc': True})
        return manager.get_crawler_config()['archive_warc']

    by_tier = {tier: archiving_after_save(tier) for tier in ('guest', 'user', 'extra', 'admin')}
    result('warc setting: only tiers that can use JavaScript rendering can turn archiving on',
           by_tier == {'guest': False, 'user': False, 'extra': True, 'admin': True}, str(by_tier))


class TempApp:
    """The Flask app on a throwaway database and archive folder, with session-faked clients."""

    def __enter__(self):
        import tempfile
        from src import auth_db, crawl_db
        from src.core import warc_archiver
        self._saved = (auth_db.DB_FILE, crawl_db.DB_FILE, warc_archiver.ARCHIVES_DIR, sys.argv)
        self._tmp = tempfile.TemporaryDirectory()
        auth_db.DB_FILE = crawl_db.DB_FILE = os.path.join(self._tmp.name, 'users.db')
        warc_archiver.ARCHIVES_DIR = os.path.join(self._tmp.name, 'archives')
        sys.argv = ['main.py']
        import main
        auth_db.init_db()  # main may already be imported, with its tables made in another database
        self.app = main.app
        return self

    def client(self, user_id, session_id='session-x', tier='admin'):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['user_id'], sess['username'], sess['tier'] = user_id, 'u', tier
            if session_id is not None:
                sess['session_id'] = session_id
        return client

    def __exit__(self, *exc):
        from src import auth_db, crawl_db
        from src.core import warc_archiver
        auth_db.DB_FILE, crawl_db.DB_FILE, warc_archiver.ARCHIVES_DIR, sys.argv = self._saved
        self._tmp.cleanup()


def test_crawls_are_private_to_their_owner_and_guest_session():
    """Issues #117 and #124: guests skipped the ownership check and could read or delete any crawl."""
    from src import auth_db, crawl_db
    with TempApp() as env:
        _, _, owner_id = auth_db.create_user('owner', 'owner@example.com', 'password123')
        user_crawl = crawl_db.create_crawl(owner_id, 'owner-session', 'https://site.test', 'site.test', {})
        guest_crawl = crawl_db.create_crawl(None, 'guest-a', 'https://other.test', 'other.test', {})

        intruders = {'another guest': env.client(None, 'guest-b', 'guest'),
                     'a guest without a session id': env.client(None, None, 'guest')}
        attempts = [('get', '/api/crawls/{id}'), ('post', '/api/crawls/{id}/load'),
                    ('post', '/api/crawls/{id}/archive'), ('post', '/api/crawls/{id}/resume'),
                    ('get', '/api/crawls/{id}/warc'), ('delete', '/api/crawls/{id}/delete')]
        leaks = []
        for who, client in intruders.items():
            for crawl_id in (user_crawl, guest_crawl):
                for method, path in attempts:
                    status = getattr(client, method)(path.format(id=crawl_id)).status_code
                    if status != 404:
                        leaks.append(f'{who} {method.upper()} {path.format(id=crawl_id)} -> {status}')
        both_still_exist = crawl_db.get_crawl_by_id(user_crawl) and crawl_db.get_crawl_by_id(guest_crawl)
        result("crawls: other guests get 404 on every crawl endpoint and can't delete anything",
               not leaks and bool(both_still_exist), '; '.join(leaks[:6]))

        import main
        saved_limit, main.LOAD_MAX_ROWS = main.LOAD_MAX_ROWS, -1  # every crawl counts as too large
        try:
            stranger = intruders['another guest']
            size_leaks = [f'{method.upper()} {path} -> {status}' for method, path in
                          (('get', f'/api/crawls/{user_crawl}'), ('post', f'/api/crawls/{user_crawl}/load'),
                           ('post', f'/api/crawls/{user_crawl}/resume'))
                          if (status := getattr(stranger, method)(path).status_code) != 404]
        finally:
            main.LOAD_MAX_ROWS = saved_limit
        result("crawls: a stranger gets 404 before the size limit, so a 413 can't reveal a crawl's size",
               not size_leaks, '; '.join(size_leaks))

        owner_sees = env.client(owner_id, 'owner-session').get(f'/api/crawls/{user_crawl}').status_code
        guest_sees_own = env.client(None, 'guest-a', 'guest').get(f'/api/crawls/{guest_crawl}').status_code
        result('crawls: the owner and the guest session that made a crawl can still open it',
               owner_sees == 200 and guest_sees_own == 200, f'owner {owner_sees}, guest {guest_sees_own}')


def test_warc_download_list_and_delete_endpoints():
    from src import auth_db, crawl_db
    from src.core import warc_archiver
    with TempApp() as env:
        _, _, owner_id = auth_db.create_user('owner', 'owner@example.com', 'password123')
        _, _, other_id = auth_db.create_user('other', 'other@example.com', 'password123')
        archived_crawl = crawl_db.create_crawl(owner_id, 'session-a', 'https://site.test', 'site.test', {})
        plain_crawl = crawl_db.create_crawl(owner_id, 'session-b', 'https://site.test', 'site.test', {})
        archive_path = warc_archiver.warc_path_for_crawl(archived_crawl)
        warc_archiver.WarcArchiver(archive_path).write_response('https://site.test/', 200, [], b'<html></html>')
        archive_bytes = open(archive_path, 'rb').read()

        owner, other = env.client(owner_id), env.client(other_id)
        download = owner.get(f'/api/crawls/{archived_crawl}/warc')
        result('warc endpoint: the owner downloads the archive as a .warc.gz attachment',
               download.status_code == 200 and download.data == archive_bytes
               and '.warc.gz' in download.headers.get('Content-Disposition', ''), str(download.status_code))
        result("warc endpoint: another user can't download it",
               other.get(f'/api/crawls/{archived_crawl}/warc').status_code == 404)
        result('warc endpoint: a crawl without an archive answers 404',
               owner.get(f'/api/crawls/{plain_crawl}/warc').status_code == 404)

        listed = {c['id']: c['has_warc'] for c in owner.get('/api/crawls/list').get_json()['crawls']}
        result('warc endpoint: the crawl list says which crawls have an archive',
               listed == {archived_crawl: True, plain_crawl: False}, str(listed))

        owner.delete(f'/api/crawls/{archived_crawl}/delete')
        result('warc endpoint: deleting a crawl deletes its archive', not os.path.exists(archive_path))


# A host that can't resolve: the page only loads if the request really goes through the proxy
PROXY_ONLY_URL = 'http://librecrawl-proxy-test.invalid/'
PROXY_USER, PROXY_PASSWORD = 'crawler', 'p@ss word'
PROXY_PAGE_TITLE = 'Served by the test proxy'


def serve_auth_proxy(port, requested_urls):
    """An HTTP proxy that demands Basic credentials and serves one page for any URL."""
    import base64
    expected = 'Basic ' + base64.b64encode(f'{PROXY_USER}:{PROXY_PASSWORD}'.encode()).decode()
    page = f'<html><head><title>{PROXY_PAGE_TITLE}</title></head><body>ok</body></html>'.encode()

    class Proxy(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def do_GET(self):
            # Browsers only send credentials after a 407 challenge
            if self.headers.get('Proxy-Authorization') != expected:
                self.send_response(407)
                self.send_header('Proxy-Authenticate', 'Basic realm="test"')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            requested_urls.append(self.path)
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(page)))
            self.end_headers()
            self.wfile.write(page)

    return serve(Proxy, port)


def _crawl_through_proxy(port, **config):
    from urllib.parse import quote
    requested_urls = []
    proxy = serve_auth_proxy(port, requested_urls)
    proxy_url = f'http://{quote(PROXY_USER)}:{quote(PROXY_PASSWORD, safe="")}@127.0.0.1:{port}'
    try:
        crawler = crawl(PROXY_ONLY_URL, max_urls=1, enable_proxy=True, proxy_url=proxy_url, **config)
    finally:
        proxy.shutdown()
    page = next((r for r in crawler.crawl_results if r.get('url') == PROXY_ONLY_URL), {})
    return page, requested_urls


def test_proxy_is_used_for_normal_crawling():
    page, requested_urls = _crawl_through_proxy(BASE_PORT + 30)
    result('requests crawl goes through the authenticated proxy',
           page.get('title') == PROXY_PAGE_TITLE and PROXY_ONLY_URL in requested_urls,
           f"title={page.get('title')!r} proxied={requested_urls}")


def test_proxy_is_used_with_javascript_rendering():
    if not _playwright_available():
        result('javascript crawl goes through the authenticated proxy', True,
               'skipped, playwright not installed')
        return
    page, requested_urls = _crawl_through_proxy(BASE_PORT + 31, enable_javascript=True,
                                                js_wait_time=0, js_max_concurrent_pages=1, timeout=180)
    result('javascript crawl goes through the authenticated proxy',
           page.get('title') == PROXY_PAGE_TITLE and PROXY_ONLY_URL in requested_urls,
           f"title={page.get('title')!r} proxied={requested_urls}")


def _playwright_available():
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


def _mock_api_response(payload):
    class Response:
        status_code = 200

        def json(self):
            return payload

    return Response()


def test_dataforseo_client_reads_ranked_keywords():
    from unittest.mock import patch
    from src.dataforseo import DataForSEOTarget, RANKED_KEYWORDS_URL

    target = 'https://site.test/page'
    item = {
        'keyword_data': {
            'keyword': 'seo crawler',
            'keyword_info': {'search_volume': 140},
        },
        'ranked_serp_element': {'serp_item': {
            'rank_absolute': 2,
            'url': target,
            'backlinks_info': {
                'backlinks': 468, 'referring_domains': 150, 'referring_pages': 357,
            },
        }},
    }
    response_payload = {
        'status_code': 20000,
        'tasks': [{
            'status_code': 20000,
            'result': [{'items': [item]}],
        }],
    }
    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs['json'][0]))
        return _mock_api_response(response_payload)

    with patch('src.dataforseo.requests.post', fake_post):
        payload = DataForSEOTarget('login', 'password', keyword_limit=5).enrich(target)

    expected = {
        'target': target,
        'location_code': 2840,
        'language_code': 'en',
        'keywords': [{'keyword': 'seo crawler', 'search_volume': 140, 'rank': 2, 'url': target}],
        'backlinks': 468,
        'referring_domains': 150,
        'referring_pages': 357,
    }
    result('dataforseo: exact URL keywords, volume, rank and backlinks are parsed',
           payload == expected, str(payload))
    result('dataforseo: ranked backlinks avoid a second API request',
           calls == [(RANKED_KEYWORDS_URL, {
               'target': target, 'location_code': 2840, 'language_code': 'en', 'limit': 5,
           })], str(calls))


def test_dataforseo_client_fills_backlinks_without_rankings():
    from unittest.mock import patch
    from src.dataforseo import (
        BACKLINKS_SUMMARY_URL, DataForSEOTarget, RANKED_KEYWORDS_URL,
    )

    target = 'https://site.test/unranked'
    calls = []

    def fake_post(url, **kwargs):
        calls.append(url)
        if url == RANKED_KEYWORDS_URL:
            return _mock_api_response({
                'status_code': 20000,
                'tasks': [{'status_code': 20000, 'result': [{'items': []}]}],
            })
        return _mock_api_response({
            'status_code': 20000,
            'tasks': [{'status_code': 20000, 'result': [{
                'backlinks': 7, 'referring_domains': 3, 'referring_pages': 5,
            }]}],
        })

    with patch('src.dataforseo.requests.post', fake_post):
        payload = DataForSEOTarget('login', 'password').enrich(target)

    result('dataforseo: unranked pages still get target backlink counts',
           payload['keywords'] == [] and payload['backlinks'] == 7
           and payload['referring_domains'] == 3 and payload['referring_pages'] == 5,
           str(payload))
    result('dataforseo: backlink fallback uses the summary endpoint only when needed',
           calls == [RANKED_KEYWORDS_URL, BACKLINKS_SUMMARY_URL], str(calls))


def test_dataforseo_client_allows_page_without_any_results():
    from unittest.mock import patch
    from src.dataforseo import DataForSEOTarget, RANKED_KEYWORDS_URL

    def fake_post(url, **kwargs):
        if url == RANKED_KEYWORDS_URL:
            return _mock_api_response({
                'status_code': 20000,
                'tasks': [{'status_code': 20000, 'result': [{'items': []}]}],
            })
        return _mock_api_response({
            'status_code': 20000,
            'tasks': [{'status_code': 20000, 'result': []}],
        })

    with patch('src.dataforseo.requests.post', fake_post):
        payload = DataForSEOTarget('login', 'password').enrich('https://site.test/unranked')
    result('dataforseo: no rankings and no backlink summary stays empty rather than failing',
           payload['keywords'] == [] and payload['backlinks'] is None
           and payload['referring_domains'] is None, str(payload))


def test_dataforseo_client_keeps_keywords_when_backlinks_fail():
    from unittest.mock import patch
    from src.dataforseo import DataForSEOTarget, RANKED_KEYWORDS_URL

    target = 'https://site.test/page'
    item = {
        'keyword_data': {
            'keyword': 'paid keyword',
            'keyword_info': {'search_volume': 140},
        },
        'ranked_serp_element': {'serp_item': {
            'rank_absolute': 2,
            'url': target,
        }},
    }
    ranked_response = {
        'status_code': 20000,
        'tasks': [{'status_code': 20000, 'result': [{'items': [item]}]}],
    }

    def fake_post(url, **kwargs):
        if url == RANKED_KEYWORDS_URL:
            return _mock_api_response(ranked_response)
        response = _mock_api_response({})
        response.status_code = 500
        return response

    with patch('src.dataforseo.requests.post', fake_post):
        payload = DataForSEOTarget('login', 'password').enrich(target)

    result('dataforseo: backlink failure keeps paid keywords and reports the error',
           payload['keywords'] == [{
               'keyword': 'paid keyword', 'search_volume': 140, 'rank': 2, 'url': target,
           }]
           and payload['backlinks'] is None
           and payload['backlinks_error'] == 'DataForSEO returned HTTP 500',
           str(payload))


def test_dataforseo_endpoint_enriches_only_selected_urls():
    from unittest.mock import patch
    from src import auth_db, crawl_db

    with TempApp() as env:
        _, _, owner_id = auth_db.create_user('dfs-owner', 'dfs@example.com', 'password123')
        crawl_id = crawl_db.create_crawl(
            owner_id, 'dfs-session', 'https://site.test', 'site.test', {})
        rows = [
            {'url': 'https://site.test/', 'status_code': 200, 'is_internal': True},
            {'url': 'https://site.test/private', 'status_code': 200, 'is_internal': True},
        ]
        assert crawl_db.save_url_batch(crawl_id, rows)
        client = env.client(owner_id, 'dfs-session')
        loaded = client.post(f'/api/crawls/{crawl_id}/load')
        assert loaded.status_code == 200, loaded.get_data(as_text=True)
        settings = client.get('/api/get_settings').get_json()['settings']
        settings.update({
            'dataforseoLogin': 'dfs-login',
            'dataforseoPassword': 'dfs-password',
            'dataforseoLanguageCode': 'zh-TW',
        })
        assert client.post('/api/save_settings', json=settings).get_json()['success']

        def fake_enrich(self, target):
            return {
                'target': target,
                'location_code': 2840,
                'language_code': 'zh-TW',
                'keywords': [{'keyword': 'selected', 'search_volume': 12, 'rank': 3, 'url': target}],
                'backlinks': None,
                'referring_domains': None,
                'referring_pages': None,
                'backlinks_error': 'DataForSEO returned HTTP 500',
            }

        with patch('src.dataforseo.DataForSEOTarget.enrich', fake_enrich):
            response = client.post('/api/dataforseo/enrich', json={'urls': [rows[0]['url']]})
        data = response.get_json()
        saved = {row['url']: row for row in crawl_db.load_crawled_urls(crawl_id)}
        selected = saved[rows[0]['url']].get('dataforseo') or {}
        result('dataforseo: enrichment saves only the selected URL row',
               response.status_code == 200 and data.get('updated') == 1
               and selected.get('keywords', [{}])[0].get('keyword') == 'selected'
               and saved[rows[1]['url']].get('dataforseo') is None,
               str(data))
        result('dataforseo: region language codes pass settings and endpoint validation',
               response.status_code == 200 and selected.get('language_code') == 'zh-TW',
               str(data))
        result('dataforseo: backlink failure keeps keywords and reports the URL',
               data.get('updated') == 1
               and data.get('errors') == [{
                   'url': rows[0]['url'], 'error': 'Backlinks: DataForSEO returned HTTP 500',
               }]
               and selected.get('keywords', [{}])[0].get('keyword') == 'selected',
               str(data))
        result('dataforseo: API credentials are not returned or saved in crawl rows',
               'dfs-login' not in response.get_data(as_text=True)
               and 'dfs-password' not in response.get_data(as_text=True)
               and 'dfs-password' not in str(selected), str(selected))


def test_dataforseo_endpoint_validates_batch_and_urls():
    with TempApp() as env:
        client = env.client(1)
        too_many = client.post('/api/dataforseo/enrich', json={
            'urls': [f'https://site.test/{index}' for index in range(11)],
        })
        invalid = client.post('/api/dataforseo/enrich', json={'urls': ['not a URL']})
        non_object = client.post('/api/dataforseo/enrich', json=['not', 'an', 'object'])
        result('dataforseo: batches are capped and malformed targets are rejected',
               too_many.status_code == 400 and invalid.status_code == 400
               and non_object.status_code == 400,
               f'too many {too_many.status_code}, invalid {invalid.status_code}, '
               f'non-object {non_object.status_code}')


def test_dataforseo_export_fields():
    import main

    enrichment = {
        'target': 'https://site.test/',
        'keywords': [{'keyword': 'seo crawler', 'search_volume': 140, 'rank': 2}],
        'backlinks': 42,
        'referring_domains': 6,
        'referring_pages': 9,
    }
    fields = ['url', 'dataforseo', 'dataforseo_backlinks',
              'dataforseo_referring_domains', 'dataforseo_referring_pages']
    rows, fields = main.prepare_url_export(
        [{'url': 'https://site.test/', 'dataforseo': enrichment}], fields, join=True)
    csv_text = main.generate_csv_export(rows, fields)
    json_rows, json_fields = main.prepare_url_export(
        [{'url': 'https://site.test/', 'dataforseo': enrichment}], fields, join=False)
    json_text = main.generate_json_export(json_rows, json_fields)
    result('dataforseo: exports include keywords and backlink columns',
           'dataforseo_backlinks' in csv_text and '42' in csv_text
           and 'seo crawler' in csv_text and '"keywords"' in json_text,
           csv_text[:200])


TESTS = (
    test_cross_domain_redirect,
    test_external_images,
    test_sitemap_discovery_is_async,
    test_max_urls_counts_pages_not_images,
    test_event_ordering_under_polling,
    test_discovered_counts_image_rows,
    test_js_response_time_excludes_render_wait,
    test_duplicate_detection_is_linear,
    test_export_formats_apply_to_every_data_type,
    test_empty_alt_is_not_missing_alt,
    test_crawl_delay_is_honoured,
    test_head_checks_honour_crawl_delay,
    test_list_mode_fetches_only_the_list,
    test_custom_extraction,
    test_ngram_analyzer,
    test_ngram_extraction,
    test_self_hosted_accounts_without_email,
    test_site_wide_analysis,
    test_crawl_analysis_scales_linearly,
    test_analysis_persists_and_crawls_compare,
    test_hostile_input_regressions,
    test_canonicals_and_titles,
    test_headless_crawl_saves_the_same_rows_without_holding_them,
    test_saved_row_completion_is_linear,
    test_proxy_is_used_for_normal_crawling,
    test_proxy_is_used_with_javascript_rendering,
    test_warc_archive_appends_across_resume,
    test_warc_archive_survives_concurrent_writes,
    test_warc_records_pages_and_redirect_hops,
    test_warc_is_off_by_default,
    test_page_requisite_urls_found_in_html,
    test_css_requisite_urls_found_in_stylesheets,
    test_stylesheet_recognised_by_extension_when_served_generically,
    test_word_count_is_page_content_only,
    test_issue_exclusion_pattern_types,
    test_excluded_link_targets_raise_no_link_issues,
    test_warc_archives_each_page_requisite_once,
    test_warc_skips_requisites_of_offsite_redirect_targets,
    test_warc_javascript_mode_archives_what_the_browser_loads,
    test_warc_setting_needs_the_javascript_tier,
    test_warc_download_list_and_delete_endpoints,
    test_crawls_are_private_to_their_owner_and_guest_session,
    test_dataforseo_client_reads_ranked_keywords,
    test_dataforseo_client_fills_backlinks_without_rankings,
    test_dataforseo_client_allows_page_without_any_results,
    test_dataforseo_client_keeps_keywords_when_backlinks_fail,
    test_dataforseo_endpoint_enriches_only_selected_urls,
    test_dataforseo_endpoint_validates_batch_and_urls,
    test_dataforseo_export_fields,
)


def main():
    for test in TESTS:
        print(f'\n{test.__name__}:')
        try:
            test()
        except Exception as exc:  # a raised test is a failed test
            result(test.__name__, False, f'raised {type(exc).__name__}: {exc}')

    print('\n' + '=' * 64)
    print(f'  {len(PASSED)} passed, {len(FAILED)} failed')
    if FAILED:
        print('  failed: ' + ', '.join(FAILED))
    return 1 if FAILED else 0


if __name__ == '__main__':
    sys.exit(main())
