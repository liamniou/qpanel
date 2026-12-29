from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, Response
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
import uuid
import time
import json
import os
import re
import threading
from urllib.parse import urlparse
import jobs
import metrics
import arr_client
from qbt_client import get_client, get_all_torrents, status_client, forget_status_client
from apscheduler.schedulers.background import BackgroundScheduler
from datetime import datetime, timedelta, timezone

# --- PATHS ---
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')

# --- SETTINGS ---
SETTINGS_FILE = os.path.join(DATA_DIR, 'settings.json')
DEFAULT_SETTINGS = {
    'scheduler_interval_minutes': 10,
    'cache_duration_minutes': 10,
    'telegram_bot_token': '',
    'telegram_chat_id': '',
    'telegram_notification_enabled': False,
    'discord_webhook_url': '',
    'discord_notification_enabled': False
}

def load_settings():
    try:
        with open(SETTINGS_FILE, 'r') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return DEFAULT_SETTINGS

def save_settings(settings):
    with open(SETTINGS_FILE, 'w') as f:
        json.dump(settings, f, indent=4)

# --- UPGRADE CHECKS (Upgradinatorr-style, see upgrade_search.py) ---
UPGRADE_DEFAULT_TAG = 'upgradinatorr'
UPGRADE_DEFAULT_COUNTS = {'radarr': 10, 'sonarr': 5}
UPGRADE_DEFAULT_INTERVAL_HOURS = 6
UPGRADE_DEFAULT_STATUS = {'radarr': 'released', 'sonarr': ''}
UPGRADE_STATUS_OPTIONS = {
    'radarr': (('', 'Any'), ('released', 'Released'), ('inCinemas', 'In cinemas'), ('announced', 'Announced')),
    'sonarr': (('', 'Any'), ('continuing', 'Continuing'), ('ended', 'Ended'), ('upcoming', 'Upcoming')),
}
UPGRADE_MAX_COUNT = 100
UPGRADE_MAX_INTERVAL_HOURS = 24 * 30
# Arr tag labels: lowercase letters, digits and hyphens.
ARR_TAG_PATTERN = re.compile(r'^[a-z0-9-]+$')

# Ensure the data directory exists
os.makedirs(DATA_DIR, exist_ok=True)

app = Flask(__name__)
app.secret_key = 'supersecretkey'
app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite:///{os.path.join(DATA_DIR, 'qpanel.db')}"
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# SQLite blocks readers while a commit is written, which can take a while on a busy disk: wait rather than fail.
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'connect_args': {'timeout': 30}}
# Cache-busting token for static assets so browsers pick up CSS changes after an upgrade.
app.config['ASSET_VERSION'] = int(os.path.getmtime(os.path.join(BASE_DIR, 'static', 'css', 'style.css')))
# Static URLs carry ASSET_VERSION, so browsers can keep the files instead of asking for them again on every page.
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 365 * 24 * 3600
db = SQLAlchemy(app)
migrate = Migrate(app, db)

# Association table for the many-to-many relationship between Instance and Rule
instance_rules = db.Table('instance_rules',
    db.Column('instance_id', db.Integer, db.ForeignKey('instance.id'), primary_key=True),
    db.Column('rule_id', db.Integer, db.ForeignKey('rule.id'), primary_key=True),
    # Evaluation order of the rule on this instance (ascending).
    db.Column('position', db.Integer)
)

class Instance(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    host = db.Column(db.String(200), nullable=False)
    username = db.Column(db.String(100))
    password = db.Column(db.String(100))
    rules = db.relationship('Rule', secondary=instance_rules, lazy='subquery',
        order_by=[instance_rules.c.position, instance_rules.c.rule_id],
        backref=db.backref('instances', lazy=True))
    logs = db.relationship('ActionLog', backref='instance', lazy=True, cascade="all, delete-orphan")
    qbt_download_dir = db.Column(db.String(500))
    mapped_download_dir = db.Column(db.String(500))
    tag_nohardlinks = db.Column(db.Boolean, default=False)
    remove_category_on_nohl_removal = db.Column(db.Boolean, default=False)
    nohl_removal_categories = db.Column(db.Text, default='')
    nohl_skip_arr_import_blocked = db.Column(db.Boolean, default=False)
    pause_cross_seeded_torrents = db.Column(db.Boolean, default=False)
    tag_unregistered_torrents = db.Column(db.Boolean, default=False)
    orphaned_scan_enabled = db.Column(db.Boolean, default=False)
    orphaned_min_age_days = db.Column(db.Integer, default=7)
    orphaned_ignore_patterns = db.Column(db.Text, default='')
    orphaned_files = db.relationship('OrphanedFile', backref='instance', lazy=True, cascade="all, delete-orphan")

    def __repr__(self):
        return f'<Instance {self.name}>'

class Rule(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    condition_type = db.Column(db.String(50), nullable=False)  # 'tracker' or 'tag'
    condition_value = db.Column(db.String(255), nullable=False)
    share_limit_ratio = db.Column(db.Float)
    share_limit_time = db.Column(db.Integer)  # in minutes
    max_upload_speed = db.Column(db.Integer)  # in bytes/s
    max_download_speed = db.Column(db.Integer)  # in bytes/s
    # When this rule matches, rules after it are not evaluated for that torrent.
    stop_processing = db.Column(db.Boolean, default=False)
    # Seeding time limit comes from the torrent's tracker (TrackerSeedTime); share_limit_time is the fallback.
    use_tracker_seed_time = db.Column(db.Boolean, default=False)

class TrackerSeedTime(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    # Announce host as listed for tracker rules, e.g. 'tracker.example.org' or 'tracker.example.org:2710'.
    tracker = db.Column(db.String(255), nullable=False, unique=True)
    seed_time = db.Column(db.Integer, nullable=False)  # in minutes

class TelegramMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    message = db.Column(db.Text, nullable=False)

class ActionLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), nullable=False)
    action = db.Column(db.String(255), nullable=False)
    details = db.Column(db.Text, nullable=True)

class ArrInstance(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    arr_type = db.Column(db.String(20), nullable=False)  # 'sonarr' or 'radarr'
    url = db.Column(db.String(200), nullable=False)
    api_key = db.Column(db.String(100), nullable=False)
    remove_category_on_cf_not_upgrade = db.Column(db.Boolean, default=False)
    remove_category_on_quality_not_upgrade = db.Column(db.Boolean, default=False)
    # Upgrade checks (see upgrade_search.py). Empty columns mean the defaults from upgrade_settings().
    upgrade_enabled = db.Column(db.Boolean, default=False)
    upgrade_count = db.Column(db.Integer)
    upgrade_interval_hours = db.Column(db.Integer)
    upgrade_tag = db.Column(db.String(100))
    upgrade_ignore_tag = db.Column(db.String(100))
    upgrade_status = db.Column(db.String(20))  # '' = any status
    upgrade_quality_profile_id = db.Column(db.Integer)
    upgrade_restart_rounds = db.Column(db.Boolean)
    upgrade_last_run = db.Column(db.DateTime)
    upgrade_last_result = db.Column(db.Text)  # JSON summary of the last check
    # Sonarr: JSON {"series": id, "seasons": [season numbers]} of a series a check stopped part-way through.
    upgrade_resume = db.Column(db.Text)
    upgrade_candidates = db.relationship('UpgradeCandidate', backref='arr_instance', lazy=True, cascade="all, delete-orphan")

    @property
    def item_label(self):
        return 'movies' if self.arr_type == 'radarr' else 'series'

    def upgrade_settings(self):
        return {
            'enabled': bool(self.upgrade_enabled),
            'count': self.upgrade_count or UPGRADE_DEFAULT_COUNTS.get(self.arr_type, 5),
            'interval_hours': self.upgrade_interval_hours or UPGRADE_DEFAULT_INTERVAL_HOURS,
            'tag': self.upgrade_tag or UPGRADE_DEFAULT_TAG,
            'ignore_tag': self.upgrade_ignore_tag or '',
            'status': self.upgrade_status if self.upgrade_status is not None else UPGRADE_DEFAULT_STATUS.get(self.arr_type, ''),
            'quality_profile_id': self.upgrade_quality_profile_id,
            'restart_rounds': self.upgrade_restart_rounds is not False,
        }

    @property
    def upgrade_last(self):
        try:
            return json.loads(self.upgrade_last_result) if self.upgrade_last_result else None
        except ValueError:
            return None

    @property
    def upgrade_next_run(self):
        """When the next scheduled check is due (UTC); None if checks are off or one is due now."""
        if not self.upgrade_enabled or not self.upgrade_last_run:
            return None
        return self.upgrade_last_run + timedelta(hours=self.upgrade_settings()['interval_hours'])

class JobState(db.Model):
    """When a scheduler job (see jobs.py) last ran, and its result."""
    job = db.Column(db.String(50), primary_key=True)
    last_run = db.Column(db.DateTime)
    last_result = db.Column(db.Text)  # JSON of JobResult.as_dict()

class UpgradeCandidate(db.Model):
    """The best release an upgrade check found for a movie, or for a season of a series."""
    id = db.Column(db.Integer, primary_key=True)
    arr_instance_id = db.Column(db.Integer, db.ForeignKey('arr_instance.id'), nullable=False)
    item_id = db.Column(db.Integer, nullable=False)  # movie or series id in the arr
    season_number = db.Column(db.Integer)  # Sonarr only
    title = db.Column(db.String(500), nullable=False)
    title_slug = db.Column(db.String(500))
    # Identifies the existing file(s) when the release was found; if it changes, the candidate is stale.
    current_key = db.Column(db.String(100))
    current_files = db.Column(db.Integer)
    current_quality = db.Column(db.String(100))
    current_score = db.Column(db.Integer)  # Sonarr: the lowest score in the season
    current_size = db.Column(db.BigInteger)
    release_title = db.Column(db.String(500), nullable=False)
    release_guid = db.Column(db.Text, nullable=False)  # can embed indexer credentials, never render it
    release_indexer_id = db.Column(db.Integer, nullable=False)
    release_indexer = db.Column(db.String(200))
    release_quality = db.Column(db.String(100))
    release_score = db.Column(db.Integer)
    release_size = db.Column(db.BigInteger)
    release_seeders = db.Column(db.Integer)
    release_published = db.Column(db.DateTime)
    release_info_url = db.Column(db.Text)
    release_episodes = db.Column(db.String(100))  # Sonarr: 'Season pack', 'Episode 5', ...
    other_approved = db.Column(db.Integer, default=0)  # other releases the arr would also accept
    found_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    status = db.Column(db.String(20), default='new', nullable=False)  # 'new', 'dismissed' or 'grabbed'
    status_at = db.Column(db.DateTime)

class OrphanedFile(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), nullable=False)
    file_path = db.Column(db.Text, nullable=False)
    file_size = db.Column(db.BigInteger, nullable=True)
    file_mtime = db.Column(db.DateTime, nullable=True)

# Last known connection status per instance, shown as sidebar dots without querying qBittorrent on every page.
INSTANCE_STATUS_CACHE = {}
# Pages ask an instance found offline again only after this many seconds, rather than each waiting for its timeout.
OFFLINE_RECHECK_SECONDS = 30

def record_instance_status(instance_id, status):
    status['checked_at'] = time.time()
    INSTANCE_STATUS_CACHE[instance_id] = status
    return status

def get_instance_status(instance):
    cached = INSTANCE_STATUS_CACHE.get(instance.id)
    if cached and cached['status'] != 'Online' and time.time() - cached.get('checked_at', 0) < OFFLINE_RECHECK_SECONDS:
        return cached
    client = status_client(instance)
    if not client:
        return record_instance_status(instance.id, {'status': 'Offline', 'error': 'Could not connect. Check logs for details.'})
    try:
        return record_instance_status(instance.id, {'status': 'Online', 'version': client.app_version()})
    except Exception as e:
        forget_status_client(instance.id)
        return record_instance_status(instance.id, {'status': 'Offline', 'error': f'An unexpected error occurred: {e}'})

@app.context_processor
def inject_sidebar():
    import arr_client
    return {
        'sidebar_instances': Instance.query.order_by(Instance.name).all(),
        'instance_status_cache': INSTANCE_STATUS_CACHE,
        'sidebar_arr_instances': ArrInstance.query.order_by(ArrInstance.name).all(),
        'arr_status_cache': arr_client.STATUS,
    }

def _orphaned_totals():
    """{qBittorrent instance id: (orphaned files, their total size)}"""
    return {instance_id: (count, size or 0) for instance_id, count, size in db.session.execute(
        db.select(OrphanedFile.instance_id, db.func.count(OrphanedFile.id), db.func.sum(OrphanedFile.file_size))
        .group_by(OrphanedFile.instance_id)
    ).all()}

def _upgrade_counts():
    """{arr instance id: releases found by the upgrade checks that are neither grabbed nor dismissed}"""
    return dict(db.session.execute(
        db.select(UpgradeCandidate.arr_instance_id, db.func.count(UpgradeCandidate.id))
        .where(UpgradeCandidate.status == 'new')
        .group_by(UpgradeCandidate.arr_instance_id)
    ).all())

@app.route('/')
def index():
    instances = Instance.query.all()
    instance_statuses = {instance.id: get_instance_status(instance) for instance in instances}
    arr_instances = ArrInstance.query.order_by(ArrInstance.name).all()
    logs = ActionLog.query.order_by(ActionLog.timestamp.desc()).limit(10).all()
    return render_template('index.html',
                           instances=instances,
                           instance_statuses=instance_statuses,
                           orphaned_counts={instance_id: count for instance_id, (count, _) in _orphaned_totals().items()},
                           arr_instances=arr_instances,
                           arr_statuses={arr.id: arr_client.recent_status(arr, ARR_STATUS_MAX_AGE, timeout=5) for arr in arr_instances},
                           upgrade_counts=_upgrade_counts(),
                           logs=logs)

@app.route('/instances/<int:instance_id>/assign-rule', methods=['POST'])
def assign_rule(instance_id):
    instance = Instance.query.get_or_404(instance_id)
    rule_id = request.form.get('rule_id')

    if not rule_id:
        flash('Please select a rule to assign.', 'warning')
        return redirect(url_for('edit_instance', instance_id=instance.id, _anchor='rules'))

    rule = Rule.query.get_or_404(rule_id)
    
    if rule not in instance.rules:
        last = db.session.execute(
            db.select(db.func.max(instance_rules.c.position)).where(instance_rules.c.instance_id == instance.id)
        ).scalar() or 0
        db.session.execute(instance_rules.insert().values(instance_id=instance.id, rule_id=rule.id, position=last + 1))
        db.session.commit()
        flash(f"Rule '{rule.name}' assigned to instance '{instance.name}' successfully!", 'success')
    else:
        flash(f"Rule '{rule.name}' is already assigned to instance '{instance.name}'.", 'info')
        
    return redirect(url_for('edit_instance', instance_id=instance.id, _anchor='rules'))

@app.route('/instances/<int:instance_id>/remove-rule/<int:rule_id>', methods=['POST'])
def remove_rule_from_instance(instance_id, rule_id):
    instance = Instance.query.get_or_404(instance_id)
    rule = Rule.query.get_or_404(rule_id)
    
    if rule in instance.rules:
        instance.rules.remove(rule)
        db.session.commit()
        flash(f"Rule '{rule.name}' removed from instance '{instance.name}' successfully!", 'success')
    else:
        flash(f"Rule '{rule.name}' was not assigned to instance '{instance.name}'.", 'info')

    return redirect(url_for('edit_instance', instance_id=instance.id, _anchor='rules'))

def _assigned_rule_ids(instance):
    """Rule ids assigned to the instance, in its evaluation order."""
    return db.session.execute(
        db.select(instance_rules.c.rule_id)
        .where(instance_rules.c.instance_id == instance.id)
        .order_by(instance_rules.c.position, instance_rules.c.rule_id)
    ).scalars().all()

def _save_rule_order(instance, rule_ids):
    for position, rule_id in enumerate(rule_ids, start=1):
        db.session.execute(
            instance_rules.update()
            .where(instance_rules.c.instance_id == instance.id, instance_rules.c.rule_id == rule_id)
            .values(position=position)
        )
    db.session.commit()

@app.route('/instances/<int:instance_id>/rules/<int:rule_id>/move/<direction>', methods=['POST'])
def move_instance_rule(instance_id, rule_id, direction):
    instance = Instance.query.get_or_404(instance_id)
    rule_ids = _assigned_rule_ids(instance)
    if rule_id in rule_ids and direction in ('up', 'down'):
        index = rule_ids.index(rule_id)
        target = index - 1 if direction == 'up' else index + 1
        if 0 <= target < len(rule_ids):
            rule_ids[index], rule_ids[target] = rule_ids[target], rule_ids[index]
        _save_rule_order(instance, rule_ids)
    return redirect(url_for('edit_instance', instance_id=instance.id, _anchor='rules'))

LOGS_PER_PAGE = 100

@app.route('/activity')
def activity():
    """The old Activity page: its logs are under Settings now, and its orphaned files have their own page."""
    instance_id = request.args.get('instance_id', type=int)
    orphaned_url = url_for('orphaned_files', instance_id=instance_id)
    if request.args.get('tab') == 'orphaned':
        return redirect(orphaned_url)
    logs_url = url_for('settings', page=request.args.get('page', type=int), instance_id=instance_id, _anchor='logs')
    # It also kept the section in the URL's #fragment, which never reaches the server: e.g. /activity#orphaned.
    return Response(
        '<!DOCTYPE html><meta charset="utf-8"><meta name="color-scheme" content="dark"><title>qPanel</title>'
        f'<script>location.replace(location.hash === "#orphaned" ? {json.dumps(orphaned_url)} : {json.dumps(logs_url)});</script>'
        f'<noscript><meta http-equiv="refresh" content="0; url={logs_url}"></noscript>',
        mimetype='text/html')

@app.route('/logs/clear', methods=['POST'])
def clear_logs():
    try:
        num_rows_deleted = db.session.query(ActionLog).delete()
        db.session.commit()
        flash(f'Successfully cleared {num_rows_deleted} log entries.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error clearing logs: {e}', 'danger')
    return redirect(url_for('settings', _anchor='logs'))

@app.route('/telegram/clear', methods=['POST'])
def clear_telegram_messages():
    try:
        num_rows_deleted = db.session.query(TelegramMessage).delete()
        db.session.commit()
        flash(f'Successfully cleared {num_rows_deleted} Telegram messages.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error clearing Telegram messages: {e}', 'danger')
    return redirect(url_for('index'))

SETTINGS_SECTIONS = ('general', 'jobs', 'notifications', 'trackers')
# qBittorrent parses seeding time limits as a 32-bit number of minutes and turns values it can't parse into 0.
MAX_TRACKER_SEED_DAYS = 3650

def _tracker_seed_times_from_form():
    """{tracker: minutes} from the Settings tracker rows; rows left empty have no seed time."""
    seed_times = {}
    for tracker, days in zip(request.form.getlist('tracker'), request.form.getlist('tracker_seed_days')):
        tracker, days = tracker.strip(), days.strip()
        if not tracker or not days:
            continue
        try:
            value = float(days)
        except ValueError:
            value = None
        if value is None or not 0 <= value <= MAX_TRACKER_SEED_DAYS:
            raise ValueError(f"Seed time for '{tracker}' must be between 0 and {MAX_TRACKER_SEED_DAYS} days.")
        seed_times[tracker] = round(value * 1440)
    return seed_times

def save_tracker_seed_times(seed_times):
    existing = {row.tracker: row for row in TrackerSeedTime.query.all()}
    for tracker, row in existing.items():
        if tracker not in seed_times:
            db.session.delete(row)
    for tracker, minutes in seed_times.items():
        if tracker in existing:
            existing[tracker].seed_time = minutes
        else:
            db.session.add(TrackerSeedTime(tracker=tracker, seed_time=minutes))
    db.session.commit()

def _timestamp(utc):
    return utc.replace(tzinfo=timezone.utc).timestamp() if utc else None

def _upgrade_job_key(arr):
    return f'upgrade-{arr.id}'

def _upgrade_job_arrs():
    """Sonarr/Radarr instances with upgrade checks turned on, which are listed as jobs too."""
    return ArrInstance.query.filter_by(upgrade_enabled=True).order_by(ArrInstance.name).all()

def _job_rows():
    """The jobs for Settings → Jobs: the scheduler's, then the upgrade checks. Times are Unix times."""
    import upgrade_search
    rows = []
    job_intervals = jobs.intervals(load_settings())
    states = {row.job: row for row in JobState.query.all()}
    for key, (name, description) in jobs.JOBS.items():
        state = states.get(key)
        last_run = state.last_run if state else None
        rows.append({
            'key': key, 'name': name, 'description': description,
            'interval': job_intervals[key], 'unit': 'minutes', 'max_interval': jobs.MAX_INTERVAL_MINUTES,
            'activity': jobs.queue.state(key),
            'last_run': _timestamp(last_run),
            'next_run': _timestamp(last_run + timedelta(minutes=job_intervals[key])) if last_run else None,
            'result': json.loads(state.last_result) if state and state.last_result else None,
        })
    running = upgrade_search.running_ids()
    for arr in _upgrade_job_arrs():
        settings, last = arr.upgrade_settings(), arr.upgrade_last
        rows.append({
            'key': _upgrade_job_key(arr), 'name': f'Upgrade check: {arr.name}',
            'description': f"Searches for better releases of {settings['count']} {arr.item_label}.",
            'interval': settings['interval_hours'], 'unit': 'hours', 'max_interval': UPGRADE_MAX_INTERVAL_HOURS,
            'activity': 'running' if arr.id in running else None,
            'last_run': _timestamp(arr.upgrade_last_run),
            'next_run': _timestamp(arr.upgrade_next_run),
            'result': last and {'state': 'ok' if last['ok'] and not last['errors'] else 'error',
                                'message': last['message'], 'errors': last['errors']},
        })
    return rows

def _job_intervals_from_form():
    """({scheduler job: minutes}, {arr instance: hours}) from Settings → Jobs; jobs that weren't submitted are left out."""
    def interval(key, name, maximum, unit):
        value = request.form.get(f'job_interval_{key}')
        if value is None:
            return None
        try:
            number = int(value)
        except ValueError:
            number = 0
        if not 1 <= number <= maximum:
            raise ValueError(f"The interval of '{name}' must be between 1 and {maximum:,} {unit}.")
        return number

    minutes = {key: interval(key, name, jobs.MAX_INTERVAL_MINUTES, 'minutes') for key, (name, _) in jobs.JOBS.items()}
    hours = {arr: interval(_upgrade_job_key(arr), f'Upgrade check: {arr.name}', UPGRADE_MAX_INTERVAL_HOURS, 'hours')
             for arr in _upgrade_job_arrs()}
    return ({key: value for key, value in minutes.items() if value is not None},
            {arr: value for arr, value in hours.items() if value is not None})

@app.route('/api/jobs')
def job_status():
    return jsonify({'jobs': _job_rows()})

@app.route('/api/jobs/run', methods=['POST'])
def run_jobs_now():
    """Starts one job ({"job": key}) or all of them ({"job": "all"}), including the upgrade checks that are turned on."""
    import scheduler
    import upgrade_search
    key = (request.get_json(silent=True) or {}).get('job')
    upgrade_checks = {_upgrade_job_key(arr): arr.id for arr in _upgrade_job_arrs()}
    keys = [*jobs.JOBS, *upgrade_checks] if key == 'all' else [key]
    if not all(k in jobs.JOBS or k in upgrade_checks for k in keys):
        return jsonify({'status': 'error', 'message': f"Unknown job '{key}'."}), 404
    scheduler_keys = [k for k in keys if k in jobs.JOBS]
    if scheduler_keys:
        scheduler.start_jobs(scheduler_keys)
    for k in keys:
        if k in upgrade_checks:
            upgrade_search.start_check(upgrade_checks[k])
    return jsonify({'status': 'success', 'jobs': _job_rows()})

@app.route('/settings', methods=['GET', 'POST'])
def settings():
    if request.method == 'POST':
        section = request.form.get('section')
        anchor = section if section in SETTINGS_SECTIONS else None
        try:
            job_intervals, upgrade_intervals = _job_intervals_from_form()
        except ValueError as e:
            flash(str(e), 'danger')
            return redirect(url_for('settings', _anchor=anchor))
        if 'tracker_seed_times_form' in request.form:
            try:
                seed_times = _tracker_seed_times_from_form()
            except ValueError as e:
                flash(str(e), 'danger')
                return redirect(url_for('settings', _anchor=anchor))
            save_tracker_seed_times(seed_times)
        for arr, hours in upgrade_intervals.items():
            arr.upgrade_interval_hours = hours
        db.session.commit()
        current_settings = load_settings()
        new_settings = {
            **current_settings,
            'job_intervals': {**(current_settings.get('job_intervals') or {}), **job_intervals},
            'cache_duration_minutes': int(request.form['cache_duration_minutes']),
            'telegram_bot_token': request.form['telegram_bot_token'] if request.form['telegram_bot_token'] else current_settings.get('telegram_bot_token', ''),
            'telegram_chat_id': request.form['telegram_chat_id'],
            'telegram_notification_enabled': request.form.get('telegram_notification_enabled') == 'on',
            'discord_webhook_url': request.form['discord_webhook_url'] if request.form.get('discord_webhook_url') else current_settings.get('discord_webhook_url', ''),
            'discord_notification_enabled': request.form.get('discord_notification_enabled') == 'on'
        }
        save_settings(new_settings)
        flash('Settings saved.', 'success')
        return redirect(url_for('settings', _anchor=anchor))

    instance_filter = request.args.get('instance_id', type=int)
    logs_query = ActionLog.query
    if instance_filter:
        logs_query = logs_query.filter_by(instance_id=instance_filter)
    logs = logs_query.order_by(ActionLog.timestamp.desc()).paginate(
        page=request.args.get('page', 1, type=int), per_page=LOGS_PER_PAGE, error_out=False)
    return render_template('settings.html', settings=load_settings(),
                           job_rows=_job_rows(),
                           tracker_seed_times=TrackerSeedTime.query.order_by(TrackerSeedTime.tracker).all(),
                           instances=Instance.query.order_by(Instance.name).all(),
                           instance_filter=instance_filter,
                           logs=logs)

ARR_TYPES = ('sonarr', 'radarr')
ARR_SECTIONS = ('connection', 'queue', 'upgrades', 'danger')

def _arr_values(arr):
    """Form values of an arr instance page."""
    return {
        'name': arr.name or '',
        'arr_type': arr.arr_type or 'sonarr',
        'url': arr.url or '',
        'remove_category_on_cf_not_upgrade': bool(arr.remove_category_on_cf_not_upgrade),
        'remove_category_on_quality_not_upgrade': bool(arr.remove_category_on_quality_not_upgrade),
        'upgrade': arr.upgrade_settings(),
    }

def _upgrade_form_values(arr, errors):
    """Upgrade check settings from a submitted arr instance page, as upgrade_settings() returns them; problems go to errors."""
    form = request.form

    def whole_number(field, label, maximum):
        raw = form.get(field, '').strip()
        if raw.isdigit() and 1 <= int(raw) <= maximum:
            return int(raw)
        errors.append(f'{label} must be a whole number from 1 to {maximum}.')
        return raw

    tag = form.get('upgrade_tag', '').strip().lower()
    ignore_tag = form.get('upgrade_ignore_tag', '').strip().lower()
    status = form.get('upgrade_status', '')
    profile = form.get('upgrade_quality_profile_id', '')
    if not ARR_TAG_PATTERN.match(tag):
        errors.append('The tag can only contain lowercase letters, digits and hyphens.')
    if ignore_tag and ignore_tag == tag:
        errors.append("The tag to skip can't be the tag checked items get.")
    # The form offers the statuses of the saved type; a type change resets the status anyway.
    if status not in dict(UPGRADE_STATUS_OPTIONS.get(arr.arr_type, ())):
        errors.append(f"Unknown status '{status}'.")
    if profile and not profile.isdigit():
        errors.append(f"Unknown quality profile '{profile}'.")
    return {
        'enabled': form.get('upgrade_enabled') == 'true',
        'count': whole_number('upgrade_count', f'{arr.item_label.capitalize()} per check', UPGRADE_MAX_COUNT),
        'interval_hours': whole_number('upgrade_interval_hours', 'Hours between checks', UPGRADE_MAX_INTERVAL_HOURS),
        'tag': tag,
        'ignore_tag': ignore_tag,
        'status': status,
        'quality_profile_id': int(profile) if profile.isdigit() else None,
        'restart_rounds': form.get('upgrade_restart_rounds') == 'true',
    }

def _arr_form_values(arr, errors):
    """Values of a submitted arr instance page; problems go to errors."""
    form = request.form
    values = {
        'name': form.get('name', '').strip(),
        'arr_type': form.get('arr_type', '').strip().lower(),
        'url': form.get('url', '').strip().rstrip('/'),
        'api_key': form.get('api_key', '').strip(),
        'remove_category_on_cf_not_upgrade': form.get('remove_category_on_cf_not_upgrade') == 'true',
        'remove_category_on_quality_not_upgrade': form.get('remove_category_on_quality_not_upgrade') == 'true',
    }
    if not values['name'] or not values['url'] or values['arr_type'] not in ARR_TYPES:
        errors.append('Name, type and URL are required.')
    elif ArrInstance.query.filter(ArrInstance.name == values['name'], ArrInstance.id != arr.id).first():
        errors.append(f"An instance named '{values['name']}' already exists.")
    if arr.id is None and not values['api_key']:
        errors.append('An API key is required.')
    # A new instance's upgrade checks are set up once it's saved (they need its quality profiles and tags).
    values['upgrade'] = _upgrade_form_values(arr, errors) if arr.id is not None else arr.upgrade_settings()
    return values

# Sonarr/Radarr pages reuse a status checked this recently (the scheduler refreshes it too), and quality profiles
# and tags fetched this recently, in seconds: each call to an arr behind Cloudflare takes ~100 ms.
ARR_STATUS_MAX_AGE = 60
ARR_OPTIONS_MAX_AGE = 300

def _upgrade_options(arr, status):
    """Quality profiles and tags for the upgrade check settings; 'error' if the arr couldn't be reached."""
    if status.get('status') != 'Online':
        return {'profiles': [], 'tags': [], 'error': status.get('error') or 'not reachable'}
    try:
        return {'profiles': arr_client.cached(arr, 'profiles', ARR_OPTIONS_MAX_AGE, lambda: arr_client.get_quality_profiles(arr, timeout=5)),
                'tags': sorted(arr_client.cached(arr, 'tags', ARR_OPTIONS_MAX_AGE, lambda: arr_client.get_tags(arr, timeout=5))),
                'error': None}
    except Exception as e:
        return {'profiles': [], 'tags': [], 'error': str(e)}

def _render_arr_page(arr, values, active_tab='connection'):
    import upgrade_search
    status = arr_client.recent_status(arr, ARR_STATUS_MAX_AGE, timeout=5) if arr.id else None
    return render_template('arr_instance.html',
                           arr=arr,
                           values=values,
                           status=status,
                           active_tab=active_tab if active_tab in ARR_SECTIONS else 'connection',
                           options=_upgrade_options(arr, status) if arr.id else None,
                           running=upgrade_search.running_ids(),
                           found_count=UpgradeCandidate.query.filter_by(arr_instance_id=arr.id, status='new').count() if arr.id else 0,
                           release_budgets=upgrade_search.RELEASE_BUDGETS,
                           status_options=UPGRADE_STATUS_OPTIONS,
                           max_count=UPGRADE_MAX_COUNT,
                           max_interval=UPGRADE_MAX_INTERVAL_HOURS,
                           now=datetime.utcnow())

def _save_arr_instance(arr):
    is_new = arr.id is None
    active_tab = request.form.get('active_tab') or 'connection'
    errors = []
    values = _arr_form_values(arr, errors)
    if errors:
        for error in errors:
            flash(error, 'danger')
        return _render_arr_page(arr, values, active_tab), 400

    upgrade = values.pop('upgrade')
    if not values['api_key']:
        values.pop('api_key')  # keep the current key when the field is left blank
    type_changed = not is_new and values['arr_type'] != arr.arr_type
    for key, value in values.items():
        setattr(arr, key, value)
    if not is_new:
        arr.upgrade_enabled = upgrade['enabled']
        arr.upgrade_count = upgrade['count']
        arr.upgrade_interval_hours = upgrade['interval_hours']
        arr.upgrade_tag = upgrade['tag']
        arr.upgrade_ignore_tag = upgrade['ignore_tag']
        arr.upgrade_status = upgrade['status']
        arr.upgrade_quality_profile_id = upgrade['quality_profile_id']
        arr.upgrade_restart_rounds = upgrade['restart_rounds']
    if type_changed:
        # Found releases, the status filter, the profile and a part-checked series belong to the old type's library.
        UpgradeCandidate.query.filter_by(arr_instance_id=arr.id).delete()
        arr.upgrade_status = arr.upgrade_quality_profile_id = arr.upgrade_resume = None
    if is_new:
        db.session.add(arr)
    db.session.commit()
    if not is_new:
        arr_client.forget(arr.id)  # its URL or API key may have changed
    flash(f"{arr.arr_type.capitalize()} instance '{arr.name}' {'added' if is_new else 'saved'}.", 'success')
    return redirect(url_for('edit_arr_instance', arr_id=arr.id, _anchor=active_tab))

@app.route('/arr/new', methods=['GET', 'POST'])
def new_arr_instance():
    arr = ArrInstance()
    if request.method == 'POST':
        return _save_arr_instance(arr)
    return _render_arr_page(arr, _arr_values(arr))

@app.route('/arr/<int:arr_id>', methods=['GET', 'POST'])
def edit_arr_instance(arr_id):
    arr = ArrInstance.query.get_or_404(arr_id)
    if request.method == 'POST':
        return _save_arr_instance(arr)
    return _render_arr_page(arr, _arr_values(arr))

@app.route('/arr/<int:arr_id>/delete', methods=['POST'])
def delete_arr_instance(arr_id):
    arr = ArrInstance.query.get_or_404(arr_id)
    db.session.delete(arr)
    db.session.commit()
    arr_client.forget(arr_id)
    flash(f"{arr.arr_type.capitalize()} instance '{arr.name}' deleted.", 'success')
    return redirect(url_for('instances', _anchor='arr'))

@app.route('/arr/<int:arr_id>/check', methods=['POST'])
def check_upgrades_now(arr_id):
    import upgrade_search
    arr = ArrInstance.query.get_or_404(arr_id)
    if upgrade_search.start_check(arr.id):
        flash(f"Checking {arr.upgrade_settings()['count']} {arr.item_label} in '{arr.name}'. The page reloads when the check is done.", 'success')
    else:
        flash(f"A check of '{arr.name}' is already running.", 'info')
    return redirect(url_for('edit_arr_instance', arr_id=arr.id, _anchor='upgrades'))

@app.route('/api/test-arr/<int:arr_id>', methods=['POST'])
def test_arr_instance(arr_id):
    from arr_client import check_status
    arr = ArrInstance.query.get_or_404(arr_id)
    status = check_status(arr)
    if status['status'] == 'Online':
        return jsonify({'status': 'success', 'message': f"{status.get('app') or arr.arr_type.capitalize()} v{status.get('version') or '?'}"})
    return jsonify({'status': 'error', 'message': f"Connection to '{arr.name}' failed: {status.get('error')}"})

UPGRADE_LIST_STATUSES = ('new', 'dismissed', 'grabbed')

@app.route('/upgrades')
def upgrades():
    import upgrade_gain
    import upgrade_search
    arr_filter = request.args.get('arr_id', type=int)
    query = UpgradeCandidate.query
    if arr_filter:
        query = query.filter_by(arr_instance_id=arr_filter)
    candidates = {status: [] for status in UPGRADE_LIST_STATUSES}
    for row in query.order_by(UpgradeCandidate.found_at.desc()).all():
        candidates.setdefault(row.status, []).append(row)
    for status in ('dismissed', 'grabbed'):
        candidates[status].sort(key=lambda row: row.status_at or row.found_at, reverse=True)
    found_size = sum(row.release_size or 0 for row in candidates['new'])
    replaced_size = sum(row.current_size or 0 for row in candidates['new'] if row.current_files)
    return render_template('upgrades.html',
                           arr_instances=ArrInstance.query.order_by(ArrInstance.name).all(),
                           arr_filter=arr_filter,
                           candidates=candidates,
                           upgrade_gain=upgrade_gain,
                           found_size=found_size,
                           found_size_change=found_size - replaced_size,
                           running=upgrade_search.running_ids(),
                           now=datetime.utcnow())

@app.route('/api/upgrades/status')
def upgrade_check_status():
    import upgrade_search
    return jsonify({'running': sorted(upgrade_search.running_ids())})

@app.route('/api/upgrades/<int:candidate_id>/<action>', methods=['POST'])
def upgrade_candidate_action(candidate_id, action):
    import upgrade_search
    actions = {
        'grab': lambda: upgrade_search.grab(candidate_id),
        'recheck': lambda: upgrade_search.recheck(candidate_id),
        'dismiss': lambda: upgrade_search.set_status(candidate_id, 'dismissed'),
        'restore': lambda: upgrade_search.set_status(candidate_id, 'new'),
    }
    if action not in actions:
        return jsonify({'status': 'error', 'message': f"Unknown action '{action}'."}), 404
    try:
        return jsonify({'status': 'success', 'message': actions[action]()})
    except upgrade_search.UpgradeError as e:
        return jsonify({'status': 'error', 'message': str(e), 'reload': e.reload})
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Unexpected error: {e}'})

@app.route('/metrics')
def metrics_endpoint():
    """Prometheus metrics."""
    instances = [{
        'id': instance.id,
        'name': instance.name,
        'orphaned_scan_enabled': bool(instance.orphaned_scan_enabled),
        'rules': [(rule.id, rule.name) for rule in instance.rules],
    } for instance in Instance.query.order_by(Instance.name).all()]
    orphans = _orphaned_totals()
    upgrades = _upgrade_counts()
    arr_instances = [{
        'name': arr.name,
        'upgrade_enabled': bool(arr.upgrade_enabled),
        'upgrades_available': upgrades.get(arr.id, 0),
    } for arr in ArrInstance.query.order_by(ArrInstance.name).all()]
    return Response(metrics.render(instances, orphans, INSTANCE_STATUS_CACHE, arr_instances), content_type=metrics.CONTENT_TYPE)

def group_orphaned_files_by_directory(orphaned_files):
    """
    Group orphaned files by their common parent directories.
    Returns a structure like:
    {
        'instance_id': {
            'instance': Instance,
            'groups': [
                {
                    'directory': '/downloads/Movie.2022...',
                    'files': [OrphanedFile, ...],
                    'total_size': 12345678
                },
                ...
            ],
            'ungrouped': [OrphanedFile, ...]  # Files that don't share a parent with others
        }
    }
    """
    from collections import defaultdict
    
    # First, organize files by instance
    files_by_instance = defaultdict(list)
    instances_map = {}
    for f in orphaned_files:
        files_by_instance[f.instance_id].append(f)
        instances_map[f.instance_id] = f.instance
    
    result = {}
    
    for instance_id, files in files_by_instance.items():
        # Group files by their immediate parent directory
        files_by_parent = defaultdict(list)
        for f in files:
            parent = os.path.dirname(f.file_path)
            files_by_parent[parent].append(f)
        
        # Merge child directories into their parent group when both exist.
        # E.g. if we have groups for /downloads/Movie and /downloads/Movie/Subs,
        # merge Subs into the Movie group. Sort by depth (shallowest first) so
        # parents are processed before children.
        sorted_dirs = sorted(files_by_parent.keys(), key=lambda d: d.count('/'))
        merged = {}
        for d in sorted_dirs:
            merged_into = None
            for existing_dir in merged:
                if d.startswith(existing_dir + '/'):
                    merged_into = existing_dir
                    break
            if merged_into:
                merged[merged_into].extend(files_by_parent[d])
            else:
                merged[d] = list(files_by_parent[d])
        
        groups = []
        ungrouped = []
        
        for directory, dir_files in sorted(merged.items()):
            if len(dir_files) > 1:
                # Multiple files in this directory - create a group
                total_size = sum(f.file_size or 0 for f in dir_files)
                # Sort files within group by path
                dir_files.sort(key=lambda x: x.file_path)
                groups.append({
                    'directory': directory,
                    'files': dir_files,
                    'total_size': total_size
                })
            else:
                # Single file - add to ungrouped
                ungrouped.extend(dir_files)
        
        # Sort groups by directory name
        groups.sort(key=lambda x: x['directory'])
        
        result[instance_id] = {
            'instance': instances_map[instance_id],
            'groups': groups,
            'ungrouped': ungrouped
        }
    
    return result

@app.route('/orphaned-files')
def orphaned_files():
    instance_filter = request.args.get('instance_id', type=int)
    query = OrphanedFile.query
    if instance_filter:
        query = query.filter_by(instance_id=instance_filter)
    files = query.order_by(OrphanedFile.timestamp.desc()).all()
    return render_template('orphaned_files.html',
                           instances=Instance.query.order_by(Instance.name).all(),
                           instance_filter=instance_filter,
                           orphaned_files=files,
                           grouped_files=group_orphaned_files_by_directory(files))

@app.route('/api/orphaned-files/check-permissions')
def check_orphaned_permissions():
    """Check write permissions for all configured instance mapped directories."""
    instances = Instance.query.filter(Instance.mapped_download_dir.isnot(None)).all()
    results = {}
    
    for instance in instances:
        mapped_dir = instance.mapped_download_dir
        if not mapped_dir:
            continue
            
        test_file = os.path.join(mapped_dir, '.qpanel_permission_test')
        try:
            # Try to create and delete a test file
            with open(test_file, 'w') as f:
                f.write('')
            os.remove(test_file)
            results[instance.id] = {'status': 'ok', 'name': instance.name, 'path': mapped_dir}
        except PermissionError:
            results[instance.id] = {'status': 'error', 'name': instance.name, 'path': mapped_dir, 'error': 'Permission denied'}
        except Exception as e:
            results[instance.id] = {'status': 'error', 'name': instance.name, 'path': mapped_dir, 'error': str(e)}
    
    return jsonify(results)

@app.route('/api/orphaned-files/delete-file/<int:file_id>', methods=['POST'])
def delete_orphaned_file_from_disk(file_id):
    """Delete an orphaned file from disk and remove from database."""
    orphaned_file = OrphanedFile.query.get_or_404(file_id)
    instance = orphaned_file.instance
    
    # Convert qBt path to local mapped path
    file_path = orphaned_file.file_path
    if instance.qbt_download_dir and instance.mapped_download_dir:
        if file_path.startswith(instance.qbt_download_dir):
            file_path = file_path.replace(instance.qbt_download_dir, instance.mapped_download_dir, 1)
    
    errors = []
    deleted_path = orphaned_file.file_path
    
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
        # Remove from database
        db.session.delete(orphaned_file)
        db.session.commit()
        return jsonify({'status': 'success', 'message': f'Deleted: {deleted_path}'})
    except PermissionError:
        return jsonify({'status': 'error', 'message': f'Permission denied: {deleted_path}'}), 403
    except Exception as e:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': f'Error deleting {deleted_path}: {str(e)}'}), 500

@app.route('/api/orphaned-files/delete-folder', methods=['POST'])
def delete_orphaned_folder():
    """Delete all orphaned files in a folder from disk and remove from database."""
    data = request.get_json()
    file_ids = data.get('file_ids', [])
    
    if not file_ids:
        return jsonify({'status': 'error', 'message': 'No files specified'}), 400
    
    results = {'deleted': [], 'errors': []}
    
    for file_id in file_ids:
        orphaned_file = OrphanedFile.query.get(file_id)
        if not orphaned_file:
            results['errors'].append({'id': file_id, 'error': 'File not found in database'})
            continue
            
        instance = orphaned_file.instance
        file_path = orphaned_file.file_path
        
        # Convert qBt path to local mapped path
        if instance.qbt_download_dir and instance.mapped_download_dir:
            if file_path.startswith(instance.qbt_download_dir):
                file_path = file_path.replace(instance.qbt_download_dir, instance.mapped_download_dir, 1)
        
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
            db.session.delete(orphaned_file)
            results['deleted'].append(orphaned_file.file_path)
        except PermissionError:
            results['errors'].append({'path': orphaned_file.file_path, 'error': 'Permission denied'})
        except Exception as e:
            results['errors'].append({'path': orphaned_file.file_path, 'error': str(e)})
    
    # Try to remove the parent directory if it's empty
    if results['deleted'] and not results['errors']:
        try:
            # Get the common directory from the first deleted file
            first_deleted = results['deleted'][0]
            instance = Instance.query.get(data.get('instance_id'))
            if instance and instance.qbt_download_dir and instance.mapped_download_dir:
                dir_path = data.get('directory', '')
                if dir_path.startswith(instance.qbt_download_dir):
                    local_dir = dir_path.replace(instance.qbt_download_dir, instance.mapped_download_dir, 1)
                    # Try to remove empty directories up to the mapped root
                    while local_dir != instance.mapped_download_dir and local_dir != '/':
                        if os.path.isdir(local_dir) and not os.listdir(local_dir):
                            os.rmdir(local_dir)
                            local_dir = os.path.dirname(local_dir)
                        else:
                            break
        except Exception:
            pass  # Ignore errors when cleaning up empty directories
    
    db.session.commit()
    
    if results['errors']:
        return jsonify({
            'status': 'partial',
            'message': f"Deleted {len(results['deleted'])} files, {len(results['errors'])} errors",
            'deleted': results['deleted'],
            'errors': results['errors']
        }), 207
    
    return jsonify({
        'status': 'success',
        'message': f"Deleted {len(results['deleted'])} files",
        'deleted': results['deleted']
    })

@app.route('/orphaned-files/clear', methods=['POST'])
def clear_orphaned_files():
    instance_id = request.form.get('instance_id')
    try:
        if instance_id:
            num_rows_deleted = db.session.query(OrphanedFile).filter_by(instance_id=instance_id).delete()
            instance = Instance.query.get(instance_id)
            flash(f'Successfully cleared {num_rows_deleted} orphaned files for {instance.name}.', 'success')
        else:
            num_rows_deleted = db.session.query(OrphanedFile).delete()
            flash(f'Successfully cleared {num_rows_deleted} orphaned files.', 'success')
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        flash(f'Error clearing orphaned files: {e}', 'danger')
    # Back to the list as it was shown (filtered or not), if that's where the request came from.
    next_url = request.form.get('next', '')
    if not next_url.startswith(url_for('orphaned_files')):
        next_url = url_for('orphaned_files', instance_id=instance_id or None)
    return redirect(next_url)

@app.route('/orphaned-files/delete/<int:file_id>', methods=['POST'])
def delete_orphaned_file(file_id):
    orphaned_file = OrphanedFile.query.get_or_404(file_id)
    try:
        db.session.delete(orphaned_file)
        db.session.commit()
        flash('Orphaned file entry removed.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error removing file entry: {e}', 'danger')
    return redirect(url_for('orphaned_files'))

@app.route('/admin/remove-db', methods=['POST'])
def remove_db():
    try:
        db.session.close()
        db_path = os.path.join(DATA_DIR, 'qpanel.db')
        cache_path = os.path.join(DATA_DIR, 'cache.json')
        if os.path.exists(db_path):
            os.remove(db_path)
        
        # Also clear the cache
        if os.path.exists(cache_path):
            os.remove(cache_path)
        
        flash('Database and cache have been successfully removed. Please restart the application.', 'success')
    except Exception as e:
        flash(f'Error removing database: {e}', 'danger')
        
    return redirect(url_for('settings'))

INSTANCE_BOOL_FIELDS = (
    'pause_cross_seeded_torrents', 'tag_unregistered_torrents', 'tag_nohardlinks',
    'nohl_skip_arr_import_blocked', 'remove_category_on_nohl_removal', 'orphaned_scan_enabled',
)
INSTANCE_TEXT_FIELDS = (
    'name', 'host', 'username', 'qbt_download_dir', 'mapped_download_dir',
    'nohl_removal_categories', 'orphaned_ignore_patterns',
)

def _instance_values(instance):
    values = {field: getattr(instance, field) or '' for field in INSTANCE_TEXT_FIELDS}
    values.update({field: bool(getattr(instance, field)) for field in INSTANCE_BOOL_FIELDS})
    values['orphaned_min_age_days'] = instance.orphaned_min_age_days if instance.orphaned_min_age_days is not None else 7
    return values

def _instance_form_values():
    form = request.form
    values = {field: form.get(field, '').strip() for field in INSTANCE_TEXT_FIELDS}
    values['orphaned_ignore_patterns'] = form.get('orphaned_ignore_patterns', '')
    values.update({field: form.get(field) == 'true' for field in INSTANCE_BOOL_FIELDS})
    values['orphaned_min_age_days'] = form.get('orphaned_min_age_days', '7').strip()
    return values

def _validate_instance_values(values, instance_id=None):
    errors = []
    if not values['name'] or not values['host']:
        errors.append('Instance name and host are required.')
    elif Instance.query.filter(Instance.name == values['name'], Instance.id != instance_id).first():
        errors.append(f"An instance named '{values['name']}' already exists.")
    if (values['tag_nohardlinks'] or values['orphaned_scan_enabled']) and not (values['qbt_download_dir'] and values['mapped_download_dir']):
        errors.append('Download path mapping is required for hard link tagging and orphaned files scan.')
    try:
        values['orphaned_min_age_days'] = max(0, int(values['orphaned_min_age_days'] or 7))
    except ValueError:
        errors.append('Orphaned files min age must be a whole number of days.')
    return errors

def _render_instance_page(instance, values, active_tab='connection'):
    status = get_instance_status(instance) if instance.id else None
    return render_template('instance.html',
                           instance=instance,
                           values=values,
                           status=status,
                           active_tab=active_tab,
                           rules=Rule.query.order_by(Rule.name).all(),
                           arr_instances=ArrInstance.query.order_by(ArrInstance.name).all(),
                           orphaned_count=OrphanedFile.query.filter_by(instance_id=instance.id).count() if instance.id else 0)

def _save_instance(instance):
    values = _instance_form_values()
    active_tab = request.form.get('active_tab') or 'connection'
    errors = _validate_instance_values(values, instance.id)
    if errors:
        for error in errors:
            flash(error, 'danger')
        return _render_instance_page(instance, values, active_tab), 400

    for field, value in values.items():
        setattr(instance, field, value)
    if request.form.get('password'):
        instance.password = request.form['password']
    is_new = instance.id is None
    if is_new:
        db.session.add(instance)
    db.session.commit()
    INSTANCE_STATUS_CACHE.pop(instance.id, None)  # its connection details may have changed: check it again
    flash(f"Instance '{instance.name}' {'added' if is_new else 'saved'}.", 'success')
    return redirect(url_for('edit_instance', instance_id=instance.id, _anchor=active_tab))

@app.route('/instances')
def instances():
    instances = Instance.query.all()
    instance_statuses = {instance.id: get_instance_status(instance) for instance in instances}
    arr_instances = ArrInstance.query.order_by(ArrInstance.name).all()
    arr_statuses = {arr.id: arr_client.recent_status(arr, ARR_STATUS_MAX_AGE, timeout=5) for arr in arr_instances}
    return render_template('instances.html', configs=instances, instance_statuses=instance_statuses,
                           arr_instances=arr_instances, arr_statuses=arr_statuses)

@app.route('/instances/new', methods=['GET', 'POST'])
def new_instance():
    instance = Instance()
    if request.method == 'POST':
        return _save_instance(instance)
    return _render_instance_page(instance, _instance_values(instance))

@app.route('/instances/<int:instance_id>', methods=['GET', 'POST'])
def edit_instance(instance_id):
    instance = Instance.query.get_or_404(instance_id)
    if request.method == 'POST':
        return _save_instance(instance)
    return _render_instance_page(instance, _instance_values(instance))

@app.route('/instances/edit/<int:instance_id>')
def legacy_edit_instance(instance_id):
    return redirect(url_for('edit_instance', instance_id=instance_id))

@app.route('/instances/delete/<instance_id>', methods=['POST'])
def delete_instance(instance_id):
    instance = Instance.query.get(instance_id)
    if instance:
        db.session.delete(instance)
        db.session.commit()
        forget_status_client(instance.id)
        INSTANCE_STATUS_CACHE.pop(instance.id, None)
        flash(f"Instance '{instance.name}' deleted successfully!", 'success')
    else:
        flash('Instance not found.', 'danger')
    return redirect(url_for('instances'))

# File-based cache for rule options
CACHE_FILE = os.path.join(DATA_DIR, 'cache.json')
CACHE_DURATION = 1200  # 20 minutes

def read_cache():
    settings = load_settings()
    cache_duration_seconds = settings.get('cache_duration_minutes', 10) * 60
    try:
        with open(CACHE_FILE, 'r') as f:
            cache = json.load(f)
            now = time.time()
            if now - cache.get('timestamp', 0) < cache_duration_seconds:
                return cache.get('data')
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return None

def write_cache(data):
    with open(CACHE_FILE, 'w') as f:
        json.dump({'data': data, 'timestamp': time.time()}, f)

def clear_cache():
    if os.path.exists(CACHE_FILE):
        os.remove(CACHE_FILE)

# One scan at a time: it asks qBittorrent for the trackers of every torrent, so requests arriving meanwhile wait for its result.
_rule_options_lock = threading.Lock()

@app.route('/api/rule-options')
def get_rule_options():
    cached_data = read_cache()
    if not (cached_data and 'categories' in cached_data):
        with _rule_options_lock:
            cached_data = read_cache()
            if not (cached_data and 'categories' in cached_data):
                cached_data = _scan_rule_options()
    return jsonify(cached_data)

def _scan_rule_options():
    instances = Instance.query.all()
    all_trackers = set()
    all_tags = set()
    all_categories = set()

    if not instances:
        all_trackers.add('N/A')
        all_tags.add('N/A')
        all_categories.add('N/A')
    else:
        for instance in instances:
            client = get_client(instance)
            if client:
                try:
                    tags = client.torrents_tags()
                    if tags:
                        for tag in tags:
                            if tag:
                                all_tags.add(tag)

                    all_categories.update(name for name in (client.torrents_categories() or {}) if name)

                    torrents = get_all_torrents(client)
                    for torrent in torrents:
                        for tracker in torrent.trackers:
                            parsed_url = urlparse(tracker.url)
                            if parsed_url.netloc:
                                all_trackers.add(parsed_url.netloc)
                except Exception as e:
                    # Log error instead of flashing in an API context
                    print(f"An error occurred while fetching data from '{instance.name}': {e}")

    if not all_trackers:
        all_trackers.add('N/A')
    if not all_tags:
        all_tags.add('N/A')
    if not all_categories:
        all_categories.add('N/A')

    fetched_data = {
        'trackers': sorted(list(all_trackers)),
        'tags': sorted(list(all_tags)),
        'categories': sorted(all_categories)
    }
    
    write_cache(fetched_data)
    return fetched_data

@app.route('/api/refresh-rule-options', methods=['POST'])
def refresh_rule_options():
    clear_cache()
    return jsonify({'status': 'success', 'message': 'Cache cleared.'})

@app.route('/rules', methods=['GET', 'POST'])
def rules():
    if request.method == 'POST':
        new_rule = Rule(
            name=request.form['name'],
            stop_processing=request.form.get('stop_processing') == 'true',
            condition_type=request.form['condition_type'],
            condition_value=request.form['condition_value'],
            share_limit_ratio=float(request.form['share_limit_ratio']) if request.form.get('share_limit_ratio') else None,
            share_limit_time=int(request.form['share_limit_time']) if request.form.get('share_limit_time') else None,
            use_tracker_seed_time=request.form.get('use_tracker_seed_time') == 'true',
            max_upload_speed=int(request.form['max_upload_speed']) * 1024 if request.form.get('max_upload_speed') else None,
            max_download_speed=int(request.form['max_download_speed']) * 1024 if request.form.get('max_download_speed') else None
        )
        db.session.add(new_rule)
        db.session.commit()
        flash(f"Rule '{new_rule.name}' saved successfully!", 'success')
        return redirect(url_for('rules'))
    
    rules = Rule.query.order_by(Rule.name).all()
    return render_template('rules.html', rules=rules)

@app.route('/rules/edit/<rule_id>', methods=['GET', 'POST'])
def edit_rule(rule_id):
    rule = Rule.query.get_or_404(rule_id)

    if request.method == 'POST':
        rule.name = request.form['name']
        rule.condition_type = request.form['condition_type']
        rule.condition_value = request.form['condition_value']
        rule.share_limit_ratio = float(request.form['share_limit_ratio']) if request.form.get('share_limit_ratio') else None
        rule.share_limit_time = int(request.form['share_limit_time']) if request.form.get('share_limit_time') else None
        rule.use_tracker_seed_time = request.form.get('use_tracker_seed_time') == 'true'
        rule.max_upload_speed = int(request.form['max_upload_speed']) * 1024 if request.form.get('max_upload_speed') else None
        rule.max_download_speed = int(request.form['max_download_speed']) * 1024 if request.form.get('max_download_speed') else None
        rule.stop_processing = request.form.get('stop_processing') == 'true'
        db.session.commit()
        flash(f"Rule '{rule.name}' updated successfully!", 'success')
        return redirect(url_for('rules'))
        
    return render_template('edit_rule.html', rule=rule)

@app.route('/rules/delete/<rule_id>', methods=['POST'])
def delete_rule(rule_id):
    rule = Rule.query.get(rule_id)
    if rule:
        db.session.delete(rule)
        db.session.commit()
        flash(f"Rule '{rule.name}' deleted successfully!", 'success')
    else:
        flash('Rule not found.', 'danger')
    return redirect(url_for('rules'))

@app.route('/api/test-telegram', methods=['POST'])
def test_telegram():
    """Send a test Telegram notification."""
    from notifications import send_telegram_message
    settings = load_settings()
    
    bot_token = settings.get('telegram_bot_token')
    chat_id = settings.get('telegram_chat_id')
    
    if not bot_token or not chat_id:
        return jsonify({'status': 'error', 'message': 'Telegram bot token or chat ID is not configured.'})
    
    message = "🔔 Test notification from qPanel!\n\nIf you see this, Telegram notifications are working correctly."
    
    if send_telegram_message(bot_token, chat_id, message):
        return jsonify({'status': 'success', 'message': 'Test notification sent successfully!'})
    else:
        return jsonify({'status': 'error', 'message': 'Failed to send notification. Check your bot token and chat ID.'})

@app.route('/api/test-discord', methods=['POST'])
def test_discord():
    """Send a test Discord notification."""
    from notifications import send_discord_message
    settings = load_settings()
    
    webhook_url = settings.get('discord_webhook_url')
    
    if not webhook_url:
        return jsonify({'status': 'error', 'message': 'Discord webhook URL is not configured.'})
    
    message = "🔔 **Test notification from qPanel!**\n\nIf you see this, Discord notifications are working correctly."
    
    if send_discord_message(webhook_url, message):
        return jsonify({'status': 'success', 'message': 'Test notification sent successfully!'})
    else:
        return jsonify({'status': 'error', 'message': 'Failed to send notification. Check your webhook URL.'})

@app.route('/admin/restart', methods=['POST'])
def restart():
    """Restarts the application by touching the main app file to trigger the reloader."""
    try:
        file_path = __file__
        with open(file_path, 'a'):
            os.utime(file_path, None)
        flash('Application is restarting...', 'success')
    except Exception as e:
        flash(f'Error restarting application: {e}', 'danger')
    return redirect(url_for('settings'))

def ensure_schema():
    """Adds columns introduced after tables were created (create_all doesn't alter existing tables)."""
    from sqlalchemy import inspect, text
    inspector = inspect(db.engine)
    added = {
        'instance': [('nohl_skip_arr_import_blocked', 'BOOLEAN')],
        'rule': [('stop_processing', 'BOOLEAN'), ('use_tracker_seed_time', 'BOOLEAN')],
        'instance_rules': [('position', 'INTEGER')],
        'arr_instance': [('upgrade_enabled', 'BOOLEAN'), ('upgrade_count', 'INTEGER'), ('upgrade_interval_hours', 'INTEGER'),
                         ('upgrade_tag', 'VARCHAR(100)'), ('upgrade_ignore_tag', 'VARCHAR(100)'), ('upgrade_status', 'VARCHAR(20)'),
                         ('upgrade_quality_profile_id', 'INTEGER'), ('upgrade_restart_rounds', 'BOOLEAN'),
                         ('upgrade_last_run', 'DATETIME'), ('upgrade_last_result', 'TEXT'), ('upgrade_resume', 'TEXT'),
                         ('remove_category_on_quality_not_upgrade', 'BOOLEAN')],
    }
    with db.engine.begin() as conn:
        for table, columns in added.items():
            existing = {c['name'] for c in inspector.get_columns(table)}
            for name, sql_type in columns:
                if name not in existing:
                    conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {name} {sql_type}'))
        # Logs are listed newest first; without this index each listing sorts the whole table.
        conn.execute(text('CREATE INDEX IF NOT EXISTS ix_action_log_timestamp ON action_log (timestamp)'))
        # Seed per-instance positions from the previous evaluation order: the old global rule.priority
        # (if that column exists), otherwise the order rules were assigned in.
        unpositioned = conn.execute(text('SELECT DISTINCT instance_id FROM instance_rules WHERE position IS NULL')).scalars().all()
        if unpositioned:
            has_priority = 'priority' in {c['name'] for c in inspector.get_columns('rule')}
            order_by = 'r.priority IS NULL, r.priority, ir.rowid' if has_priority else 'ir.rowid'
            for instance_id in unpositioned:
                rule_ids = conn.execute(text(
                    f'SELECT ir.rule_id FROM instance_rules ir JOIN rule r ON r.id = ir.rule_id '
                    f'WHERE ir.instance_id = :i ORDER BY ir.position IS NULL, ir.position, {order_by}'
                ), {'i': instance_id}).scalars().all()
                for position, rule_id in enumerate(rule_ids, start=1):
                    conn.execute(text('UPDATE instance_rules SET position = :p WHERE instance_id = :i AND rule_id = :r'),
                                 {'p': position, 'i': instance_id, 'r': rule_id})

if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        ensure_schema()
    
    from scheduler import run_due_jobs
    # Running as __main__, the scheduler imports a second copy of this module; share its status cache.
    import app as app_module
    INSTANCE_STATUS_CACHE = app_module.INSTANCE_STATUS_CACHE
    scheduler = BackgroundScheduler()

    # Each job has its own interval (Settings → Jobs); this one runs those that are due, on a single fetch of the
    # torrents. Two instances, as a tick during a long pass returns at once instead of being reported as missed.
    # Statuses and torrent counts are only kept in memory, so they are always refreshed on start.
    jobs.queue.request(['status'])
    scheduler.add_job(func=run_due_jobs, trigger="interval", seconds=jobs.TICK_SECONDS, max_instances=2, coalesce=True,
                      next_run_time=datetime.now())

    # Upgrade checks run on each arr instance's own interval; this job only looks for due ones.
    from upgrade_search import run_due_checks, TICK_MINUTES
    scheduler.add_job(func=run_due_checks, trigger="interval", minutes=TICK_MINUTES, next_run_time=datetime.now() + timedelta(minutes=1))
    
    scheduler.start()

    port = int(os.environ.get("FLASK_PORT", 5001))
    app.run(debug=True, use_reloader=False, host='0.0.0.0', port=port)
