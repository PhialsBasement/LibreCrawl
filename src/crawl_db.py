"""
Crawl data persistence module
Handles database operations for storing and retrieving crawl data
Enables crash recovery and historical crawl access
"""
import sqlite3
import json
import time
from datetime import datetime
from contextlib import contextmanager

# Database file location (same as auth database) - stored in data/ for Docker volume persistence
import os
DB_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'users.db')

# Row fields stored together in the crawled_urls.analysis JSON column rather
# than one column each: indexing directives, tag counts, redirect details and
# the end-of-crawl analysis (inlinks, Link Score, sitemap membership).
ANALYSIS_KEYS = (
    'x_robots_tag', 'title_count', 'meta_description_count', 'h1_count',
    'canonicals', 'canonical_count', 'canonical_header',
    'redirected_to', 'redirect_target',
    'indexability', 'indexability_status',
    'inlinks', 'outlinks', 'link_score', 'in_sitemap',
)


def _load_analysis(text):
    """The analysis column as a dict of known keys. Anything unreadable
    yields {} for that row: one bad value must not lose a whole crawl."""
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {k: value[k] for k in ANALYSIS_KEYS if k in value}


def _analysis_json(url_data):
    values = {k: url_data[k] for k in ANALYSIS_KEYS if url_data.get(k) is not None}
    return json.dumps(values) if values else None

@contextmanager
def get_db():
    """Context manager for database connections"""
    # Wait for a busy database instead of failing immediately: the crawler
    # thread writes batches while request handlers read status and settings,
    # and sqlite's default 5s was not enough during large end-of-crawl saves.
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row  # Return rows as dictionaries
    # Enable foreign-key enforcement so ON DELETE CASCADE actually fires.
    # SQLite defaults to foreign_keys=OFF on every new connection.
    conn.execute('PRAGMA foreign_keys = ON')
    try:
        yield conn
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()

def init_crawl_tables():
    """Initialize crawl persistence tables"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Main crawls table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS crawls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                session_id TEXT NOT NULL,
                base_url TEXT NOT NULL,
                base_domain TEXT,
                status TEXT DEFAULT 'running',

                config_snapshot TEXT,

                urls_discovered INTEGER DEFAULT 0,
                urls_crawled INTEGER DEFAULT 0,
                max_depth_reached INTEGER DEFAULT 0,

                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP,
                last_saved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

                peak_memory_mb REAL,
                estimated_size_mb REAL,

                can_resume BOOLEAN DEFAULT 1,
                resume_checkpoint TEXT,

                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        ''')

        # Crawled URLs table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS crawled_urls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                crawl_id INTEGER NOT NULL,
                url TEXT NOT NULL,

                status_code INTEGER,
                content_type TEXT,
                size INTEGER,
                is_internal BOOLEAN,
                depth INTEGER,

                title TEXT,
                meta_description TEXT,
                h1 TEXT,
                h2 TEXT,
                h3 TEXT,
                word_count INTEGER,
                body_text TEXT,
                heading_texts TEXT,

                canonical_url TEXT,
                lang TEXT,
                charset TEXT,
                viewport TEXT,
                robots TEXT,

                meta_tags TEXT,
                og_tags TEXT,
                twitter_tags TEXT,
                json_ld TEXT,
                analytics TEXT,
                images TEXT,
                hreflang TEXT,
                schema_org TEXT,
                redirects TEXT,
                linked_from TEXT,
                dataforseo TEXT,

                external_links INTEGER,
                internal_links INTEGER,

                response_time REAL,
                javascript_rendered BOOLEAN DEFAULT 0,
                error_type TEXT,

                crawled_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

                FOREIGN KEY (crawl_id) REFERENCES crawls(id) ON DELETE CASCADE
            )
        ''')

        # Migration: add error_type column to existing crawled_urls tables
        try:
            cursor.execute('ALTER TABLE crawled_urls ADD COLUMN error_type TEXT')
        except sqlite3.OperationalError:
            pass  # Column already exists

        # Migration: render_time, kept apart from
        # response_time so the JS render wait is not
        # mistaken for a slow server
        try:
            cursor.execute('ALTER TABLE crawled_urls ADD COLUMN render_time REAL')
        except sqlite3.OperationalError:
            pass  # Column already exists

        # Migration: link_check_only, rows for external links that were only
        # HEAD-checked (not crawled), which the Overview leaves out
        try:
            cursor.execute('ALTER TABLE crawled_urls ADD COLUMN link_check_only BOOLEAN DEFAULT 0')
        except sqlite3.OperationalError:
            pass  # Column already exists

        # Migration: custom_extraction, JSON {rule name: [values]}
        try:
            cursor.execute('ALTER TABLE crawled_urls ADD COLUMN custom_extraction TEXT')
        except sqlite3.OperationalError:
            pass  # Column already exists

        # Migration: text sources for n-gram analysis
        try:
            cursor.execute('ALTER TABLE crawled_urls ADD COLUMN body_text TEXT')
        except sqlite3.OperationalError:
            pass  # Column already exists
        try:
            cursor.execute('ALTER TABLE crawled_urls ADD COLUMN heading_texts TEXT')
        except sqlite3.OperationalError:
            pass  # Column already exists

        # Migration: analysis, JSON of ANALYSIS_KEYS
        try:
            cursor.execute('ALTER TABLE crawled_urls ADD COLUMN analysis TEXT')
        except sqlite3.OperationalError:
            pass  # Column already exists

        # Migration: optional DataForSEO enrichment for selected URLs
        try:
            cursor.execute('ALTER TABLE crawled_urls ADD COLUMN dataforseo TEXT')
        except sqlite3.OperationalError:
            pass  # Column already exists

        # Migration: anchor_alt for image-only inlinks
        try:
            cursor.execute('ALTER TABLE crawl_links ADD COLUMN anchor_alt TEXT')
        except sqlite3.OperationalError:
            pass  # Column already exists

        # Links table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS crawl_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                crawl_id INTEGER NOT NULL,

                source_url TEXT NOT NULL,
                target_url TEXT NOT NULL,
                anchor_text TEXT,
                anchor_alt TEXT,

                is_internal BOOLEAN,
                target_domain TEXT,
                target_status INTEGER,
                placement TEXT,

                discovered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

                FOREIGN KEY (crawl_id) REFERENCES crawls(id) ON DELETE CASCADE
            )
        ''')

        # Issues table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS crawl_issues (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                crawl_id INTEGER NOT NULL,

                url TEXT NOT NULL,
                type TEXT,
                category TEXT,
                issue TEXT,
                details TEXT,

                detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

                FOREIGN KEY (crawl_id) REFERENCES crawls(id) ON DELETE CASCADE
            )
        ''')

        # Queue table for crash recovery
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS crawl_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                crawl_id INTEGER NOT NULL,

                url TEXT NOT NULL,
                depth INTEGER,
                priority INTEGER DEFAULT 0,

                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

                FOREIGN KEY (crawl_id) REFERENCES crawls(id) ON DELETE CASCADE,
                UNIQUE(crawl_id, url)
            )
        ''')

        # Create indexes for performance
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawls_user_status ON crawls(user_id, status)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawls_session ON crawls(session_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawled_urls_crawl ON crawled_urls(crawl_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawled_urls_url ON crawled_urls(crawl_id, url)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawled_urls_status ON crawled_urls(crawl_id, status_code)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawl_links_crawl ON crawl_links(crawl_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawl_links_source ON crawl_links(crawl_id, source_url)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawl_links_target ON crawl_links(crawl_id, target_url)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawl_issues_crawl ON crawl_issues(crawl_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawl_issues_url ON crawl_issues(crawl_id, url)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawl_issues_category ON crawl_issues(crawl_id, category)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_crawl_queue_crawl ON crawl_queue(crawl_id)')

        # One-time cleanup: remove orphan rows left by earlier versions that
        # did not enable foreign_keys, so ON DELETE CASCADE never fired.
        child_tables = ['crawled_urls', 'crawl_links', 'crawl_issues', 'crawl_queue']
        for table in child_tables:
            cursor.execute(f'''
                DELETE FROM {table}
                WHERE NOT EXISTS (
                    SELECT 1 FROM crawls WHERE crawls.id = {table}.crawl_id
                )
            ''')
        orphans_removed = conn.total_changes
        if orphans_removed:
            print(f"Cleaned up orphan rows from previous versions ({orphans_removed} total changes)")

        print("Crawl persistence tables initialized successfully")

def create_crawl(user_id, session_id, base_url, base_domain, config_snapshot):
    """
    Create a new crawl record
    Returns the crawl_id
    """
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO crawls (user_id, session_id, base_url, base_domain, config_snapshot, status)
                VALUES (?, ?, ?, ?, ?, 'running')
            ''', (user_id, session_id, base_url, base_domain, json.dumps(config_snapshot)))

            crawl_id = cursor.lastrowid
            print(f"Created new crawl record: ID={crawl_id}, URL={base_url}")
            return crawl_id
    except Exception as e:
        print(f"Error creating crawl: {e}")
        return None

def update_crawl_stats(crawl_id, discovered=None, crawled=None, max_depth=None, peak_memory_mb=None, estimated_size_mb=None):
    """Update crawl statistics"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()

            updates = []
            params = []

            if discovered is not None:
                updates.append("urls_discovered = ?")
                params.append(discovered)
            if crawled is not None:
                updates.append("urls_crawled = ?")
                params.append(crawled)
            if max_depth is not None:
                updates.append("max_depth_reached = ?")
                params.append(max_depth)
            if peak_memory_mb is not None:
                updates.append("peak_memory_mb = ?")
                params.append(peak_memory_mb)
            if estimated_size_mb is not None:
                updates.append("estimated_size_mb = ?")
                params.append(estimated_size_mb)

            updates.append("last_saved_at = CURRENT_TIMESTAMP")
            params.append(crawl_id)

            query = f"UPDATE crawls SET {', '.join(updates)} WHERE id = ?"
            cursor.execute(query, params)

            return True
    except Exception as e:
        print(f"Error updating crawl stats: {e}")
        return False

def save_url_batch(crawl_id, urls):
    """
    Batch save crawled URLs
    urls: list of URL result dictionaries from crawler
    """
    if not urls:
        return True

    try:
        with get_db() as conn:
            cursor = conn.cursor()

            # Prepare batch insert
            rows = []
            for url_data in urls:
                row = (
                    crawl_id,
                    url_data.get('url'),
                    url_data.get('status_code'),
                    url_data.get('content_type'),
                    url_data.get('size'),
                    url_data.get('is_internal'),
                    url_data.get('depth'),
                    url_data.get('title'),
                    url_data.get('meta_description'),
                    url_data.get('h1'),
                    json.dumps(url_data.get('h2', [])),
                    json.dumps(url_data.get('h3', [])),
                    url_data.get('word_count'),
                    url_data.get('body_text', ''),
                    json.dumps(url_data.get('heading_texts', [])),
                    url_data.get('canonical_url'),
                    url_data.get('lang'),
                    url_data.get('charset'),
                    url_data.get('viewport'),
                    url_data.get('robots'),
                    json.dumps(url_data.get('meta_tags', {})),
                    json.dumps(url_data.get('og_tags', {})),
                    json.dumps(url_data.get('twitter_tags', {})),
                    json.dumps(url_data.get('json_ld', [])),
                    json.dumps(url_data.get('analytics', {})),
                    json.dumps(url_data.get('images', [])),
                    json.dumps(url_data.get('hreflang', [])),
                    json.dumps(url_data.get('schema_org', [])),
                    json.dumps(url_data.get('redirects', [])),
                    json.dumps(url_data.get('linked_from', [])),
                    url_data.get('external_links'),
                    url_data.get('internal_links'),
                    url_data.get('response_time'),
                    url_data.get('javascript_rendered', False),
                    url_data.get('error_type'),
                    url_data.get('render_time'),
                    url_data.get('link_check_only', False),
                    (json.dumps(url_data['custom_extraction'])
                     if url_data.get('custom_extraction') is not None else None),
                    _analysis_json(url_data),
                    (json.dumps(url_data['dataforseo'])
                     if url_data.get('dataforseo') is not None else None)
                )
                rows.append(row)

            cursor.executemany('''
                INSERT INTO crawled_urls (
                    crawl_id, url, status_code, content_type, size, is_internal, depth,
                    title, meta_description, h1, h2, h3, word_count,
                    body_text, heading_texts,
                    canonical_url, lang, charset, viewport, robots,
                    meta_tags, og_tags, twitter_tags, json_ld, analytics, images,
                    hreflang, schema_org, redirects, linked_from,
                    external_links, internal_links, response_time, javascript_rendered,
                    error_type, render_time, link_check_only, custom_extraction, analysis, dataforseo
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', rows)

            print(f"Saved {len(urls)} URLs to database for crawl {crawl_id}")
            return True

    except Exception as e:
        print(f"Error saving URL batch: {e}")
        import traceback
        traceback.print_exc()
        return False

def save_links_batch(crawl_id, links):
    """Batch save links"""
    if not links:
        return True

    try:
        with get_db() as conn:
            cursor = conn.cursor()

            rows = []
            for link in links:
                row = (
                    crawl_id,
                    link.get('source_url'),
                    link.get('target_url'),
                    link.get('anchor_text'),
                    link.get('anchor_alt'),
                    link.get('is_internal'),
                    link.get('target_domain'),
                    link.get('target_status'),
                    link.get('placement', 'body')
                )
                rows.append(row)

            cursor.executemany('''
                INSERT INTO crawl_links (
                    crawl_id, source_url, target_url, anchor_text, anchor_alt,
                    is_internal, target_domain, target_status, placement
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', rows)

            print(f"Saved {len(links)} links to database for crawl {crawl_id}")
            return True

    except Exception as e:
        print(f"Error saving links batch: {e}")
        return False

def save_issues_batch(crawl_id, issues):
    """Batch save SEO issues"""
    if not issues:
        return True

    try:
        with get_db() as conn:
            cursor = conn.cursor()

            rows = []
            for issue in issues:
                row = (
                    crawl_id,
                    issue.get('url'),
                    issue.get('type'),
                    issue.get('category'),
                    issue.get('issue'),
                    issue.get('details')
                )
                rows.append(row)

            cursor.executemany('''
                INSERT INTO crawl_issues (
                    crawl_id, url, type, category, issue, details
                ) VALUES (?, ?, ?, ?, ?, ?)
            ''', rows)

            print(f"Saved {len(issues)} issues to database for crawl {crawl_id}")
            return True

    except Exception as e:
        print(f"Error saving issues batch: {e}")
        return False

def update_url_analysis(crawl_id, urls, chunk_size=5000, with_linked_from=True):
    """Rewrite the analysis JSON and linked_from of rows already saved.

    Called once when a crawl finishes. Uses the (crawl_id, url) index and
    commits per chunk, so a large crawl never holds the write lock for long
    while request handlers are reading. with_linked_from=False leaves
    linked_from alone, for a headless crawl whose rows carry none (see
    rebuild_linked_from).
    """
    if not urls:
        return True
    try:
        for start in range(0, len(urls), chunk_size):
            chunk = urls[start:start + chunk_size]
            with get_db() as conn:
                if with_linked_from:
                    rows = [(_analysis_json(u), json.dumps(u.get('linked_from', [])), crawl_id, u.get('url'))
                            for u in chunk if u.get('url')]
                    conn.executemany(
                        'UPDATE crawled_urls SET analysis = ?, linked_from = ? '
                        'WHERE crawl_id = ? AND url = ?', rows)
                else:
                    rows = [(_analysis_json(u), crawl_id, u.get('url')) for u in chunk if u.get('url')]
                    conn.executemany(
                        'UPDATE crawled_urls SET analysis = ? WHERE crawl_id = ? AND url = ?', rows)
        print(f"Saved crawl analysis for {len(urls)} URLs (crawl {crawl_id})")
        return True
    except Exception as e:
        print(f"Error saving crawl analysis: {e}")
        return False


def update_url_dataforseo(crawl_id, data_by_url):
    """Save enrichment JSON only on the selected rows of one crawl."""
    if not data_by_url:
        return True
    try:
        rows = [(json.dumps(data), crawl_id, url) for url, data in data_by_url.items()]
        with get_db() as conn:
            conn.executemany(
                'UPDATE crawled_urls SET dataforseo = ? WHERE crawl_id = ? AND url = ?', rows)
        return True
    except Exception as e:
        print(f"Error saving DataForSEO enrichment: {e}")
        return False


def complete_link_statuses(crawl_id, chunk_size=5000):
    """Give saved links the status of a target crawled after they were saved.

    Links are saved in batches as pages are crawled, and a link found before
    its target was fetched is saved without a status. The crawler backfills
    the status in memory, but not on the row already written, so a loaded
    crawl or an API client reading the rows missed those broken links.

    Linear in the crawl's size: the URL -> status map is read once, then the
    links are walked in id order a chunk at a time and updated by id. Each
    chunk is its own transaction, so other writers are never locked out for
    long. (A single correlated UPDATE let SQLite pick the status index and
    scan every URL for every link: days on a crawl of 55,000 URLs, holding
    the write lock throughout.)
    """
    try:
        statuses = {}
        with get_db() as conn:
            # Newest first, so the earliest row for a URL wins
            for row in conn.execute(
                    'SELECT url, status_code FROM crawled_urls INDEXED BY idx_crawled_urls_crawl '
                    'WHERE crawl_id = ? AND status_code IS NOT NULL ORDER BY id DESC', (crawl_id,)):
                statuses[row['url']] = row['status_code']

        filled = 0
        after_id = 0
        while True:
            with get_db() as conn:
                rows = conn.execute(
                    'SELECT id, target_url, target_status FROM crawl_links INDEXED BY idx_crawl_links_crawl '
                    'WHERE crawl_id = ? AND id > ? ORDER BY id LIMIT ?',
                    (crawl_id, after_id, chunk_size)).fetchall()
                updates = [(statuses[row['target_url']], row['id']) for row in rows
                           if row['target_status'] is None and row['target_url'] in statuses]
                if updates:
                    conn.executemany('UPDATE crawl_links SET target_status = ? WHERE id = ?', updates)
            filled += len(updates)
            if len(rows) < chunk_size:
                break
            after_id = rows[-1]['id']

        print(f"Filled {filled} link target statuses (crawl {crawl_id})")
        return True
    except Exception as e:
        print(f"Error completing link statuses: {e}")
        return False


def rebuild_linked_from(crawl_id, include_images=False, chunk_size=1000):
    """Set every saved row's linked_from from the saved links.

    For a headless crawl, which keeps no source pages in memory. Matches the
    in-memory meaning: the distinct pages linking to the URL with <a>, plus
    <img> when images are crawled, in the order they were found.

    One lookup per URL on the (crawl_id, target_url) index, committed in
    chunks. INDEXED BY is needed: left to itself SQLite reads every link of
    the crawl for every URL through the source index.
    """
    try:
        with get_db() as conn:
            urls = [row['url'] for row in conn.execute(
                'SELECT url FROM crawled_urls INDEXED BY idx_crawled_urls_crawl '
                'WHERE crawl_id = ? ORDER BY id', (crawl_id,))]

        for start in range(0, len(urls), chunk_size):
            with get_db() as conn:
                updates = []
                for url in urls[start:start + chunk_size]:
                    linked_from = conn.execute('''
                        SELECT json_group_array(source_url) FROM (
                            SELECT source_url FROM crawl_links INDEXED BY idx_crawl_links_target
                            WHERE crawl_id = ? AND target_url = ?
                              AND (? OR COALESCE(placement, '') != 'image')
                            GROUP BY source_url
                            ORDER BY MIN(id)
                        )
                    ''', (crawl_id, url, 1 if include_images else 0)).fetchone()[0]
                    updates.append((linked_from or '[]', crawl_id, url))
                conn.executemany('UPDATE crawled_urls SET linked_from = ? WHERE crawl_id = ? AND url = ?',
                                 updates)
        return True
    except Exception as e:
        print(f"Error rebuilding linked_from: {e}")
        return False


class SavedLinks:
    """A crawl's saved links as an iterable that reads them from the database
    a chunk at a time, so the crawl analysis can walk every link (it takes two
    passes) without them all being held in memory. Each link carries only the
    fields the analysis reads.
    """

    def __init__(self, crawl_id, chunk_size=5000):
        self.crawl_id = crawl_id
        self.chunk_size = chunk_size

    def __iter__(self):
        after_id = 0
        while True:
            with get_db() as conn:
                rows = conn.execute('''
                    SELECT id, source_url, target_url, is_internal, target_status, placement
                    FROM crawl_links WHERE crawl_id = ? AND id > ?
                    ORDER BY id LIMIT ?
                ''', (self.crawl_id, after_id, self.chunk_size)).fetchall()
            for row in rows:
                yield {
                    'source_url': row['source_url'],
                    'target_url': row['target_url'],
                    'is_internal': bool(row['is_internal']),
                    'target_status': row['target_status'],
                    'placement': row['placement'],
                }
            if len(rows) < self.chunk_size:
                return
            after_id = rows[-1]['id']


def crawl_row_count(crawl_id):
    """How many URL, link and issue rows a saved crawl holds"""
    with get_db() as conn:
        return conn.execute('''
            SELECT (SELECT COUNT(*) FROM crawled_urls WHERE crawl_id = ?)
                 + (SELECT COUNT(*) FROM crawl_links WHERE crawl_id = ?)
                 + (SELECT COUNT(*) FROM crawl_issues WHERE crawl_id = ?)
        ''', (crawl_id, crawl_id, crawl_id)).fetchone()[0]


def delete_issues_by_name(crawl_id, issue_names):
    """Delete a crawl's issues with the given names (recomputed ones)."""
    names = list(issue_names)
    if not names:
        return True
    try:
        with get_db() as conn:
            placeholders = ','.join('?' * len(names))
            conn.execute(f'DELETE FROM crawl_issues WHERE crawl_id = ? AND issue IN ({placeholders})',
                         [crawl_id, *names])
        return True
    except Exception as e:
        print(f"Error deleting issues: {e}")
        return False


def load_compare_rows(crawl_id):
    """The columns crawl comparison needs, one dict per crawled URL.

    Reads only these columns (never body text, JSON blobs or links), so
    comparing two large crawls stays cheap.
    """
    with get_db() as conn:
        cursor = conn.execute('''
            SELECT url, status_code, content_type, is_internal, title, meta_description,
                   h1, canonical_url, word_count, error_type, link_check_only, analysis
            FROM crawled_urls WHERE crawl_id = ?
        ''', (crawl_id,))
        rows = []
        for row in cursor:
            data = dict(row)
            analysis = _load_analysis(data.pop('analysis', None))
            data['indexability'] = analysis.get('indexability')
            data['indexability_status'] = analysis.get('indexability_status')
            rows.append(data)
        return rows


def load_issue_names(crawl_id):
    """(url, issue, type) for every issue of a crawl."""
    with get_db() as conn:
        cursor = conn.execute('SELECT url, issue, type FROM crawl_issues WHERE crawl_id = ?',
                              (crawl_id,))
        return [(r['url'], r['issue'], r['type']) for r in cursor]


def save_checkpoint(crawl_id, checkpoint_data):
    """Save queue checkpoint for crash recovery"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE crawls
                SET resume_checkpoint = ?, last_saved_at = CURRENT_TIMESTAMP
                WHERE id = ?
            ''', (json.dumps(checkpoint_data), crawl_id))

            return True
    except Exception as e:
        print(f"Error saving checkpoint: {e}")
        return False

def set_crawl_status(crawl_id, status):
    """
    Update crawl status
    status: 'running', 'paused', 'completed', 'failed', 'stopped', 'archived'
    """
    try:
        with get_db() as conn:
            cursor = conn.cursor()

            if status in ['completed', 'failed', 'stopped']:
                cursor.execute('''
                    UPDATE crawls
                    SET status = ?, completed_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                ''', (status, crawl_id))
            else:
                cursor.execute('''
                    UPDATE crawls
                    SET status = ?
                    WHERE id = ?
                ''', (status, crawl_id))

            print(f"Updated crawl {crawl_id} status to: {status}")
            return True

    except Exception as e:
        print(f"Error setting crawl status: {e}")
        return False

def get_crawl_by_id(crawl_id):
    """Get crawl metadata by ID"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT * FROM crawls WHERE id = ?
            ''', (crawl_id,))

            row = cursor.fetchone()
            if row:
                crawl = dict(row)
                # Parse JSON fields
                if crawl.get('config_snapshot'):
                    crawl['config_snapshot'] = json.loads(crawl['config_snapshot'])
                if crawl.get('resume_checkpoint'):
                    crawl['resume_checkpoint'] = json.loads(crawl['resume_checkpoint'])
                return crawl
            return None

    except Exception as e:
        print(f"Error fetching crawl: {e}")
        return None

def get_user_crawls(user_id, limit=50, offset=0, status_filter=None):
    """Get all crawls for a user"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()

            query = 'SELECT * FROM crawls WHERE user_id = ?'
            params = [user_id]

            if status_filter:
                query += ' AND status = ?'
                params.append(status_filter)

            query += ' ORDER BY started_at DESC LIMIT ? OFFSET ?'
            params.extend([limit, offset])

            cursor.execute(query, params)

            crawls = []
            for row in cursor.fetchall():
                crawl = dict(row)
                # Don't parse full config for list view
                crawl['config_snapshot'] = None  # Save bandwidth
                crawls.append(crawl)

            return crawls

    except Exception as e:
        print(f"Error fetching user crawls: {e}")
        return []

def load_crawled_urls(crawl_id, limit=None, offset=0):
    """Load all crawled URLs for a crawl"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()

            query = 'SELECT * FROM crawled_urls WHERE crawl_id = ? ORDER BY crawled_at'
            params = [crawl_id]

            if limit:
                query += ' LIMIT ? OFFSET ?'
                params.extend([limit, offset])

            cursor.execute(query, params)

            urls = []
            for row in cursor.fetchall():
                url_data = dict(row)
                # Parse JSON fields
                for field in ['h2', 'h3', 'meta_tags', 'og_tags', 'twitter_tags',
                             'json_ld', 'analytics', 'images', 'hreflang',
                             'schema_org', 'redirects', 'linked_from', 'heading_texts', 'dataforseo']:
                    if url_data.get(field):
                        try:
                            url_data[field] = json.loads(url_data[field])
                        except:
                            url_data[field] = []

                # Rows saved without extraction rules keep no key
                extraction = url_data.pop('custom_extraction', None)
                if extraction:
                    try:
                        url_data['custom_extraction'] = json.loads(extraction)
                    except ValueError:
                        pass

                # Analysis fields go back onto the row as plain keys
                analysis = _load_analysis(url_data.pop('analysis', None))
                if analysis:
                    url_data.update(analysis)

                urls.append(url_data)

            return urls

    except Exception as e:
        print(f"Error loading crawled URLs: {e}")
        return []

def load_crawl_links(crawl_id, limit=None, offset=0):
    """Load all links for a crawl"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()

            query = 'SELECT * FROM crawl_links WHERE crawl_id = ?'
            params = [crawl_id]

            if limit:
                query += ' LIMIT ? OFFSET ?'
                params.extend([limit, offset])

            cursor.execute(query, params)

            return [dict(row) for row in cursor.fetchall()]

    except Exception as e:
        print(f"Error loading links: {e}")
        return []

def load_crawl_issues(crawl_id, limit=None, offset=0):
    """Load all issues for a crawl"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()

            query = 'SELECT * FROM crawl_issues WHERE crawl_id = ?'
            params = [crawl_id]

            if limit:
                query += ' LIMIT ? OFFSET ?'
                params.extend([limit, offset])

            cursor.execute(query, params)

            return [dict(row) for row in cursor.fetchall()]

    except Exception as e:
        print(f"Error loading issues: {e}")
        return []

def get_resume_data(crawl_id):
    """Get all data needed to resume a crawl"""
    crawl = get_crawl_by_id(crawl_id)
    if not crawl:
        return None

    # Only allow resume for paused/failed/running crawls
    if crawl['status'] not in ['paused', 'failed', 'running']:
        return None

    return crawl

def delete_crawl(crawl_id):
    """Delete a crawl and all associated data (CASCADE handles related tables)"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('DELETE FROM crawls WHERE id = ?', (crawl_id,))
            print(f"Deleted crawl {crawl_id} and all associated data")
            return True
    except Exception as e:
        print(f"Error deleting crawl: {e}")
        return False

def get_crashed_crawls():
    """Find crawls that were running when server crashed"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT * FROM crawls
                WHERE status = 'running'
                ORDER BY started_at DESC
            ''')

            crawls = []
            for row in cursor.fetchall():
                crawl = dict(row)
                crawls.append(crawl)

            return crawls

    except Exception as e:
        print(f"Error finding crashed crawls: {e}")
        return []

def cleanup_old_crawls(days=90):
    """Delete crawls older than specified days (optional maintenance)"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                DELETE FROM crawls
                WHERE started_at < datetime('now', '-' || ? || ' days')
                AND status IN ('completed', 'failed', 'stopped')
            ''', (days,))

            deleted = cursor.rowcount
            print(f"Cleaned up {deleted} old crawls")
            return deleted

    except Exception as e:
        print(f"Error cleaning up old crawls: {e}")
        return 0

def get_crawl_count(user_id):
    """Get total number of crawls for a user"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT COUNT(*) as count FROM crawls WHERE user_id = ?', (user_id,))
            result = cursor.fetchone()
            return result['count'] if result else 0
    except Exception as e:
        print(f"Error getting crawl count: {e}")
        return 0

def get_database_size_mb():
    """Get total database size in MB"""
    try:
        import os
        if os.path.exists(DB_FILE):
            size_bytes = os.path.getsize(DB_FILE)
            return round(size_bytes / (1024 * 1024), 2)
        return 0
    except Exception as e:
        print(f"Error getting database size: {e}")
        return 0
