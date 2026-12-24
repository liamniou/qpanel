from app import app, db, Instance, ActionLog, OrphanedFile, ArrInstance, TrackerSeedTime, record_instance_status
from qbt_client import get_client, get_all_torrents
import arr_client
import metrics
from flask import flash
import logging
import traceback
from app import load_settings
import os
from notifications import send_notification
from app import TelegramMessage
from datetime import datetime, timedelta
from typing import Optional, Set, List, Tuple, Dict, Any
from urllib.parse import urlparse
from collections import defaultdict
import re
import gc

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def run_all_jobs():
    """
    Unified scheduler job that fetches torrents ONCE per instance and runs all tasks.
    This significantly reduces memory usage by avoiding redundant API calls.
    """
    from cross_seed_checker import pause_cross_seeded_torrents_for_instance
    
    with app.app_context():
        logger.info("=== Starting unified scheduler cycle ===")
        timer = metrics.CycleTimer()
        
        all_instances = Instance.query.all()
        
        # Cache for torrent data: {instance_id: {'client': client, 'torrents': torrents}}
        instance_cache: Dict[int, Dict[str, Any]] = {}
        
        # Phase 1: Fetch all torrent data once per instance
        logger.info("Phase 1: Fetching torrent data from all instances...")
        for instance in all_instances:
            try:
                client = get_client(instance)
                if client:
                    # app_version() raises when unreachable; get_all_torrents() would just return [].
                    version = client.app_version()
                    torrents = get_all_torrents(client)
                    instance_cache[instance.id] = {
                        'client': client,
                        'torrents': torrents,
                        'instance': instance
                    }
                    record_instance_status(instance.id, {'status': 'Online', 'version': version})
                    metrics.record_torrents(instance.id, torrents)
                    metrics.init_actions(instance.name)
                    logger.info(f"Fetched {len(torrents)} torrents from '{instance.name}'")
                else:
                    record_instance_status(instance.id, {'status': 'Offline', 'error': 'Could not connect.'})
                    metrics.record_torrents(instance.id, None)
                    logger.warning(f"Could not connect to instance '{instance.name}'")
            except Exception as e:
                record_instance_status(instance.id, {'status': 'Offline', 'error': str(e)})
                metrics.record_torrents(instance.id, None)
                logger.error(f"Error fetching torrents from '{instance.name}': {e}")
        timer.lap('fetch')

        # Phase 1b: Sonarr/Radarr status, shown in the sidebar
        for arr in ArrInstance.query.all():
            status = arr_client.check_status(arr, timeout=10)
            if status['status'] != 'Online':
                logger.warning(f"Could not reach '{arr.name}': {status['error']}")
        timer.lap('arr_status')
        
        # Phase 2: Run tag_unregistered_torrents
        logger.info("Phase 2: Checking for unregistered torrents...")
        for instance in Instance.query.filter_by(tag_unregistered_torrents=True).all():
            if instance.id in instance_cache:
                try:
                    cache = instance_cache[instance.id]
                    tag_unregistered_torrents_for_instance(
                        cache['instance'], 
                        cache['client'], 
                        cache['torrents']
                    )
                    db.session.commit()
                except Exception as e:
                    logger.error(f"Error in tag_unregistered_torrents for '{instance.name}': {e}")
                    db.session.rollback()
        timer.lap('unregistered')
        
        # Phase 3: Run tag_torrents_with_no_hard_links
        logger.info("Phase 3: Checking for torrents with no hard links...")
        nohl_instances = Instance.query.filter_by(tag_nohardlinks=True).all()
        arr_import_blocked = None
        if any(i.nohl_skip_arr_import_blocked for i in nohl_instances):
            arr_import_blocked = get_arr_import_blocked_hashes()
        for instance in nohl_instances:
            if instance.id in instance_cache:
                try:
                    cache = instance_cache[instance.id]
                    tag_torrents_with_no_hard_links(
                        cache['instance'], 
                        cache['client'], 
                        cache['torrents'],
                        arr_import_blocked if instance.nohl_skip_arr_import_blocked else set()
                    )
                    db.session.commit()
                except Exception as e:
                    logger.error(f"Error in tag_torrents_with_no_hard_links for '{instance.name}': {e}")
                    db.session.rollback()
        timer.lap('nohl')
        
        # Phase 3b: Clear category for arr downloads rejected as no upgrade for existing files
        logger.info("Phase 3b: Checking arr queues for downloads that are not an upgrade...")
        try:
            clear_category_for_not_upgrade(instance_cache)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error in clear_category_for_not_upgrade: {e}")
            db.session.rollback()
        timer.lap('arr_categories')
        
        # Phase 4: Apply rules
        logger.info("Phase 4: Applying rules...")
        for instance in all_instances:
            if instance.id in instance_cache:
                try:
                    cache = instance_cache[instance.id]
                    apply_rules_for_instance(
                        cache['instance'], 
                        cache['client'], 
                        cache['torrents']
                    )
                    db.session.commit()
                except Exception as e:
                    logger.error(f"Error in apply_rules for '{instance.name}': {e}")
                    db.session.rollback()
        timer.lap('rules')
        
        # Phase 5: Pause cross-seeded torrents
        logger.info("Phase 5: Checking for cross-seeded torrents...")
        for instance in Instance.query.filter_by(pause_cross_seeded_torrents=True).all():
            if instance.id in instance_cache:
                try:
                    cache = instance_cache[instance.id]
                    pause_cross_seeded_torrents_for_instance(
                        cache['instance'], 
                        cache['client'],
                        cache['torrents']
                    )
                except Exception as e:
                    logger.error(f"Error in pause_cross_seeded_torrents for '{instance.name}': {e}")
        timer.lap('cross_seed')
        
        # Phase 6: Detect orphaned files (uses cached torrent data)
        logger.info("Phase 6: Detecting orphaned files...")
        try:
            detect_orphaned_files_job_optimized(instance_cache)
        except Exception as e:
            logger.error(f"Error in detect_orphaned_files: {e}")
            db.session.rollback()
        timer.lap('orphaned')
        
        # Cleanup: Clear cache and force garbage collection
        logger.info("Cleanup: Releasing memory...")
        instance_cache.clear()
        gc.collect()
        
        timer.finish()
        logger.info("=== Unified scheduler cycle complete ===")


RULE_LIMIT_FIELDS = ('share_limit_ratio', 'share_limit_time', 'max_upload_speed', 'max_download_speed')
TORRENT_LIMIT_ATTRS = {
    'share_limit_ratio': 'ratio_limit',
    'share_limit_time': 'seeding_time_limit',
    'max_upload_speed': 'up_limit',
    'max_download_speed': 'dl_limit',
}

# qBittorrent 5.2+ rejects setShareLimits without these (older versions ignore them); "Default" keeps the global behaviour.
SHARE_LIMIT_DEFAULTS = {'share_limit_action': 'Default', 'share_limits_mode': 'Default'}


def rule_matches(rule, torrent, get_tracker_urls) -> bool:
    """True if ANY of the rule's comma-separated values matches the torrent's tags/trackers/category."""
    rule_values = [v.strip() for v in rule.condition_value.split(',') if v.strip()]
    if rule.condition_type == 'tag':
        current_tags = {t.strip() for t in torrent.tags.split(',') if t.strip()}
        return any(value in current_tags for value in rule_values)
    if rule.condition_type == 'tracker':
        return any(value in url for url in get_tracker_urls() for value in rule_values)
    if rule.condition_type == 'category':
        return (torrent.category or '') in rule_values
    return False


def load_tracker_seed_times() -> Dict[str, int]:
    """Seed times from Settings → Tracker seed times as {tracker (lowercase): minutes}."""
    return {row.tracker.lower(): row.seed_time for row in TrackerSeedTime.query.all()}


def tracker_seed_time(tracker_urls, seed_times) -> Optional[Tuple[int, str]]:
    """(minutes, tracker) of the longest seed time configured for any of the torrent's trackers, or None."""
    hosts = {urlparse(url).netloc.lower() for url in tracker_urls}
    return max(((seed_times[host], host) for host in hosts if host in seed_times), default=None)


def resolve_rules_for_torrent(rules, torrent, get_tracker_urls, seed_times=None):
    """
    Walks rules in order and returns (matched_rules, effective_limits).

    Every matching rule applies; a later rule overrides limits set by an earlier one.
    A matching rule with stop_processing ends the walk.
    A rule with use_tracker_seed_time takes its seeding time from seed_times (see tracker_seed_time)
    and falls back to its own share_limit_time when none of the torrent's trackers has one.
    """
    matched = []
    for rule in rules:
        if rule_matches(rule, torrent, get_tracker_urls):
            matched.append(rule)
            if rule.stop_processing:
                break

    effective = {}
    for rule in matched:
        for field in RULE_LIMIT_FIELDS:
            value = getattr(rule, field)
            if field == 'share_limit_time' and rule.use_tracker_seed_time and seed_times:
                tracker_time = tracker_seed_time(get_tracker_urls(), seed_times)
                if tracker_time is not None:
                    value = tracker_time[0]
            if value is not None:
                effective[field] = value
    return matched, effective


def is_pure_stop_rule(rule) -> bool:
    """A rule with "Stop processing other rules" and no limits of its own."""
    return (bool(rule.stop_processing) and not rule.use_tracker_seed_time
            and all(getattr(rule, field) is None for field in RULE_LIMIT_FIELDS))


def matching_pure_stop_rule(rules, torrent):
    """
    Returns the pure stop rule that ends the rule walk for this torrent, or None.

    Such torrents are excluded from automatic noHL tagging as well as from rules.
    """
    tracker_urls = None

    def get_tracker_urls():
        nonlocal tracker_urls
        if tracker_urls is None:
            tracker_urls = [tracker.url for tracker in torrent.trackers]
        return tracker_urls

    matched, _ = resolve_rules_for_torrent(rules, torrent, get_tracker_urls)
    if matched and is_pure_stop_rule(matched[-1]):
        return matched[-1]
    return None


def apply_rules_for_instance(instance, client, torrents):
    """
    Applies rules to a single instance.
    """
    logger.info(f"Checking rules for instance: {instance.name}")
    logger.debug(f"Found {len(torrents)} torrents in '{instance.name}'.")

    rules = list(instance.rules)  # already in this instance's configured order
    if not rules:
        return
    seed_times = load_tracker_seed_times() if any(rule.use_tracker_seed_time for rule in rules) else {}
    matches = {rule.id: 0 for rule in rules}

    for torrent in torrents:
        tracker_urls = None

        def get_tracker_urls():
            # Each access to torrent.trackers is an API call, so fetch at most once per torrent.
            nonlocal tracker_urls
            if tracker_urls is None:
                tracker_urls = [tracker.url for tracker in torrent.trackers]
            return tracker_urls

        matched, effective = resolve_rules_for_torrent(rules, torrent, get_tracker_urls, seed_times)
        for rule in matched:
            matches[rule.id] += 1
        if not effective:
            continue

        rule_names = ", ".join(f"'{rule.name}'" for rule in matched)
        if all(getattr(torrent, TORRENT_LIMIT_ATTRS[field]) == value for field, value in effective.items()):
            logger.debug(f"Torrent '{torrent.name}' already conforms to rule(s) {rule_names}. Skipping.")
            continue

        logger.info(f"Torrent '{torrent.name}' matched rule(s) {rule_names}. Applying limits.")

        # Set share limits only if a matched rule defines them
        if 'share_limit_ratio' in effective or 'share_limit_time' in effective:
            client.torrents_set_share_limits(
                torrent_hashes=torrent.hash,
                ratio_limit=effective.get('share_limit_ratio', -2),
                seeding_time_limit=effective.get('share_limit_time', -2),
                inactive_seeding_time_limit=-2,
                **SHARE_LIMIT_DEFAULTS,
            )

        if 'max_upload_speed' in effective:
            client.torrents_set_upload_limit(limit=effective['max_upload_speed'], torrent_hashes=torrent.hash)
        if 'max_download_speed' in effective:
            client.torrents_set_download_limit(limit=effective['max_download_speed'], torrent_hashes=torrent.hash)

        details_parts = []
        if 'share_limit_ratio' in effective:
            details_parts.append(f"Share Ratio: {effective['share_limit_ratio']}")
        if 'share_limit_time' in effective:
            seeding_time = f"Seeding Time: {effective['share_limit_time']}m"
            if seed_times and any(rule.use_tracker_seed_time for rule in matched):
                tracker_time = tracker_seed_time(get_tracker_urls(), seed_times)
                if tracker_time and tracker_time[0] == effective['share_limit_time']:
                    seeding_time += f" ({tracker_time[1]} seed time)"
            details_parts.append(seeding_time)
        if 'max_upload_speed' in effective:
            details_parts.append(f"Up: {effective['max_upload_speed'] // 1024}KiB/s")
        if 'max_download_speed' in effective:
            details_parts.append(f"Down: {effective['max_download_speed'] // 1024}KiB/s")
        if matched[-1].stop_processing:
            details_parts.append(f"stopped at '{matched[-1].name}'")

        label = "rule" if len(matched) == 1 else "rules"
        log_entry = ActionLog(instance_id=instance.id, action=f"Applied {label} {rule_names} to '{torrent.name}'", details=", ".join(details_parts))
        db.session.add(log_entry)
        metrics.count_action(instance.name, 'rule_applied')

    metrics.record_rule_matches(instance.id, matches)

def get_arr_import_blocked_hashes() -> Optional[Set[str]]:
    """
    Returns hashes of completed downloads waiting for import in any configured Sonarr/Radarr,
    or None if any arr queue couldn't be read (so callers can avoid tagging blindly).
    """
    from arr_client import find_import_blocked_hashes

    hashes: Set[str] = set()
    for arr in ArrInstance.query.all():
        try:
            hashes |= find_import_blocked_hashes(arr)
        except Exception as e:
            logger.error(f"Failed to read queue from arr instance '{arr.name}': {e}")
            return None
    logger.info(f"Found {len(hashes)} completed download(s) awaiting import in arr queues.")
    return hashes


def _torrent_file_links(instance, client, torrent):
    """[(mapped path, (st_dev, st_ino), st_nlink)] for the torrent's files under the instance's download directory."""
    links = []
    for file_info in client.torrents_files(torrent_hash=torrent.hash):
        # Construct the full path as qBittorrent sees it, then translate it to the path accessible by qPanel
        qbt_full_path = os.path.join(torrent.save_path, file_info.name)
        if not qbt_full_path.startswith(instance.qbt_download_dir):
            continue
        mapped_path = os.path.join(instance.mapped_download_dir, os.path.relpath(qbt_full_path, instance.qbt_download_dir))
        try:
            stat = os.stat(mapped_path)
        except FileNotFoundError:
            logger.debug(f"File not found: {mapped_path}. Skipping hard link check for this file.")
            continue
        links.append((mapped_path, (stat.st_dev, stat.st_ino), stat.st_nlink))
    return links


def tag_torrents_with_no_hard_links(instance, client, torrents, arr_import_blocked: Optional[Set[str]] = frozenset()):
    """
    Scheduled job to tag torrents with no hard links.

    Only hard links outside qBittorrent (e.g. Sonarr/Radarr's library) count: links between the instance's own
    torrent files, such as cross-seed link copies, don't keep a torrent from being tagged.

    Torrents whose hash is in arr_import_blocked are not tagged, since they are still waiting
    for (manual) import. arr_import_blocked=None means the arr state is unknown, so no new
    tags are added this cycle.
    """
    if not instance.qbt_download_dir or not instance.mapped_download_dir:
        logger.warning(f"Skipping no hard link check for instance '{instance.name}' because path mapping is not configured.")
        return

    try:
        logger.info(f"Checking for torrents with no hard links in '{instance.name}'.")

        rules = list(instance.rules)
        has_pure_stop_rule = any(is_pure_stop_rule(rule) for rule in rules)

        files_by_torrent = {}
        paths_by_inode = defaultdict(set)
        for torrent in torrents:
            files_by_torrent[torrent.hash] = _torrent_file_links(instance, client, torrent)
            for path, inode, _ in files_by_torrent[torrent.hash]:
                paths_by_inode[inode].add(path)

        for torrent in torrents:
            if has_pure_stop_rule:
                stop_rule = matching_pure_stop_rule(rules, torrent)
                if stop_rule is not None:
                    logger.debug(f"Skipping no hard link check for '{torrent.name}': matched stop rule '{stop_rule.name}'.")
                    continue

            # A file is linked outside qBittorrent if it has more links than paths among this instance's torrents.
            has_hard_link = any(nlink > len(paths_by_inode[inode]) for _, inode, nlink in files_by_torrent[torrent.hash])

            # Robustly check for and manage the 'noHL' tag
            current_tags = [t.strip() for t in torrent.tags.split(',') if t.strip()]
            has_noHL_tag = 'noHL' in current_tags

            if has_hard_link:
                if has_noHL_tag:
                    client.torrents_remove_tags(tags='noHL', torrent_hashes=torrent.hash)
                    metrics.count_action(instance.name, 'nohl_untagged')
                    logger.info(f"Removed 'noHL' tag from '{torrent.name}' as it now has hard links.")
                    
                    # Reset share limits to global settings when noHL tag is removed
                    client.torrents_set_share_limits(
                        torrent_hashes=torrent.hash,
                        ratio_limit=-1,  # Use global settings
                        seeding_time_limit=-1,  # Use global settings
                        inactive_seeding_time_limit=-1,  # Use global settings
                        **SHARE_LIMIT_DEFAULTS,
                    )
                    logger.info(f"Reset share limits for '{torrent.name}' to global settings.")
                    
                    # Log action
                    log_entry = ActionLog(
                        instance_id=instance.id,
                        action=f"Removed 'noHL' tag from '{torrent.name}'",
                        details="Torrent now has hard links outside qBittorrent. Share limits reset to global settings."
                    )
                    db.session.add(log_entry)
            else:
                if not has_noHL_tag:
                    if torrent.completion_on > 0:
                        completion_time = datetime.fromtimestamp(torrent.completion_on)
                        if datetime.now() - completion_time > timedelta(hours=1):
                            if arr_import_blocked is None:
                                logger.info(f"Not tagging '{torrent.name}' with 'noHL': Sonarr/Radarr queue state is unknown.")
                                continue
                            if torrent.hash.lower() in arr_import_blocked:
                                logger.info(f"Not tagging '{torrent.name}' with 'noHL': it is awaiting import in Sonarr/Radarr.")
                                continue
                            client.torrents_add_tags(tags='noHL', torrent_hashes=torrent.hash)
                            metrics.count_action(instance.name, 'nohl_tagged')
                            logger.info(f"Added 'noHL' tag to '{torrent.name}' as it has no hard links outside qBittorrent and was completed over an hour ago.")
                            details = "No hard links outside qBittorrent; completed over an hour ago."

                            # Remove specified categories when noHL tag is set
                            if instance.remove_category_on_nohl_removal and instance.nohl_removal_categories:
                                categories_to_remove = [c.strip() for c in instance.nohl_removal_categories.split(',') if c.strip()]
                                current_category = torrent.category.strip() if torrent.category else ''
                                if current_category in categories_to_remove:
                                    client.torrents_set_category(category='', torrent_hashes=torrent.hash)
                                    metrics.count_action(instance.name, 'category_removed')
                                    logger.info(f"Removed category '{current_category}' from '{torrent.name}' after noHL tag was set.")
                                    details += f" Removed category '{current_category}'."

                            db.session.add(ActionLog(instance_id=instance.id, action=f"Tagged '{torrent.name}' as noHL", details=details))
        
    except Exception as e:
        logger.error(f"Failed to check for no hard links for {instance.name}: {e}")

def clear_category_for_not_upgrade(instance_cache):
    """
    Removes the qBittorrent category from torrents that Sonarr/Radarr refuse to import because
    they are no upgrade for existing files: by custom formats and/or by quality, as enabled on the
    arr instance. Without its category the arr stops tracking the download, so it disappears from the arr queue while the torrent keeps seeding.
    """
    from arr_client import find_not_upgrade_downloads

    for arr in ArrInstance.query.all():
        if not (arr.remove_category_on_cf_not_upgrade or arr.remove_category_on_quality_not_upgrade):
            continue
        try:
            rejected = find_not_upgrade_downloads(
                arr,
                custom_format=bool(arr.remove_category_on_cf_not_upgrade),
                quality=bool(arr.remove_category_on_quality_not_upgrade),
            )
        except Exception as e:
            logger.error(f"Failed to read queue from arr instance '{arr.name}': {e}")
            continue

        logger.info(f"'{arr.name}' has {len(rejected)} download(s) stuck because they are not an upgrade.")
        if not rejected:
            continue

        for cache in instance_cache.values():
            instance, client = cache['instance'], cache['client']
            for torrent in cache['torrents']:
                if torrent.hash.lower() not in rejected or not torrent.category:
                    continue
                old_category = torrent.category
                reason = rejected[torrent.hash.lower()]
                try:
                    client.torrents_set_category(category='', torrent_hashes=torrent.hash)
                    torrent.category = ''
                except Exception as e:
                    logger.error(f"Failed to clear category for '{torrent.name}' on '{instance.name}': {e}")
                    continue
                metrics.count_action(instance.name, 'category_removed')
                logger.info(f"Removed category '{old_category}' from '{torrent.name}' on '{instance.name}' ({arr.name}: {reason}).")
                db.session.add(ActionLog(
                    instance_id=instance.id,
                    action=f"Removed category '{old_category}' from '{torrent.name}'",
                    details=f"{arr.name}: {reason} for existing file(s); removed from {arr.arr_type} queue."
                ))

def tag_unregistered_torrents_for_instance(instance, client, torrents):
    """Tags torrents with 'unregistered' if their tracker status indicates they are no longer registered."""
    UNREGISTERED_STATUS_SUBSTRINGS = [
        "unregistered",
        "Torrent has been deleted",
        "Torrent not registered with this tracker",
        "Torrent is not authorized for use on this tracker",
        "This torrent does not exist",
        "Torrent not found"
    ]
    
    for torrent in torrents:
        is_unregistered = False
        offending_msg = ""
        for tracker in torrent.trackers:
            for status_substring in UNREGISTERED_STATUS_SUBSTRINGS:
                if status_substring.lower() in tracker.msg.lower():
                    is_unregistered = True
                    offending_msg = tracker.msg
                    break
            if is_unregistered:
                break

        # Robustly check for and manage the 'unregistered' tag
        current_tags = [t.strip() for t in torrent.tags.split(',') if t.strip()]
        has_unregistered_tag = 'unregistered' in current_tags

        if is_unregistered:
            if not has_unregistered_tag:
                client.torrents_add_tags(tags='unregistered', torrent_hashes=torrent.hash)
                metrics.count_action(instance.name, 'unregistered_tagged')
                logger.info(f"Tagged '{torrent.name}' as unregistered on {instance.name}.")
                log_entry = ActionLog(instance_id=instance.id, action=f"Tagged '{torrent.name}' as unregistered", details=f"Tracker status: {offending_msg}")
                db.session.add(log_entry)

                # Send notification
                settings = load_settings()
                message = f"Tagged '{torrent.name}' as unregistered on '{instance.name}'.\nTracker status: {offending_msg}"
                if send_notification(message, settings, parse_mode='HTML'):
                    new_message = TelegramMessage(message=message)
                    db.session.add(new_message)
        else:
            if has_unregistered_tag:
                client.torrents_remove_tags(tags='unregistered', torrent_hashes=torrent.hash)
                metrics.count_action(instance.name, 'unregistered_untagged')
                logger.info(f"Removed 'unregistered' tag from '{torrent.name}' on {instance.name}.")
                
                # Reset share limits to global settings when unregistered tag is removed
                client.torrents_set_share_limits(
                    torrent_hashes=torrent.hash,
                    ratio_limit=-1,  # Use global settings
                    seeding_time_limit=-1,  # Use global settings
                    inactive_seeding_time_limit=-1,  # Use global settings
                    **SHARE_LIMIT_DEFAULTS,
                )
                logger.info(f"Reset share limits for '{torrent.name}' to global settings.")
                
                log_entry = ActionLog(instance_id=instance.id, action=f"Removed 'unregistered' tag from '{torrent.name}'", details="Tracker status is now normal. Share limits reset to global settings.")
                db.session.add(log_entry)


# Legacy job functions kept for backwards compatibility (can be removed later)
def apply_rules_job():
    """Legacy: Scheduled job to apply all defined rules to all instances."""
    run_all_jobs()

def tag_unregistered_torrents_job():
    """Legacy: Scheduled job to tag unregistered torrents."""
    run_all_jobs()

def tag_torrents_with_no_hard_links_job():
    """Legacy: Scheduled job to tag torrents with no hard links."""
    run_all_jobs()

def detect_orphaned_files_job():
    """Legacy: Scheduled job to detect orphaned files."""
    run_all_jobs()


def _map_qbt_path_to_local(instance: Instance, qbt_path: str) -> Optional[str]:
    """Translate a qBittorrent-visible path to the local filesystem path using the instance mapping.

    Returns None if mapping is not configured or the path does not fall under the mapped root.
    """
    if not instance.qbt_download_dir or not instance.mapped_download_dir:
        return None
    try:
        normalized_qbt_root = os.path.realpath(os.path.normpath(instance.qbt_download_dir))
        normalized_local_root = os.path.realpath(os.path.normpath(instance.mapped_download_dir))
        normalized_qbt_path = os.path.realpath(os.path.normpath(qbt_path))

        if os.path.commonpath([normalized_qbt_path, normalized_qbt_root]) == normalized_qbt_root:
            rel = os.path.relpath(normalized_qbt_path, normalized_qbt_root)
            return os.path.realpath(os.path.normpath(os.path.join(normalized_local_root, rel)))
        return None
    except Exception:
        return None

def _collect_expected_local_paths_from_cache(instance: Instance, client, torrents, group_mapped_root: Optional[str] = None) -> Set[str]:
    """Build a set of expected file paths using pre-fetched torrent data.
    
    This is the optimized version that doesn't re-fetch torrents.
    """
    expected: Set[str] = set()
    group_root_real = os.path.realpath(os.path.normpath(group_mapped_root)) if group_mapped_root else None
    logger.debug(f"Collecting expected paths for instance '{instance.name}' (qbt_dir: {instance.qbt_download_dir}, mapped_dir: {instance.mapped_download_dir})")
    logger.debug(f"Processing {len(torrents)} torrents from instance '{instance.name}'")
    
    for torrent in torrents:
        try:
            files = client.torrents_files(torrent_hash=torrent.hash)
            torrent_save_path = torrent.save_path
            
            for f in files:
                qbt_full_path = os.path.join(torrent_save_path, f.name)
                local_path = _map_qbt_path_to_local(instance, qbt_full_path)
                if local_path:
                    real_local = os.path.realpath(local_path)
                    expected.add(real_local)
                    continue
                    
                # Fallback: if qbt path is already under the group mapped root, accept it
                if group_root_real:
                    qbt_real = os.path.realpath(os.path.normpath(qbt_full_path))
                    try:
                        if os.path.commonpath([qbt_real, group_root_real]) == group_root_real:
                            expected.add(qbt_real)
                    except Exception:
                        pass
                else:
                    # No group root, but maybe qbt path is directly usable
                    qbt_real = os.path.realpath(os.path.normpath(qbt_full_path))
                    expected.add(qbt_real)
        except Exception as e:
            logger.warning(f"Error processing torrent {torrent.name}: {e}")
            continue
    
    logger.info(f"Instance '{instance.name}' contributed {len(expected)} expected paths")
    return expected

def _collect_inodes(paths: Set[str]) -> Set[Tuple[int, int]]:
    """Return a set of (st_dev, st_ino) for the given file paths that exist."""
    inodes: Set[Tuple[int, int]] = set()
    for p in paths:
        try:
            st = os.stat(p)
            inodes.add((st.st_dev, st.st_ino))
        except (FileNotFoundError, PermissionError):
            continue
    return inodes

def _find_orphaned_files(mapped_root: str, expected_paths: Set[str], expected_inodes: Set[Tuple[int, int]], min_age_days: int, ignore_patterns: Optional[List[str]] = None) -> List[str]:
    """Walk the mapped root and find files not present in expected paths, older than threshold."""
    orphans: List[str] = []
    if not mapped_root or not os.path.isdir(mapped_root):
        return orphans
    now = datetime.now().timestamp()
    min_age_seconds = max(0, min_age_days) * 24 * 3600
    compiled: List[re.Pattern] = []
    if ignore_patterns:
        for p in ignore_patterns:
            try:
                compiled.append(re.compile(p))
            except re.error:
                # Skip invalid regex
                continue
    real_root = os.path.realpath(mapped_root)
    for dirpath, dirnames, filenames in os.walk(real_root):
        for filename in filenames:
            full_path = os.path.realpath(os.path.normpath(os.path.join(dirpath, filename)))
            # Apply ignore patterns, if any
            if compiled and any(rx.search(full_path) for rx in compiled):
                continue
            if full_path in expected_paths:
                continue
            try:
                stat = os.stat(full_path)
                age = now - stat.st_mtime
                # If the inode matches a known expected file, skip
                if (stat.st_dev, stat.st_ino) in expected_inodes:
                    continue
                if age >= min_age_seconds:
                    orphans.append(full_path)
            except FileNotFoundError:
                # File disappeared during scan; ignore
                continue
            except PermissionError:
                # Ignore unreadable files
                continue
    return orphans

def detect_orphaned_files_job_optimized(instance_cache: Dict[int, Dict[str, Any]]):
    """Optimized orphaned files detection using pre-fetched torrent data.
    
    This version uses the instance_cache from run_all_jobs() instead of re-fetching torrents.
    """
    # Get instances with orphan scanning enabled and path mappings configured
    scan_enabled_instances = [
        i for i in Instance.query.filter_by(orphaned_scan_enabled=True).all()
        if i.qbt_download_dir and i.mapped_download_dir
    ]
    
    if not scan_enabled_instances:
        logger.info("No instances with orphan scanning enabled")
        return

    # Get ALL instances with path mappings for building expected paths
    all_mapped_instances = [
        i for i in Instance.query.all()
        if i.qbt_download_dir and i.mapped_download_dir
    ]

    # Collect ALL expected files from ALL instances using cached data
    global_expected_paths: Set[str] = set()
    for inst in all_mapped_instances:
        if inst.id not in instance_cache:
            logger.warning(f"No cached data for instance '{inst.name}'")
            continue
        try:
            cache = instance_cache[inst.id]
            inst_paths = _collect_expected_local_paths_from_cache(
                cache['instance'], 
                cache['client'], 
                cache['torrents']
            )
            global_expected_paths |= inst_paths
        except Exception as e:
            logger.error(f"Error collecting paths from instance '{inst.name}': {e}")
            continue

    logger.info(f"Total global expected paths: {len(global_expected_paths)}")
    if not global_expected_paths:
        logger.warning("No expected paths found across all instances")
        return

    global_expected_inodes = _collect_inodes(global_expected_paths)
    logger.info(f"Total global expected inodes: {len(global_expected_inodes)}")

    # Process each instance with orphan scanning enabled
    for instance in scan_enabled_instances:
        try:
            min_age_days = instance.orphaned_min_age_days or 7
            ignore_patterns_raw = instance.orphaned_ignore_patterns or ''
            ignore_patterns = [p.strip() for p in ignore_patterns_raw.splitlines() if p.strip()]
            
            mapped_root = os.path.realpath(os.path.normpath(instance.mapped_download_dir))
            logger.info(f"Scanning mapped root '{mapped_root}' for orphans (instance: {instance.name})")
            
            orphaned = _find_orphaned_files(mapped_root, global_expected_paths, global_expected_inodes, min_age_days, ignore_patterns)
            logger.info(f"Found {len(orphaned)} orphaned files for instance '{instance.name}'")
            
            if orphaned:
                # Get existing orphaned file paths for this instance to avoid duplicates
                existing_paths = {
                    of.file_path for of in OrphanedFile.query.filter_by(instance_id=instance.id).all()
                }
                
                new_orphans = [o for o in orphaned if o not in existing_paths]
                logger.info(f"Found {len(new_orphans)} NEW orphaned files for instance '{instance.name}'")
                
                for orphan_path in new_orphans:
                    try:
                        stat = os.stat(orphan_path)
                        file_size = stat.st_size
                        file_mtime = datetime.fromtimestamp(stat.st_mtime)
                    except (FileNotFoundError, PermissionError):
                        file_size = None
                        file_mtime = None
                    
                    db.session.add(OrphanedFile(
                        instance_id=instance.id,
                        file_path=orphan_path,
                        file_size=file_size,
                        file_mtime=file_mtime
                    ))
                
                if new_orphans:
                    db.session.commit()
                    logger.info(f"Saved {len(new_orphans)} new orphaned files for instance '{instance.name}'")
            
            # Clean up entries for files that no longer exist or are no longer orphaned
            existing_entries = OrphanedFile.query.filter_by(instance_id=instance.id).all()
            for entry in existing_entries:
                if not os.path.exists(entry.file_path) or entry.file_path in global_expected_paths:
                    db.session.delete(entry)
            db.session.commit()
            
        except Exception as e:
            logging.error(f"An unexpected error occurred in detect_orphaned_files_job for instance '{instance.name}': {e}")
            db.session.rollback()
    
    # Force garbage collection after processing large data structures
    global_expected_paths.clear()
    global_expected_inodes.clear()
    gc.collect()
