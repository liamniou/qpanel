"""
Sonarr/Radarr API helpers for qPanel.
"""

import json
import logging
import time
import requests

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 30
QUEUE_PAGE_SIZE = 500
# Interactive searches only return once every indexer has answered (or timed out).
RELEASE_SEARCH_TIMEOUT = 300
GRAB_TIMEOUT = 120
LIBRARY_CHUNK_SIZE = 64 * 1024
EDITOR_BATCH_SIZE = 500

CF_NOT_UPGRADE_PREFIX = "Not a Custom Format upgrade"
# Followed by "episode file(s)" in Sonarr and "movie file" in Radarr
QUALITY_NOT_UPGRADE_PREFIX = "Not an upgrade for existing"
TITLE_PENDING_MESSAGES = ("Episode has a TBA title and recently aired", "Episode does not have a title and recently aired")
# Messages that may accompany rejections in a partially imported season pack
BENIGN_MESSAGE_SUBSTRINGS = ("already imported",)
IMPORT_STUCK_STATES = ("importPending", "importBlocked")


class ArrError(Exception):
    """An error response from Sonarr/Radarr, with the message the arr gave."""

    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


def _url(arr, path):
    return f"{arr.url.rstrip('/')}/api/v3/{path.lstrip('/')}"


def _raise_for_status(response):
    if response.ok:
        return
    message = response.reason
    try:
        body = response.json()
        if isinstance(body, dict) and body.get('message'):
            message = body['message']
        elif isinstance(body, list) and body and isinstance(body[0], dict) and body[0].get('errorMessage'):
            message = '; '.join(error.get('errorMessage', '') for error in body)
    except ValueError:
        pass
    raise ArrError(response.status_code, f"HTTP {response.status_code}: {message}")


# Keeps connections to the arrs open between calls: a new HTTPS connection costs a handshake each time.
_session = requests.Session()


def _request(method, arr, path, params=None, json_body=None, timeout=REQUEST_TIMEOUT):
    response = _session.request(method, _url(arr, path), headers={'X-Api-Key': arr.api_key},
                                params=params, json=json_body, timeout=timeout)
    _raise_for_status(response)
    return response.json() if response.content else None


def _get(arr, path, params=None, timeout=REQUEST_TIMEOUT):
    return _request('GET', arr, path, params=params, timeout=timeout)


def get_system_status(arr, timeout=REQUEST_TIMEOUT):
    """Returns the arr's /system/status payload (raises on failure)."""
    return _get(arr, 'system/status', timeout=timeout)


# Last known status per arr instance id, for the sidebar's dots: {'status': 'Online' | 'Offline', 'version', 'app', 'error',
# 'checked_at'}. Kept here rather than in app.py, which is imported twice (as __main__ and by the scheduler).
STATUS = {}


def check_status(arr, timeout=REQUEST_TIMEOUT):
    """Asks the arr for its version and records whether it answered."""
    try:
        system = get_system_status(arr, timeout=timeout)
        status = {'status': 'Online', 'version': system.get('version'), 'app': system.get('appName')}
    except Exception as e:
        status = {'status': 'Offline', 'error': str(e)}
    status['checked_at'] = time.time()
    STATUS[arr.id] = status
    return status


def recent_status(arr, max_age, timeout=REQUEST_TIMEOUT):
    """The status recorded in the last max_age seconds, or a fresh one."""
    status = STATUS.get(arr.id)
    if status and time.time() - status.get('checked_at', 0) < max_age:
        return status
    return check_status(arr, timeout=timeout)


# What pages show about an arr that rarely changes, e.g. its tags: {(arr id, name): (connection details, time, value)}
_cache = {}


def cached(arr, name, max_age, fetch):
    """fetch()'s value from the last max_age seconds, or a new one; a change of URL or API key starts over."""
    details = (arr.url, arr.api_key)
    kept = _cache.get((arr.id, name))
    if kept and kept[0] == details and time.time() - kept[1] < max_age:
        return kept[2]
    value = fetch()
    _cache[(arr.id, name)] = (details, time.time(), value)
    return value


def forget(arr_id):
    """Drops the status and cached values of the arr, e.g. after its connection details changed."""
    STATUS.pop(arr_id, None)
    for key in [key for key in _cache if key[0] == arr_id]:
        _cache.pop(key, None)


def get_queue(arr):
    """Returns all queue records, following pagination."""
    records = []
    page = 1
    while True:
        data = _get(arr, 'queue', params={'page': page, 'pageSize': QUEUE_PAGE_SIZE})
        batch = data.get('records', [])
        records.extend(batch)
        if not batch or len(records) >= data.get('totalRecords', 0):
            break
        page += 1
    return records


def find_import_blocked_hashes(arr):
    """
    Returns lowercase torrent hashes of completed downloads the arr hasn't imported yet
    (importPending/importBlocked, e.g. "Manual Import required").
    """
    return {
        record['downloadId'].lower()
        for record in get_queue(arr)
        if record.get('downloadId')
        and record.get('protocol') == 'torrent'
        and record.get('status') == 'completed'
        and record.get('trackedDownloadState') in IMPORT_STUCK_STATES
    }


def find_not_upgrade_downloads(arr, custom_format=True, quality=False):
    """
    Returns {torrent_hash_lowercase: reason} for completed downloads that are stuck in the queue
    only because their files are no upgrade for existing files: "Not a Custom Format upgrade"
    (custom_format) and/or "Not an upgrade for existing ... file", a lower quality (quality).

    Sonarr returns one queue record per episode, so messages are aggregated per downloadId.
    A download qualifies only if at least one message is such a rejection and every other
    message is benign (e.g. "already imported"), so real import problems stay visible.
    """
    reasons = {}
    if custom_format:
        reasons[CF_NOT_UPGRADE_PREFIX] = 'not a Custom Format upgrade'
    if quality:
        reasons[QUALITY_NOT_UPGRADE_PREFIX] = 'not a quality upgrade'

    downloads = {}
    for record in get_queue(arr):
        download_id = record.get('downloadId')
        if not download_id or record.get('protocol') != 'torrent':
            continue
        if record.get('status') != 'completed' or record.get('trackedDownloadState') not in IMPORT_STUCK_STATES:
            continue
        # One list of messages per file
        downloads.setdefault(download_id.lower(), []).extend(
            status.get('messages') or [] for status in record.get('statusMessages') or [])

    result = {}
    for torrent_hash, files in downloads.items():
        found = {prefix for messages in files for m in messages for prefix in reasons if m.startswith(prefix)}
        if found and all(_only_not_upgrade(messages, tuple(reasons)) for messages in files):
            result[torrent_hash] = ' / '.join(reason for prefix, reason in reasons.items() if prefix in found)
    return result


def _only_not_upgrade(messages, prefixes):
    """Whether a file's messages are all rejections with one of the prefixes, or benign."""
    # A missing title only delays the import, so it doesn't matter for a file that is rejected for its
    # quality anyway. A file without that rejection may still be imported once it has a title.
    title_ignorable = QUALITY_NOT_UPGRADE_PREFIX in prefixes and any(
        m.startswith(QUALITY_NOT_UPGRADE_PREFIX) for m in messages)
    return all(
        m.startswith(prefixes)
        or any(s in m for s in BENIGN_MESSAGE_SUBSTRINGS)
        or (title_ignorable and m in TITLE_PENDING_MESSAGES)
        for m in messages
    )


# --- Upgrade checks ---

def _iter_json_array(response):
    """
    Yields the items of the top-level JSON array in a streamed response one at a time, so a large
    library (Radarr's /movie is several KB per movie) is never held in memory as a whole.
    """
    decoder = json.JSONDecoder()
    if response.encoding is None:
        response.encoding = 'utf-8'
    buffer, position, opened = '', 0, False
    for chunk in response.iter_content(chunk_size=LIBRARY_CHUNK_SIZE, decode_unicode=True):
        buffer = buffer[position:] + chunk
        position = 0
        while True:
            while position < len(buffer) and buffer[position] in ' \t\r\n,':
                position += 1
            if position >= len(buffer):
                break
            if not opened:
                if buffer[position] != '[':
                    raise ValueError('Expected a JSON array')
                opened = True
                position += 1
                continue
            if buffer[position] == ']':
                return
            try:
                item, position = decoder.raw_decode(buffer, position)
            except json.JSONDecodeError:
                break  # the item continues in the next chunk
            yield item
    raise ValueError('Truncated JSON array')


def _slim_movie(movie):
    movie_file = movie.get('movieFile') or {}
    return {
        'id': movie['id'],
        'title': movie.get('title') or '',
        'year': movie.get('year'),
        'title_slug': movie.get('titleSlug'),
        'monitored': bool(movie.get('monitored')),
        'status': movie.get('status'),
        'quality_profile_id': movie.get('qualityProfileId'),
        'tags': movie.get('tags') or [],
        'file_id': (movie.get('movieFileId') or 0) if movie.get('hasFile') else 0,
        'file_quality': ((movie_file.get('quality') or {}).get('quality') or {}).get('name'),
        'file_size': movie_file.get('size'),
    }


def _slim_series(series):
    seasons = []
    for season in series.get('seasons') or []:
        statistics = season.get('statistics') or {}
        seasons.append({
            'number': season.get('seasonNumber'),
            'monitored': bool(season.get('monitored')),
            'episodes': statistics.get('episodeCount') or 0,
            'files': statistics.get('episodeFileCount') or 0,
            'size': statistics.get('sizeOnDisk') or 0,
        })
    return {
        'id': series['id'],
        'title': series.get('title') or '',
        'year': series.get('year'),
        'title_slug': series.get('titleSlug'),
        'monitored': bool(series.get('monitored')),
        'status': series.get('status'),
        'quality_profile_id': series.get('qualityProfileId'),
        'tags': series.get('tags') or [],
        'seasons': seasons,
    }


def _library_path(arr):
    return ('movie', _slim_movie) if arr.arr_type == 'radarr' else ('series', _slim_series)


def get_library(arr):
    """Every movie (Radarr) or series (Sonarr), reduced to the fields upgrade checks use."""
    path, slim = _library_path(arr)
    with requests.get(_url(arr, path), headers={'X-Api-Key': arr.api_key}, timeout=60, stream=True) as response:
        _raise_for_status(response)
        return [slim(item) for item in _iter_json_array(response)]


def get_library_item(arr, item_id):
    path, slim = _library_path(arr)
    return slim(_get(arr, f'{path}/{item_id}'))


def get_tags(arr, timeout=REQUEST_TIMEOUT):
    """{label: id}. Arr tag labels are lowercase."""
    return {tag['label']: tag['id'] for tag in _get(arr, 'tag', timeout=timeout)}


def create_tag(arr, label):
    return _request('POST', arr, 'tag', json_body={'label': label})['id']


def get_quality_profiles(arr, timeout=REQUEST_TIMEOUT):
    return [{'id': profile['id'], 'name': profile['name']} for profile in _get(arr, 'qualityprofile', timeout=timeout)]


def edit_tags(arr, item_ids, tag_id, add=True):
    """Adds the tag to (or removes it from) movies/series with the bulk editor."""
    path, key = ('movie/editor', 'movieIds') if arr.arr_type == 'radarr' else ('series/editor', 'seriesIds')
    item_ids = list(item_ids)
    for start in range(0, len(item_ids), EDITOR_BATCH_SIZE):
        body = {key: item_ids[start:start + EDITOR_BATCH_SIZE], 'tags': [tag_id], 'applyTags': 'add' if add else 'remove'}
        # The editor answers with the full resource of every edited item, which isn't needed: don't read it.
        with requests.put(_url(arr, path), headers={'X-Api-Key': arr.api_key}, json=body,
                          timeout=REQUEST_TIMEOUT * 4, stream=True) as response:
            _raise_for_status(response)


def search_releases(arr, item_id, season_number=None, guid=None):
    """
    Interactive search for a movie, or a season of a series; nothing is downloaded. Returns the
    releases the arr would accept, best first, plus the release with the given guid even if it isn't
    accepted, and how many releases the search returned in all. A search can return hundreds of
    releases, so the response is streamed and the rest dropped.
    """
    if arr.arr_type == 'radarr':
        params = {'movieId': item_id}
    else:
        params = {'seriesId': item_id, 'seasonNumber': season_number}
    with requests.get(_url(arr, 'release'), headers={'X-Api-Key': arr.api_key}, params=params,
                      timeout=RELEASE_SEARCH_TIMEOUT, stream=True) as response:
        _raise_for_status(response)
        kept, total = [], 0
        for release in _iter_json_array(response):
            total += 1
            if release.get('approved') or (guid is not None and release.get('guid') == guid):
                kept.append(_slim_release(release))
        return kept, total


RELEASE_FIELDS = ('guid', 'indexerId', 'indexer', 'title', 'customFormatScore', 'size', 'seeders', 'publishDate', 'infoUrl',
                  'approved', 'rejections', 'fullSeason', 'episodeNumbers', 'mappedEpisodeNumbers')


def _slim_release(release):
    slim = {key: release[key] for key in RELEASE_FIELDS if key in release}
    slim['quality'] = {'quality': {'name': ((release.get('quality') or {}).get('quality') or {}).get('name')}}
    return slim


def grab_release(arr, guid, indexer_id, item_id):
    """
    Sends a release from a recent interactive search to the download client. The arr only keeps
    search results for 30 minutes and answers 404 for older ones.
    """
    body = {'guid': guid, 'indexerId': indexer_id, ('movieId' if arr.arr_type == 'radarr' else 'seriesId'): item_id}
    return _request('POST', arr, 'release', json_body=body, timeout=GRAB_TIMEOUT)


def get_movie_files(arr, movie_id):
    return _get(arr, 'moviefile', params={'movieId': movie_id}) or []


def get_episode_files(arr, series_id):
    return _get(arr, 'episodefile', params={'seriesId': series_id}) or []
