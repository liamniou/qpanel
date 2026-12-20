"""
Upgradinatorr-style upgrade checks for Sonarr/Radarr.

The arrs only grab upgrades that turn up in their RSS feeds, so a better release that was uploaded
before a movie was added, or before its profile or custom formats changed, is never found. Like
Upgradinatorr (github.com/angrycuban13/Just-A-Bunch-Of-Starr-Scripts), each check takes a few random
monitored items that don't have the instance's tag yet, searches for them and adds the tag; once every
item has the tag, it is removed from all of them and a new round starts.

Unlike Upgradinatorr nothing is downloaded: the check runs an interactive search and records the best
release the arr would accept as an UpgradeCandidate, which can be grabbed from the Upgrades page.
"""
import json
import logging
import random
import threading
from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timedelta

from flask import current_app, has_app_context

import arr_client
from app import app, db, ArrInstance, UpgradeCandidate

logger = logging.getLogger(__name__)

# How often the scheduler looks for arr instances whose check is due.
TICK_MINUTES = 5
# Sonarr keeps every release an interactive search returns in memory for 30 minutes, and a season of a
# long-running show can return over a thousand. A Sonarr check searches another season only while the
# releases its searches returned, plus as many again as the last search returned, stay within this
# limit; the series continues where it stopped in the next check.
RELEASE_BUDGETS = {'sonarr': 2500}

_locks = {}
_locks_guard = threading.Lock()
_running = set()


class UpgradeError(Exception):
    """An expected failure, with a message for the Upgrades page. reload: the list changed."""

    def __init__(self, message, reload=False):
        super().__init__(message)
        self.reload = reload


def _app_context():
    """
    This module's app context. Database sessions are per app context, so an active one is reused
    (a nested one would be a second session); requests run under app.py's __main__ copy of the app.
    """
    if has_app_context() and current_app._get_current_object() is app:
        return nullcontext()
    return app.app_context()


# --- Running checks ---

def _lock(arr_id):
    with _locks_guard:
        return _locks.setdefault(arr_id, threading.Lock())


def running_ids():
    return set(_running)


def _run_locked(arr_id, lock):
    try:
        with _app_context():
            arr = db.session.get(ArrInstance, arr_id)
            if arr is not None:
                run_check(arr)
    except Exception:
        logger.exception(f"Upgrade check of arr instance {arr_id} failed")
    finally:
        _running.discard(arr_id)
        lock.release()


def _try_run(arr_id, background=False):
    lock = _lock(arr_id)
    if not lock.acquire(blocking=False):
        return False
    _running.add(arr_id)
    if background:
        threading.Thread(target=_run_locked, args=(arr_id, lock), name=f'upgrade-check-{arr_id}', daemon=True).start()
    else:
        _run_locked(arr_id, lock)
    return True


def start_check(arr_id):
    """Checks the arr instance now, in the background. False if a check of it is already running."""
    return _try_run(arr_id, background=True)


def run_due_checks():
    """Scheduler job: checks every enabled arr instance whose interval has passed since its last check."""
    with _app_context():
        now = datetime.utcnow()
        due = [arr.id for arr in ArrInstance.query.filter_by(upgrade_enabled=True).all()
               if not arr.upgrade_last_run
               or now - arr.upgrade_last_run >= timedelta(hours=arr.upgrade_settings()['interval_hours'])]
    for arr_id in due:
        _try_run(arr_id)


def run_check(arr):
    """One upgrade check of the arr instance. Records its summary on the instance and returns it."""
    started = datetime.utcnow()
    try:
        summary = _check(arr, arr.upgrade_settings())
    except Exception as e:
        logger.exception(f"Upgrade check of '{arr.name}' failed")
        db.session.rollback()
        summary = {'ok': False, 'message': f'Check failed: {e}'}
    summary = {'ok': True, 'checked': 0, 'found': 0, 'items': [], 'errors': [], **summary}
    arr.upgrade_last_run = started
    arr.upgrade_last_result = json.dumps(summary)
    db.session.commit()
    logger.info(f"Upgrade check of '{arr.name}': {summary['message']}")
    return summary


def _check(arr, settings):
    noun = arr.item_label
    tags = arr_client.get_tags(arr)
    tag_id = tags.get(settings['tag'])
    if tag_id is None:
        tag_id = arr_client.create_tag(arr, settings['tag'])
    # A missing ignore tag isn't on any item, so it filters nothing.
    ignore_id = tags.get(settings['ignore_tag']) if settings['ignore_tag'] else None

    library = arr_client.get_library(arr)
    _drop_stale_candidates(arr, library, ignore_id)

    eligible = [item for item in library if _eligible(item, settings, ignore_id)]
    if not eligible:
        return {'message': f'No {noun} match the filters.', 'checked': 0, 'found': 0, 'round_checked': 0, 'round_size': 0}

    unchecked = [item for item in eligible if tag_id not in item['tags']]
    new_round = False
    if not unchecked:
        if not settings['restart_rounds']:
            return {'message': f"All {len(eligible)} {noun} have been checked. Turn on 'Start a new round' or remove the "
                               f"'{settings['tag']}' tag in {arr.name} to check them again.",
                    'checked': 0, 'found': 0, 'round_checked': len(eligible), 'round_size': len(eligible)}
        arr_client.edit_tags(arr, [item['id'] for item in library if tag_id in item['tags']], tag_id, add=False)
        unchecked, new_round = eligible, True

    checked, found, errors = [], 0, []
    queue = _check_queue(arr, unchecked, settings['count'])
    budget = _ReleaseBudget(RELEASE_BUDGETS.get(arr.arr_type))
    resume, resume_note = None, ''
    for item, seasons in queue:
        if not budget.allows_another():
            break
        try:
            if arr.arr_type == 'radarr':
                found += check_item(arr, item)
            else:
                if seasons is None:
                    seasons = [season['number'] for season in _searchable_seasons(item)]
                    _clear_seasons_except(arr, item['id'], seasons)
                item_found, left = _check_series(arr, item, seasons, budget)
                found += item_found
                if left:
                    resume = {'series': item['id'], 'seasons': left}
                    resume_note = (f" Stopped after {budget.used:,} releases to spare {arr.name}'s memory; {_title(item)} continues with "
                                   f"{len(left)} more season{'' if len(left) == 1 else 's'} in the next check.")
                    break
            checked.append(item)
        except Exception as e:
            db.session.rollback()
            logger.warning(f"Upgrade check of '{_title(item)}' on '{arr.name}' failed: {e}")
            errors.append(f'{_title(item)}: {e}')
    arr.upgrade_resume = json.dumps(resume) if resume else None
    # Failed items stay untagged, so a later check picks them again.
    if checked:
        arr_client.edit_tags(arr, [item['id'] for item in checked], tag_id)

    message = 'Started a new round. ' if new_round else ''
    message += f"Checked {len(checked)} {noun}, found {found} upgrade{'' if found == 1 else 's'}."
    if errors:
        message += f" {len(errors)} search{'' if len(errors) == 1 else 'es'} failed; {'it' if len(errors) == 1 else 'they'} will be retried."
    message += resume_note
    return {'message': message, 'checked': len(checked), 'found': found, 'errors': errors,
            'items': [_title(item) for item in checked], 'new_round': new_round,
            'round_checked': len(eligible) - len(unchecked) + len(checked), 'round_size': len(eligible)}


def _check_queue(arr, unchecked, count):
    """
    [(item, season numbers to search or None for all)] for this check: the series the last check stopped
    part-way through (if it's still unchecked), then random unchecked items, `count` in all.
    """
    try:
        resume = json.loads(arr.upgrade_resume) if arr.upgrade_resume else None
    except ValueError:
        resume = None
    candidates = {item['id']: item for item in unchecked}
    queue = []
    if resume and resume.get('series') in candidates:
        queue.append((candidates.pop(resume['series']), resume.get('seasons') or []))
    others = list(candidates.values())
    queue += [(item, None) for item in random.sample(others, max(0, min(count - len(queue), len(others))))]
    return queue


def _eligible(item, settings, ignore_id):
    return (item['monitored']
            and (not settings['status'] or item['status'] == settings['status'])
            and (not settings['quality_profile_id'] or item['quality_profile_id'] == settings['quality_profile_id'])
            and (ignore_id is None or ignore_id not in item['tags']))


def _drop_stale_candidates(arr, library, ignore_id):
    """
    Removes candidates whose movie/series is gone, unmonitored or ignored, or whose files changed since
    the release was found (e.g. the arr upgraded it from RSS). Grabbed ones stay until the item is checked again.
    """
    items = {item['id']: item for item in library}
    for row in UpgradeCandidate.query.filter_by(arr_instance_id=arr.id).all():
        item = items.get(row.item_id)
        if item is not None and (row.status == 'grabbed' or (
                item['monitored'] and (ignore_id is None or ignore_id not in item['tags'])
                and _current_key(item, row.season_number) == row.current_key)):
            continue
        db.session.delete(row)
    db.session.commit()


# --- Checking one movie or series ---

def _searchable_seasons(series):
    return [season for season in series['seasons'] if season['monitored'] and season['episodes'] > 0]


def _season(series, season_number):
    return next((season for season in _searchable_seasons(series) if season['number'] == season_number), None)


def check_item(arr, item, season_number=None):
    """
    Interactive search for the movie, or one season of the series; saves or clears its candidate.
    Returns how many candidates were saved.
    """
    if arr.arr_type == 'radarr':
        releases, _ = arr_client.search_releases(arr, item['id'])
        return int(_record(arr, item, None, releases, {}))
    found, _ = _check_series(arr, item, [season_number])
    return found


class _ReleaseBudget:
    """
    How many releases the searches of one check may return. A search's size isn't known before it runs,
    so another one is allowed only if returning as many releases as the last one stays within the limit.
    """

    def __init__(self, limit):
        self.limit, self.used, self.last = limit, 0, 0

    def allows_another(self):
        return self.limit is None or self.used + self.last <= self.limit

    def spend(self, releases):
        self.used, self.last = self.used + releases, releases


def _check_series(arr, series, season_numbers, budget=None):
    """
    Interactive search for the series' seasons in order, saving or clearing their candidates, while the
    budget allows another search. Returns (candidates saved, season numbers not searched).
    """
    found, files_cache = 0, {}
    left = list(season_numbers)
    while left and (budget is None or budget.allows_another()):
        number = left.pop(0)
        season = _season(series, number)
        if season is None:
            _clear(arr, series['id'], number)
            continue
        releases, total = arr_client.search_releases(arr, series['id'], number)
        if budget is not None:
            budget.spend(total)
        found += _record(arr, series, season, releases, files_cache)
    return found, left


def _best(releases):
    """The release the arr would grab (it lists releases best first) and how many others it would also accept."""
    approved = [release for release in releases if release.get('approved')]
    return (approved[0], len(approved) - 1) if approved else (None, 0)


def _record(arr, item, season, releases, files_cache):
    """Saves the best acceptable release as the movie's/season's candidate, or clears it. True if saved."""
    season_number = season['number'] if season else None
    release, others = _best(releases)
    if release is None:
        _clear(arr, item['id'], season_number)
        return False
    if season is None:
        current = _current_movie(arr, item)
    else:
        if 'seasons' not in files_cache:
            files_cache['seasons'] = _season_files(arr_client.get_episode_files(arr, item['id']))
        current = dict(files_cache['seasons'].get(season_number) or {'files': 0, 'quality': None, 'score': None, 'size': None},
                       key=_season_key(season))
    _save(arr, item, season_number, release, others, current)
    return True


def _clear(arr, item_id, season_number=None):
    UpgradeCandidate.query.filter_by(arr_instance_id=arr.id, item_id=item_id, season_number=season_number).delete()
    db.session.commit()


def _clear_seasons_except(arr, item_id, season_numbers):
    UpgradeCandidate.query.filter(
        UpgradeCandidate.arr_instance_id == arr.id, UpgradeCandidate.item_id == item_id,
        UpgradeCandidate.season_number.notin_(list(season_numbers)),
    ).delete(synchronize_session=False)
    db.session.commit()


def _save(arr, item, season_number, release, others, current):
    row = UpgradeCandidate.query.filter_by(arr_instance_id=arr.id, item_id=item['id'], season_number=season_number).first()
    same_release = row is not None and (row.release_guid, row.release_indexer_id) == (release.get('guid'), release.get('indexerId'))
    if row is None:
        row = UpgradeCandidate(arr_instance_id=arr.id, item_id=item['id'], season_number=season_number)
        db.session.add(row)
    # A dismissed release stays dismissed when it's found again; a different release is new.
    if not (same_release and row.status == 'dismissed'):
        row.status, row.status_at = 'new', None
    row.title = _title(item)
    row.title_slug = item.get('title_slug')
    row.current_key = current['key']
    row.current_files = current['files']
    row.current_quality = current['quality']
    row.current_score = current['score']
    row.current_size = current['size']
    row.release_title = release.get('title') or '?'
    row.release_guid = release['guid']
    row.release_indexer_id = release['indexerId']
    row.release_indexer = release.get('indexer')
    row.release_quality = _quality_name(release)
    row.release_score = release.get('customFormatScore')
    row.release_size = release.get('size')
    row.release_seeders = release.get('seeders')
    row.release_published = _parse_time(release.get('publishDate'))
    row.release_info_url = release.get('infoUrl')
    row.release_episodes = _episodes_label(release) if season_number is not None else None
    row.other_approved = others
    row.found_at = datetime.utcnow()
    db.session.commit()


def _current_movie(arr, item):
    if not item['file_id']:
        return {'key': '0', 'files': 0, 'quality': None, 'score': None, 'size': None}
    movie_file = next((f for f in arr_client.get_movie_files(arr, item['id']) if f.get('id') == item['file_id']), None) or {}
    return {'key': str(item['file_id']), 'files': 1, 'quality': _quality_name(movie_file) or item['file_quality'],
            'score': movie_file.get('customFormatScore'), 'size': movie_file.get('size') or item['file_size']}


def _season_files(episode_files):
    """{season number: {'files', 'quality', 'score', 'size'}}; quality is the most common one, score the lowest."""
    by_season = {}
    for episode_file in episode_files:
        by_season.setdefault(episode_file.get('seasonNumber'), []).append(episode_file)
    summary = {}
    for season_number, files in by_season.items():
        qualities = Counter(_quality_name(f) or '?' for f in files)
        quality = qualities.most_common(1)[0][0] + (' (mixed)' if len(qualities) > 1 else '')
        scores = [f['customFormatScore'] for f in files if f.get('customFormatScore') is not None]
        summary[season_number] = {'files': len(files), 'quality': quality, 'score': min(scores) if scores else None,
                                  'size': sum(f.get('size') or 0 for f in files)}
    return summary


def _season_key(season):
    return f"{season['files']}:{season['size']}"


def _current_key(item, season_number):
    if season_number is None:
        return str(item.get('file_id', ''))
    season = _season(item, season_number)
    return _season_key(season) if season else None


def _quality_name(resource):
    return ((resource.get('quality') or {}).get('quality') or {}).get('name')


def _title(item):
    title, year = item.get('title') or f"#{item['id']}", item.get('year')
    return f'{title} ({year})' if year and not title.endswith(f'({year})') else title


def _episodes_label(release):
    if release.get('fullSeason'):
        return 'Season pack'
    episodes = sorted(set(release.get('mappedEpisodeNumbers') or release.get('episodeNumbers') or []))
    if not episodes:
        return None
    if len(episodes) == 1:
        return f'Episode {episodes[0]}'
    if episodes == list(range(episodes[0], episodes[-1] + 1)):
        return f'Episodes {episodes[0]}–{episodes[-1]}'
    return f'{len(episodes)} episodes'


def _parse_time(value):
    try:
        return datetime.strptime(value[:19], '%Y-%m-%dT%H:%M:%S')
    except (TypeError, ValueError):
        return None


# --- Upgrades page actions ---

def _candidate(candidate_id):
    row = db.session.get(UpgradeCandidate, candidate_id)
    if row is None:
        raise UpgradeError('This release is no longer on the list.', reload=True)
    return row


def _fetch_item(arr, row):
    """The candidate's movie/series as it is now; drops the candidate if it was deleted from the arr."""
    try:
        return arr_client.get_library_item(arr, row.item_id)
    except arr_client.ArrError as e:
        if e.status_code != 404:
            raise
        title = row.title
        db.session.delete(row)
        db.session.commit()
        raise UpgradeError(f"{title} is no longer in {arr.name}.", reload=True)


def grab(candidate_id):
    """Sends the candidate's release to the download client through the arr. Returns a message."""
    with _app_context():
        row = _candidate(candidate_id)
        arr = row.arr_instance
        try:
            arr_client.grab_release(arr, row.release_guid, row.release_indexer_id, row.item_id)
        except arr_client.ArrError as e:
            if e.status_code != 404:
                raise UpgradeError(f"{arr.name} couldn't grab the release: {e}")
            # The arr only keeps search results for 30 minutes: search again and grab the same release.
            item = _fetch_item(arr, row)
            season = _season(item, row.season_number) if arr.arr_type == 'sonarr' else None
            if arr.arr_type == 'sonarr' and season is None:
                _clear(arr, row.item_id, row.season_number)
                raise UpgradeError(f"Season {row.season_number} of {row.title} isn't monitored anymore.", reload=True)
            releases, _ = arr_client.search_releases(arr, row.item_id, row.season_number, guid=row.release_guid)
            match = next((r for r in releases if (r.get('guid'), r.get('indexerId')) == (row.release_guid, row.release_indexer_id)), None)
            if match is None or not match.get('approved'):
                indexer = (row.release_indexer or 'The indexer').replace(' (Prowlarr)', '')
                reason = (f"{indexer} doesn't list the release anymore" if match is None
                          else f"{arr.name} doesn't accept the release anymore: {'; '.join(match.get('rejections') or [])}")
                found = _record(arr, item, season, releases, {})
                raise UpgradeError(f"{reason}. " + ('The list now shows the best release available now.' if found
                                                    else 'No better release is available now.'), reload=True)
            arr_client.grab_release(arr, row.release_guid, row.release_indexer_id, row.item_id)
        row.status, row.status_at = 'grabbed', datetime.utcnow()
        db.session.commit()
        logger.info(f"Grabbed '{row.release_title}' for '{row.title}' through '{arr.name}'.")
        return f"{arr.name} is downloading {row.release_title}."


def recheck(candidate_id):
    """Searches the candidate's movie/season again and updates or clears it. Returns a message."""
    with _app_context():
        row = _candidate(candidate_id)
        arr = row.arr_instance
        title = row.title + (f', season {row.season_number}' if row.season_number is not None else '')
        item = _fetch_item(arr, row)
        if check_item(arr, item, row.season_number):
            return f'Updated {title} with the best release available now.'
        return f'No better release for {title} right now, so it was removed from the list.'


def set_status(candidate_id, status):
    """Dismisses ('dismissed') or restores ('new') a candidate."""
    with _app_context():
        row = _candidate(candidate_id)
        row.status, row.status_at = status, (datetime.utcnow() if status != 'new' else None)
        db.session.commit()
        return f"{'Dismissed' if status == 'dismissed' else 'Restored'} {row.release_title}."
