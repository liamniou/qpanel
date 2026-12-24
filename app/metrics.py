"""Prometheus metrics for /metrics.

The scheduler records its latest figures here; the /metrics view passes in the current instances, rule
assignments, orphaned file totals and found upgrades from the database, so deleted or renamed instances and
rules don't leave stale series behind.
"""
import threading
import time

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, generate_latest
from prometheus_client.core import GaugeMetricFamily

CONTENT_TYPE = CONTENT_TYPE_LATEST

ACTION_NAMES = (
    'rule_applied', 'nohl_tagged', 'nohl_untagged', 'unregistered_tagged', 'unregistered_untagged',
    'cross_seed_paused', 'category_removed',
)
ACTIONS = Counter('qpanel_actions', 'Changes qPanel made to torrents.', ['qbit_instance', 'action'])

# Tags whose torrents are counted per instance.
COUNTED_TAGS = ('noHL', 'unregistered')

_lock = threading.Lock()
_torrent_stats = {}  # instance id -> {'torrents': n, 'tags': {tag: (count, size_bytes)}}
_rule_matches = {}   # instance id -> {rule id: matched torrents}
_cycle = {}          # 'finished', 'duration', 'phases': {phase: seconds}


def count_action(instance_name, action):
    ACTIONS.labels(instance_name, action).inc()


def init_actions(instance_name):
    """Creates the instance's action counters at 0, so increase() also sees their first change."""
    for action in ACTION_NAMES:
        ACTIONS.labels(instance_name, action)


def record_torrents(instance_id, torrents):
    """Torrent and tag counts from the instance's torrent list; None if it couldn't be fetched."""
    if torrents is None:
        with _lock:
            _torrent_stats.pop(instance_id, None)
        return
    tags = {tag: [0, 0] for tag in COUNTED_TAGS}
    for torrent in torrents:
        torrent_tags = {t.strip() for t in (torrent.tags or '').split(',')}
        for tag in COUNTED_TAGS:
            if tag in torrent_tags:
                tags[tag][0] += 1
                tags[tag][1] += torrent.size or 0
    with _lock:
        _torrent_stats[instance_id] = {'torrents': len(torrents), 'tags': {tag: tuple(v) for tag, v in tags.items()}}


def record_rule_matches(instance_id, matches):
    with _lock:
        _rule_matches[instance_id] = dict(matches)


class CycleTimer:
    """Times the phases of a scheduler cycle: call lap(phase) after each phase (it returns the seconds) and finish() at the end."""

    def __init__(self):
        self.started = self._last = time.monotonic()
        self.phases = {}

    def lap(self, phase):
        now = time.monotonic()
        seconds = self.phases[phase] = now - self._last
        self._last = now
        return seconds

    def finish(self):
        with _lock:
            # Jobs have their own intervals, so a cycle may not run all of them: keep the others' last durations.
            _cycle.update(finished=time.time(), duration=time.monotonic() - self.started,
                          phases={**_cycle.get('phases', {}), **self.phases})


class _Families:
    def __init__(self, families):
        self._families = families

    def collect(self):
        return self._families


def _state_families(instances, orphans, statuses, arr_instances):
    up = GaugeMetricFamily('qpanel_instance_up', 'Whether qPanel reached the qBittorrent instance on its last check.', labels=['qbit_instance'])
    orphan_count = GaugeMetricFamily('qpanel_orphaned_files', 'Files in the download directory that no torrent uses, from the last orphaned files scan.', labels=['qbit_instance'])
    orphan_size = GaugeMetricFamily('qpanel_orphaned_files_size_bytes', 'Total size of the orphaned files.', labels=['qbit_instance'])
    torrents = GaugeMetricFamily('qpanel_torrents', 'Torrents on the instance at the start of the last scheduler cycle.', labels=['qbit_instance'])
    tagged = GaugeMetricFamily('qpanel_tagged_torrents', 'Torrents with the tag at the start of the last scheduler cycle.', labels=['qbit_instance', 'tag'])
    tagged_size = GaugeMetricFamily('qpanel_tagged_torrents_size_bytes', 'Total size of the torrents with the tag.', labels=['qbit_instance', 'tag'])
    matched = GaugeMetricFamily('qpanel_rule_matched_torrents', 'Torrents the rule matched in the last scheduler cycle (rules after a matching stop rule are not evaluated).', labels=['qbit_instance', 'rule'])
    upgrades = GaugeMetricFamily('qpanel_upgrades_available', 'Better releases found by the upgrade checks that are neither grabbed nor dismissed.', labels=['arr_instance'])
    last_run = GaugeMetricFamily('qpanel_scheduler_last_run_timestamp_seconds', 'When the last complete scheduler cycle finished (Unix time).')
    duration = GaugeMetricFamily('qpanel_scheduler_last_run_duration_seconds', 'How long the last complete scheduler cycle took.')
    phases = GaugeMetricFamily('qpanel_scheduler_phase_duration_seconds', 'How long each phase took in the last scheduler cycle that ran it.', labels=['phase'])

    with _lock:
        torrent_stats = dict(_torrent_stats)
        rule_matches = dict(_rule_matches)
        cycle = dict(_cycle)

    for instance in instances:
        name = instance['name']
        status = statuses.get(instance['id'])
        if status:
            up.add_metric([name], 1 if status.get('status') == 'Online' else 0)
        count, size = orphans.get(instance['id'], (0, 0))
        if instance['orphaned_scan_enabled'] or count:
            orphan_count.add_metric([name], count)
            orphan_size.add_metric([name], size)
        stats = torrent_stats.get(instance['id'])
        if stats:
            torrents.add_metric([name], stats['torrents'])
            for tag, (tag_count, tag_size) in stats['tags'].items():
                tagged.add_metric([name, tag], tag_count)
                tagged_size.add_metric([name, tag], tag_size)
        matches = rule_matches.get(instance['id'], {})
        for rule_id, rule_name in instance['rules']:
            if rule_id in matches:
                matched.add_metric([name, rule_name], matches[rule_id])

    for arr in arr_instances:
        if arr['upgrade_enabled'] or arr['upgrades_available']:
            upgrades.add_metric([arr['name']], arr['upgrades_available'])

    if cycle:
        last_run.add_metric([], cycle['finished'])
        duration.add_metric([], cycle['duration'])
        for phase, seconds in cycle['phases'].items():
            phases.add_metric([phase], seconds)

    return [up, orphan_count, orphan_size, torrents, tagged, tagged_size, matched, upgrades, last_run, duration, phases]


def render(instances, orphans, statuses, arr_instances):
    """
    Exposition text for /metrics.

    instances: [{'id', 'name', 'orphaned_scan_enabled', 'rules': [(rule id, rule name), ...]}]
    orphans: {instance id: (file count, total bytes)}
    statuses: {instance id: {'status': 'Online' | 'Offline', ...}}
    arr_instances: [{'name', 'upgrade_enabled', 'upgrades_available'}] (Sonarr/Radarr)
    """
    return generate_latest(REGISTRY) + generate_latest(_Families(_state_families(instances, orphans, statuses, arr_instances)))
