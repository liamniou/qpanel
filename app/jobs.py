"""
The scheduler's jobs: what they are, how often they run, and which are running or waiting to.

This module doesn't import app, which exists twice while qPanel runs (as __main__ and as app), so the
scheduler and the web pages share the state kept here. scheduler.py does the actual work.
"""
import threading
from collections import Counter
from datetime import timedelta

# In the order they run: a job may depend on what an earlier one changed.
JOBS = {
    'status': ('Instance status', 'Checks that qBittorrent, Sonarr and Radarr are reachable, and counts torrents for the metrics.'),
    'unregistered': ('Tag unregistered torrents', 'Tags torrents their tracker no longer knows, and untags them if it does again.'),
    'nohl': ('Tag torrents without hard links', 'Adds or removes the noHL tag.'),
    'arr_categories': ('Queue cleanup', 'Clears the category of downloads Sonarr/Radarr refuse because they are not an upgrade.'),
    'rules': ('Seeding rules', "Applies each instance's seeding rules."),
    'cross_seed': ('Pause cross-seeded torrents', 'Pauses torrents with the same name as a paused one.'),
    'orphaned': ('Find orphaned files', 'Looks for files in the download directories that no torrent uses.'),
}
DEFAULT_INTERVAL_MINUTES = 10
MAX_INTERVAL_MINUTES = 60 * 24 * 30
# How often the scheduler looks for due jobs.
TICK_SECONDS = 60


def intervals(settings):
    """{job: minutes between runs}. Jobs without their own interval use the one all jobs used to share."""
    shared = settings.get('scheduler_interval_minutes') or DEFAULT_INTERVAL_MINUTES
    own = settings.get('job_intervals') or {}
    return {key: own.get(key) or shared for key in JOBS}


def due(last_runs, job_intervals, now):
    """Jobs whose interval has passed since they last ran (last_runs: {job: datetime}), or that never ran."""
    # Ticks aren't exactly on time; without some slack a job would often wait for the one after.
    slack = timedelta(seconds=TICK_SECONDS / 2)
    return [key for key in JOBS
            if last_runs.get(key) is None or now - last_runs[key] >= timedelta(minutes=job_intervals[key]) - slack]


class JobResult:
    """What a job did: counts of its changes, or a summary, and what went wrong."""

    def __init__(self):
        self.enabled = False  # whether anything is set up for the job to do
        self.summary = None
        self.counts = Counter()
        self.errors = []

    def add(self, counts):
        """Adds a job function's {what: how many}; returns its 'error', if any."""
        counts = dict(counts)
        error = counts.pop('error', None)
        self.counts.update(counts)
        return error

    def as_dict(self, seconds):
        if self.errors:
            state = 'error'
        else:
            state = 'ok' if self.enabled else 'off'
        message = self.summary
        if message is None:
            changes = ', '.join(f'{count:,} {what}' for what, count in self.counts.items() if count)
            message = 'Not turned on for any instance.' if state == 'off' else f"{changes or 'No changes'}."
        return {'state': state, 'message': message, 'errors': self.errors, 'seconds': round(seconds, 1)}


class JobQueue:
    """Jobs waiting for the next pass, and those of the pass under way. Only one pass runs at a time."""

    def __init__(self):
        self._pass_lock = threading.Lock()
        self._lock = threading.Lock()
        self._requested = set()
        self._remaining = []

    def request(self, keys):
        """Asks for the jobs to run in the next pass, except those the current one has yet to start."""
        with self._lock:
            self._requested.update(key for key in keys if key in JOBS and key not in self._remaining[1:])

    def run(self, run_pass, find_due=None, wait=False):
        """
        Calls run_pass(jobs) with the requested jobs and those find_due() returns, in order. If a pass is
        running, waits for it to end (wait) or does nothing. run_pass calls done(job) after each job.
        Returns whether it ran any jobs.
        """
        if not self._pass_lock.acquire(blocking=wait):
            return False
        try:
            also = set(find_due()) if find_due else set()
            with self._lock:
                keys = [key for key in JOBS if key in self._requested or key in also]
                self._remaining = list(keys)
                self._requested.clear()
            if keys:
                run_pass(keys)
            return bool(keys)
        finally:
            with self._lock:
                self._remaining = []
            self._pass_lock.release()

    def done(self, key):
        with self._lock:
            if key in self._remaining:
                self._remaining.remove(key)

    def state(self, key):
        """'running', 'queued' or None"""
        with self._lock:
            if self._remaining and self._remaining[0] == key:
                return 'running'
            return 'queued' if key in self._remaining or key in self._requested else None


queue = JobQueue()
