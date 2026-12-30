"""Live DataForSEO API access for explicitly selected crawl URLs."""
import math
from urllib.parse import urlparse

import requests

DEFAULT_LOCATION_CODE = 2840
DEFAULT_LANGUAGE_CODE = 'en'
LANGUAGE_CODE_PATTERN = r'[A-Za-z]{2,3}(?:-[A-Za-z]{2})?'
DEFAULT_KEYWORD_LIMIT = 20
MAX_KEYWORD_LIMIT = 1000
MAX_LOCATION_CODE = 99999999
MAX_CREDENTIAL_LENGTH = 512
MAX_BATCH_URLS = 10
REQUEST_TIMEOUT_SECONDS = 60
MAX_TARGET_LENGTH = 2048

RANKED_KEYWORDS_URL = 'https://api.dataforseo.com/v3/dataforseo_labs/google/ranked_keywords/live'
BACKLINKS_SUMMARY_URL = 'https://api.dataforseo.com/v3/backlinks/summary/live'


class DataForSEOError(Exception):
    """An API or response error safe to show without credentials."""


def validate_target(target):
    """Require one absolute HTTP(S) URL, without embedded credentials."""
    if (not isinstance(target, str) or not target or target != target.strip()
            or len(target) > MAX_TARGET_LENGTH
            or any(ord(character) < 32 for character in target)):
        raise ValueError('Each DataForSEO target must be one absolute HTTP(S) URL')
    try:
        parsed = urlparse(target)
    except ValueError as exc:
        raise ValueError('Each DataForSEO target must be one absolute HTTP(S) URL') from exc
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.username or parsed.password):
        raise ValueError('Each DataForSEO target must be one absolute HTTP(S) URL without credentials')


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def _text(value, limit):
    if not isinstance(value, str) or not value:
        return None
    return value[:limit]


def _items(task):
    results = task.get('result')
    if not isinstance(results, list):
        return []
    items = []
    for result in results:
        if not isinstance(result, dict) or not isinstance(result.get('items'), list):
            continue
        items.extend(item for item in result['items'] if isinstance(item, dict))
    return items


def _backlink_values(info):
    if not isinstance(info, dict):
        return {}
    return {key: _number(info.get(key))
            for key in ('backlinks', 'referring_domains', 'referring_pages')}


def _parse_ranked_keywords(task, target):
    keywords = []
    backlinks = {}
    for item in _items(task):
        keyword_data = item.get('keyword_data')
        if not isinstance(keyword_data, dict):
            continue
        keyword_info = keyword_data.get('keyword_info')
        if not isinstance(keyword_info, dict):
            keyword_info = {}
        serp_element = item.get('ranked_serp_element')
        if not isinstance(serp_element, dict):
            serp_element = {}
        serp_item = serp_element.get('serp_item')
        if not isinstance(serp_item, dict):
            serp_item = {}

        keyword = _text(keyword_data.get('keyword') or item.get('keyword'), 500)
        if not keyword:
            continue
        rank = _number(serp_item.get('rank_absolute'))
        if rank is None:
            rank = _number(serp_item.get('rank_group'))
        item_url = _text(serp_item.get('url'), MAX_TARGET_LENGTH) or ''
        keywords.append({
            'keyword': keyword,
            'search_volume': _number(keyword_info.get('search_volume')),
            'rank': rank,
            'url': item_url,
        })
        candidate = _backlink_values(serp_item.get('backlinks_info'))
        if (item_url.rstrip('/') == target.rstrip('/')
                and any(value is not None for value in candidate.values())
                and not any(value is not None for value in backlinks.values())):
            backlinks = candidate

    return keywords, backlinks


def _parse_backlinks(task):
    results = task.get('result')
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        return {}  # A valid response with no rows means this page has no summary data.
    return _backlink_values(results[0])


class DataForSEOTarget:
    """Fetch keywords and backlinks for one exact page URL."""

    def __init__(self, login, password, location_code=DEFAULT_LOCATION_CODE,
                 language_code=DEFAULT_LANGUAGE_CODE, keyword_limit=DEFAULT_KEYWORD_LIMIT):
        self.login = login
        self.password = password
        self.location_code = location_code
        self.language_code = language_code
        self.keyword_limit = keyword_limit

    def _post(self, url, payload):
        try:
            response = requests.post(
                url, auth=(self.login, self.password), json=[payload],
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise DataForSEOError('DataForSEO request failed') from exc
        if response.status_code != 200:
            raise DataForSEOError(f'DataForSEO returned HTTP {response.status_code}')
        try:
            data = response.json()
        except ValueError as exc:
            raise DataForSEOError('DataForSEO returned invalid JSON') from exc

        if not isinstance(data, dict) or data.get('status_code') != 20000:
            message = data.get('status_message', 'unknown API error') if isinstance(data, dict) else 'invalid response'
            raise DataForSEOError(f'DataForSEO error: {str(message)[:200]}')
        tasks = data.get('tasks')
        if not isinstance(tasks, list) or not tasks or not isinstance(tasks[0], dict):
            raise DataForSEOError('DataForSEO returned no task result')
        task = tasks[0]
        if task.get('status_code') != 20000:
            message = task.get('status_message', 'unknown task error')
            raise DataForSEOError(f'DataForSEO task error: {str(message)[:200]}')
        return task

    def enrich(self, target):
        """Return keyword rows and target-level backlink counts for target."""
        validate_target(target)
        task = self._post(RANKED_KEYWORDS_URL, {
            'target': target,
            'location_code': self.location_code,
            'language_code': self.language_code,
            'limit': self.keyword_limit,
        })
        keywords, backlinks = _parse_ranked_keywords(task, target)
        keywords = keywords[:self.keyword_limit]
        backlinks_error = None
        if not any(value is not None for value in backlinks.values()):
            try:
                summary = self._post(BACKLINKS_SUMMARY_URL, {
                    'target': target,
                    'backlinks_status_type': 'all',
                })
                backlinks = _parse_backlinks(summary)
            except DataForSEOError as exc:
                backlinks = {}
                backlinks_error = str(exc)

        payload = {
            'target': target,
            'location_code': self.location_code,
            'language_code': self.language_code,
            'keywords': keywords,
            'backlinks': backlinks.get('backlinks'),
            'referring_domains': backlinks.get('referring_domains'),
            'referring_pages': backlinks.get('referring_pages'),
        }
        if backlinks_error:
            payload['backlinks_error'] = backlinks_error
        return payload
