from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, Response
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
import uuid
import time
import json
import os
from urllib.parse import urlparse
import metrics
from qbt_client import get_client, get_all_torrents
from apscheduler.schedulers.background import BackgroundScheduler
from datetime import datetime, timedelta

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

# Ensure the data directory exists
os.makedirs(DATA_DIR, exist_ok=True)

app = Flask(__name__)
app.secret_key = 'supersecretkey'
app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite:///{os.path.join(DATA_DIR, 'qpanel.db')}"
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# Cache-busting token for static assets so browsers pick up CSS changes after an upgrade.
app.config['ASSET_VERSION'] = int(os.path.getmtime(os.path.join(BASE_DIR, 'static', 'css', 'style.css')))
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
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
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

class OrphanedFile(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    instance_id = db.Column(db.Integer, db.ForeignKey('instance.id'), nullable=False)
    file_path = db.Column(db.Text, nullable=False)
    file_size = db.Column(db.BigInteger, nullable=True)
    file_mtime = db.Column(db.DateTime, nullable=True)

# Last known connection status per instance, shown as sidebar dots without querying qBittorrent on every page.
INSTANCE_STATUS_CACHE = {}

def record_instance_status(instance_id, status):
    INSTANCE_STATUS_CACHE[instance_id] = status
    return status

def get_instance_status(instance):
    client = get_client(instance)
    if not client:
        return record_instance_status(instance.id, {'status': 'Offline', 'error': 'Could not connect. Check logs for details.'})
    try:
        return record_instance_status(instance.id, {'status': 'Online', 'version': client.app_version()})
    except Exception as e:
        return record_instance_status(instance.id, {'status': 'Offline', 'error': f'An unexpected error occurred: {e}'})

@app.context_processor
def inject_sidebar():
    return {
        'sidebar_instances': Instance.query.order_by(Instance.name).all(),
        'instance_status_cache': INSTANCE_STATUS_CACHE,
    }

@app.route('/')
def index():
    instances = Instance.query.all()
    instance_statuses = {instance.id: get_instance_status(instance) for instance in instances}
    logs = ActionLog.query.order_by(ActionLog.timestamp.desc()).limit(10).all()
    return render_template('index.html',
                           instances=instances,
                           instance_statuses=instance_statuses,
                           orphaned_count=OrphanedFile.query.count(),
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

@app.route('/instances/<int:instance_id>/rules/order', methods=['POST'])
def set_instance_rule_order(instance_id):
    """Saves an instance's rule order from the Rules page: JSON {"rule_ids": [first, second, ...]}."""
    instance = Instance.query.get_or_404(instance_id)
    rule_ids = (request.get_json(silent=True) or {}).get('rule_ids')
    valid = isinstance(rule_ids, list) and all(type(rule_id) is int for rule_id in rule_ids)
    if not valid or sorted(rule_ids) != sorted(_assigned_rule_ids(instance)):
        return jsonify({'status': 'error', 'message': f"The rules assigned to '{instance.name}' have changed. Reload the page and try again."}), 409
    _save_rule_order(instance, rule_ids)
    return jsonify({'status': 'success'})

LOGS_PER_PAGE = 100
ACTIVITY_TABS = ('logs', 'orphaned')

@app.route('/activity')
def activity():
    tab = request.args.get('tab', 'logs')
    if tab not in ACTIVITY_TABS:
        tab = 'logs'
    instances = Instance.query.all()

    instance_filter = request.args.get('instance_id', type=int)
    logs_query = ActionLog.query
    if instance_filter:
        logs_query = logs_query.filter_by(instance_id=instance_filter)
    logs = logs_query.order_by(ActionLog.timestamp.desc()).paginate(
        page=request.args.get('page', 1, type=int), per_page=LOGS_PER_PAGE, error_out=False)

    orphaned = OrphanedFile.query.order_by(OrphanedFile.timestamp.desc()).all()
    return render_template('activity.html',
                           tab=tab,
                           instances=instances,
                           instance_filter=instance_filter,
                           logs=logs,
                           orphaned_files=orphaned,
                           grouped_files=group_orphaned_files_by_directory(orphaned))

@app.route('/logs/clear', methods=['POST'])
def clear_logs():
    try:
        num_rows_deleted = db.session.query(ActionLog).delete()
        db.session.commit()
        flash(f'Successfully cleared {num_rows_deleted} log entries.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error clearing logs: {e}', 'danger')
    return redirect(url_for('activity', tab='logs'))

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

SETTINGS_SECTIONS = ('general', 'notifications', 'trackers')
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

@app.route('/settings', methods=['GET', 'POST'])
def settings():
    if request.method == 'POST':
        section = request.form.get('section')
        anchor = section if section in SETTINGS_SECTIONS else None
        if 'tracker_seed_times_form' in request.form:
            try:
                seed_times = _tracker_seed_times_from_form()
            except ValueError as e:
                flash(str(e), 'danger')
                return redirect(url_for('settings', _anchor=anchor))
            save_tracker_seed_times(seed_times)
        current_settings = load_settings()
        new_settings = {
            'scheduler_interval_minutes': int(request.form['scheduler_interval_minutes']),
            'cache_duration_minutes': int(request.form['cache_duration_minutes']),
            'telegram_bot_token': request.form['telegram_bot_token'] if request.form['telegram_bot_token'] else current_settings.get('telegram_bot_token', ''),
            'telegram_chat_id': request.form['telegram_chat_id'],
            'telegram_notification_enabled': request.form.get('telegram_notification_enabled') == 'on',
            'discord_webhook_url': request.form['discord_webhook_url'] if request.form.get('discord_webhook_url') else current_settings.get('discord_webhook_url', ''),
            'discord_notification_enabled': request.form.get('discord_notification_enabled') == 'on'
        }
        save_settings(new_settings)
        flash('Settings saved successfully! Please restart the application for the new interval to take effect.', 'success')
        return redirect(url_for('settings', _anchor=anchor))

    return render_template('settings.html', settings=load_settings(),
                           tracker_seed_times=TrackerSeedTime.query.order_by(TrackerSeedTime.tracker).all())

ARR_TYPES = ('sonarr', 'radarr')

def _arr_form_values():
    return {
        'name': request.form.get('name', '').strip(),
        'arr_type': request.form.get('arr_type', '').strip().lower(),
        'url': request.form.get('url', '').strip().rstrip('/'),
        'api_key': request.form.get('api_key', '').strip(),
        'remove_category_on_cf_not_upgrade': request.form.get('remove_category_on_cf_not_upgrade') == 'true',
    }

@app.route('/arr', methods=['POST'])
def add_arr_instance():
    values = _arr_form_values()
    if not values['name'] or not values['url'] or not values['api_key'] or values['arr_type'] not in ARR_TYPES:
        flash('Name, type, URL and API key are required.', 'danger')
        return redirect(url_for('instances', _anchor='arr'))
    if ArrInstance.query.filter_by(name=values['name']).first():
        flash(f"An arr instance named '{values['name']}' already exists.", 'danger')
        return redirect(url_for('instances', _anchor='arr'))
    db.session.add(ArrInstance(**values))
    db.session.commit()
    flash(f"{values['arr_type'].capitalize()} instance '{values['name']}' added.", 'success')
    return redirect(url_for('instances', _anchor='arr'))

@app.route('/arr/<int:arr_id>', methods=['POST'])
def edit_arr_instance(arr_id):
    arr = ArrInstance.query.get_or_404(arr_id)
    values = _arr_form_values()
    if not values['name'] or not values['url'] or values['arr_type'] not in ARR_TYPES:
        flash('Name, type and URL are required.', 'danger')
        return redirect(url_for('instances', _anchor='arr'))
    duplicate = ArrInstance.query.filter(ArrInstance.name == values['name'], ArrInstance.id != arr.id).first()
    if duplicate:
        flash(f"An arr instance named '{values['name']}' already exists.", 'danger')
        return redirect(url_for('instances', _anchor='arr'))
    if not values['api_key']:
        values.pop('api_key')  # keep existing key when the field is left blank
    for key, value in values.items():
        setattr(arr, key, value)
    db.session.commit()
    flash(f"Arr instance '{arr.name}' updated.", 'success')
    return redirect(url_for('instances', _anchor='arr'))

@app.route('/arr/<int:arr_id>/delete', methods=['POST'])
def delete_arr_instance(arr_id):
    arr = ArrInstance.query.get_or_404(arr_id)
    db.session.delete(arr)
    db.session.commit()
    flash(f"Arr instance '{arr.name}' deleted.", 'success')
    return redirect(url_for('instances', _anchor='arr'))

@app.route('/api/test-arr/<int:arr_id>', methods=['POST'])
def test_arr_instance(arr_id):
    from arr_client import get_system_status
    arr = ArrInstance.query.get_or_404(arr_id)
    try:
        status = get_system_status(arr)
        return jsonify({'status': 'success', 'message': f"{status.get('appName', arr.arr_type)} v{status.get('version', '?')}"})
    except Exception as e:
        return jsonify({'status': 'error', 'message': f"Connection to '{arr.name}' failed: {e}"})

@app.route('/metrics')
def metrics_endpoint():
    """Prometheus metrics."""
    instances = [{
        'id': instance.id,
        'name': instance.name,
        'orphaned_scan_enabled': bool(instance.orphaned_scan_enabled),
        'rules': [(rule.id, rule.name) for rule in instance.rules],
    } for instance in Instance.query.order_by(Instance.name).all()]
    orphans = {instance_id: (count, size or 0) for instance_id, count, size in db.session.execute(
        db.select(OrphanedFile.instance_id, db.func.count(OrphanedFile.id), db.func.sum(OrphanedFile.file_size))
        .group_by(OrphanedFile.instance_id)
    ).all()}
    return Response(metrics.render(instances, orphans, INSTANCE_STATUS_CACHE), content_type=metrics.CONTENT_TYPE)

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
    return redirect(url_for('activity', tab='orphaned'))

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
    return redirect(url_for('activity', tab='orphaned'))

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
    return redirect(url_for('activity', tab='orphaned'))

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
                           arr_instances=ArrInstance.query.order_by(ArrInstance.name).all())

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
    flash(f"Instance '{instance.name}' {'added' if is_new else 'saved'}.", 'success')
    return redirect(url_for('edit_instance', instance_id=instance.id, _anchor=active_tab))

@app.route('/instances')
def instances():
    instances = Instance.query.all()
    instance_statuses = {instance.id: get_instance_status(instance) for instance in instances}
    arr_instances = ArrInstance.query.order_by(ArrInstance.name).all()
    return render_template('instances.html', configs=instances, instance_statuses=instance_statuses, arr_instances=arr_instances)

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

@app.route('/api/rule-options')
def get_rule_options():
    cached_data = read_cache()
    if cached_data and 'categories' in cached_data:
        return jsonify(cached_data)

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

    return jsonify(fetched_data)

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
    return render_template('rules.html', rules=rules, instances=Instance.query.order_by(Instance.name).all())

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
    }
    with db.engine.begin() as conn:
        for table, columns in added.items():
            existing = {c['name'] for c in inspector.get_columns(table)}
            for name, sql_type in columns:
                if name not in existing:
                    conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {name} {sql_type}'))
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
    
    settings = load_settings()
    from scheduler import run_all_jobs
    # Running as __main__, the scheduler imports a second copy of this module; share its status cache.
    import app as app_module
    INSTANCE_STATUS_CACHE = app_module.INSTANCE_STATUS_CACHE
    scheduler = BackgroundScheduler()

    interval_minutes = settings.get('scheduler_interval_minutes', 10)
    
    # Single unified job that fetches torrents once and runs all tasks
    scheduler.add_job(func=run_all_jobs, trigger="interval", minutes=interval_minutes, next_run_time=datetime.now())
    
    scheduler.start()

    port = int(os.environ.get("FLASK_PORT", 5001))
    app.run(debug=True, use_reloader=False, host='0.0.0.0', port=port)
