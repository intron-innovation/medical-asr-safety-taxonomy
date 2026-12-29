"""Main Flask application for ASR Annotation Tool."""
import json
import mimetypes
import os
from datetime import datetime
from pathlib import Path
from functools import wraps

from flask import has_request_context, Flask, render_template, request, jsonify, session, redirect, url_for, flash, send_file
from sqlalchemy.orm.attributes import flag_modified
from werkzeug.utils import secure_filename

from models import db, Annotator, Annotation, AnnotationData, AnnotationProgress, SessionPool, Assignment
from config import config
from error_extractor import ErrorExtractor

MODEL_DISPLAY_NAMES = {
    'qwen3_fixed': 'Qwen3 ASR',
    'nemotron35': 'Nemotron 3.5 ASR',
    'gemma3n': 'Gemma 3n E4B',
    'qwen3_iaa3': 'Qwen3 ASR',
    'gemma3n_iaa3': 'Gemma 3n E4B',
    'qwen3_iaa4': 'Qwen3 ASR',
    'gemma3n_iaa4': 'Gemma 3n E4B',
    'qwen3_20261228': 'Qwen3 ASR',
    'gemma3n_20261228': 'Gemma 3n E4B',
}

# Full-scale round: the sessions each annotator sees are chosen by an admin (Admin > Assign Sessions).
# These models hold all 120 sessions; an annotator only ever sees the ones assigned to them.
ASSIGNED_BATCH = '20261228'
ASSIGNED_MODELS = [f'qwen3_{ASSIGNED_BATCH}', f'gemma3n_{ASSIGNED_BATCH}']

import hashlib
import re as _re


def model_alias_map(annotator_id):
    """Blinded labels for the assigned models. The A/B order differs by annotator, so one
    label does not always mean the same model across annotators."""
    flip = int(hashlib.sha1(str(annotator_id).encode()).hexdigest(), 16) % 2
    order = ASSIGNED_MODELS[::-1] if flip else list(ASSIGNED_MODELS)
    return {m: {'alias': f'model-{chr(97 + i)}', 'label': f'Model {chr(65 + i)}'} for i, m in enumerate(order)}


def real_model_name(name, annotator_id):
    for m, v in model_alias_map(annotator_id).items():
        if v['alias'] == name:
            return m
    return name

REGIONS = ['UK', 'US', 'Africa']

# Inter-annotator agreement subsets, hidden from /select_model. Each holds only the
# IAA sessions of one round, cut from qwen3_fixed and gemma3n - the best and worst
# performers by WER. Separate model names so IAA work is keyed apart from full-corpus
# annotation in the database, and so the full models stay complete at 120 sessions.
# Round 3 (iaa3): three sessions, 126 medical errors per annotator.
# Phase 4 (iaa4): five sessions (3 joint, 2 independent), 143 medical errors per annotator.
SUBSET_MODELS = ['qwen3_iaa3', 'gemma3n_iaa3', 'qwen3_iaa4', 'gemma3n_iaa4']

# The subset on offer at /annotate_subset right now. Earlier rounds stay in the database
# and the admin dashboard, but are no longer offered to annotators.
ACTIVE_SUBSET_MODELS = ['qwen3_iaa4', 'gemma3n_iaa4']


def get_available_models(app):
    """Get list of available ASR models from annotation_data directory."""
    annotation_data_dir = app.config['ANNOTATION_DATA_DIR']
    if not annotation_data_dir.exists():
        return []
    
    models = []
    for json_file in annotation_data_dir.glob('*_annotation_data.json'):
        model_name = json_file.stem.replace('_annotation_data', '')
        models.append({
            'name': model_name,
            'display_name': MODEL_DISPLAY_NAMES.get(model_name, model_name.upper()),
            'file': json_file.name,
            'path': json_file
        })
    return sorted(models, key=lambda x: x['name'])


_DISK_COUNT_CACHE = {}


def ensure_model_loaded(app, model_name):
    """Load any sessions present in the model's JSON but missing from the database.

    The old gate only loaded when a model had zero rows, so adding a session to an
    existing model's file never took effect - the file and the database silently
    diverged. load_model_data skips rows that already exist, so it is safe to call
    whenever the two counts disagree.
    """
    json_file = app.config['ANNOTATION_DATA_DIR'] / f'{model_name}_annotation_data.json'
    in_db = AnnotationData.query.filter_by(model_name=model_name).count()
    on_disk = in_db
    if json_file.exists():
        # Parsing the whole JSON on every request is the big memory cost, so the
        # session count is cached per process and only re-read when the file changes.
        mtime = json_file.stat().st_mtime
        cached = _DISK_COUNT_CACHE.get(model_name)
        if cached and cached[0] == mtime:
            on_disk = cached[1]
        else:
            try:
                with open(json_file) as fh:
                    on_disk = len(json.load(fh))
                _DISK_COUNT_CACHE[model_name] = (mtime, on_disk)
            except (ValueError, OSError):
                app.logger.exception('could not read %s', json_file)
                on_disk = in_db
    if in_db != on_disk:
        return load_model_data(app, model_name)
    return None


def load_model_data(app, model_name):
    """Load annotation data for a specific model into database."""
    annotation_data_dir = app.config['ANNOTATION_DATA_DIR']
    json_file = annotation_data_dir / f'{model_name}_annotation_data.json'
    
    if not json_file.exists():
        return {'error': f'Data file not found: {json_file.name}'}, 404
    
    try:
        with open(json_file, 'r') as f:
            data = json.load(f)
        
        loaded_count = 0
        for item in data:
            utterance_id = item.get('utterance_id')
            if not utterance_id:
                continue
            
            # Check if already exists for this model
            existing = AnnotationData.query.filter_by(
                utterance_id=utterance_id,
                model_name=model_name
            ).first()
            
            if existing:
                continue
            
            # Extract errors with unique IDs. human_transcript_ner (inline
            # [PROBLEM: ...]/[MEDICINE: ...]/etc tags) flags which errors are
            # medically relevant via is_medical - annotators are only required
            # to annotate those, not every trivial word-level diff.
            asr_text = item.get('asr_reconstructed', '')
            errors = ErrorExtractor.extract_errors(asr_text, item.get('human_transcript_ner'))
            
            # Store errors in extra_data
            item['errors'] = errors
            item['error_count'] = len(errors)
            
            utterance = AnnotationData(
                utterance_id=utterance_id,
                model_name=model_name,
                human_transcript=item.get('human_transcript', ''),
                asr_transcript=item.get('asr_transcript', ''),
                asr_reconstructed=asr_text,
                extra_data=item
            )
            db.session.add(utterance)
            loaded_count += 1
        
        db.session.commit()
        return {'success': True, 'loaded': loaded_count, 'total': len(data)}, 200
    
    except Exception as e:
        db.session.rollback()
        return {'error': str(e)}, 400


def _has_audio_file(app, audio_file_rel):
    """Check whether a session's audio_file actually exists on disk."""
    if not audio_file_rel:
        return False
    if app.config.get('AUDIO_STORAGE') == 'gcs':
        return bool(app.config.get('GCS_BUCKET'))
    audio_base = app.config['AUDIO_BASE_DIR']
    try:
        resolved = (audio_base / audio_file_rel).resolve()
        return resolved.is_relative_to(audio_base) and resolved.is_file()
    except (OSError, ValueError):
        return False


def assigned_utterance_ids(model_name, annotator_id):
    """Session ids an admin has assigned to this annotator for this model, among released sessions."""
    released = {p.utterance_id for p in SessionPool.query.filter_by(released=True)}
    mine = {a.utterance_id for a in Assignment.query.filter_by(model_name=model_name, annotator_id=annotator_id)}
    return mine & released


def get_visible_utterances(app, model_name, annotator_id=None):
    """Utterances for a model that are ready to annotate (audio present on disk).

    Restricts the front end to the curated subset of sessions that already
    have finalized audio; any others are silently hidden (not deleted) until
    their audio is added, so the annotator-facing list never shows a session
    with no player to listen along with.
    """
    q = AnnotationData.query.filter_by(model_name=model_name)
    if model_name in ASSIGNED_MODELS:
        # Filter in SQL so only this annotator's few sessions are pulled into memory.
        who = annotator_id or (session.get('annotator_id') if has_request_context() else None)
        allowed = assigned_utterance_ids(model_name, who) if who else set()
        if not allowed:
            return []
        q = q.filter(AnnotationData.utterance_id.in_(allowed))
    utterances = q.order_by(AnnotationData.id).all()
    return [u for u in utterances if _has_audio_file(app, (u.extra_data or {}).get('audio_file', ''))]


def load_annotators(app):
    """Load pre-registered annotators from JSON file.

    The JSON file remains the source of truth for *bootstrapping* accounts
    (including granting admin rights via "isAdmin": true) but is only read at
    startup. New annotators added afterwards should be created via the Admin
    > Annotators page, which writes straight to the database.
    """
    annotators_file = app.config['ANNOTATORS_FILE']
    if not annotators_file.exists():
        return
    
    try:
        with open(annotators_file, 'r') as f:
            data = json.load(f)
            annotators_list = data.get('annotators', [])
        
        for ann_data in annotators_list:
            existing = Annotator.query.filter_by(annotator_id=ann_data['annotatorId']).first()
            is_admin_flag = bool(ann_data.get('isAdmin', False))
            if not existing:
                annotator = Annotator(
                    annotator_id=ann_data['annotatorId'],
                    name=ann_data['name'],
                    email=ann_data['email'],
                    affiliation=ann_data.get('affiliation'),
                    is_admin=is_admin_flag,
                    is_active=True
                )
                db.session.add(annotator)
            elif is_admin_flag and not existing.is_admin:
                # Seed file grants admin but the DB row predates the flag - promote it.
                existing.is_admin = True
        
        db.session.commit()
    except Exception as e:
        print(f"Error loading annotators: {e}")


def load_session_pool(app):
    """Fill the session pool from data/assignment_pool_<batch>.json the first time (never overwrites admin changes)."""
    pool_file = app.config['ANNOTATION_DATA_DIR'].parent / f'assignment_pool_{ASSIGNED_BATCH}.json'
    if not pool_file.exists() or SessionPool.query.count():
        return
    for s in json.loads(pool_file.read_text())['sessions']:
        db.session.add(SessionPool(utterance_id=s['utterance_id'], region=s['region'], source=s.get('source'),
                                   released=bool(s['released']), reason=s.get('reason')))
    db.session.commit()


def ensure_schema_upgrades(app):
    """Lightweight in-place migration for SQLite: add new columns if missing.

    Flask-SQLAlchemy's db.create_all() only creates missing tables, it will not
    alter a table that already exists. This adds any new columns introduced
    after the initial schema (e.g. Annotation.error_class) without requiring a
    full migration tool for local/sqlite deployments.
    """
    with app.app_context():
        if db.engine.dialect.name != 'sqlite':
            return
        with db.engine.connect() as conn:
            existing_cols = {row[1] for row in conn.execute(db.text("PRAGMA table_info(annotations)"))}
            if existing_cols and 'error_class' not in existing_cols:
                conn.execute(db.text("ALTER TABLE annotations ADD COLUMN error_class JSON"))
                conn.commit()
            
            annotator_cols = {row[1] for row in conn.execute(db.text("PRAGMA table_info(annotators)"))}
            if annotator_cols and 'is_admin' not in annotator_cols:
                conn.execute(db.text("ALTER TABLE annotators ADD COLUMN is_admin BOOLEAN DEFAULT 0"))
                conn.commit()
            if annotator_cols and 'is_active' not in annotator_cols:
                conn.execute(db.text("ALTER TABLE annotators ADD COLUMN is_active BOOLEAN DEFAULT 1"))
                conn.commit()


def create_app(config_name='development'):
    """Application factory."""
    app = Flask(__name__)
    app.config.from_object(config[config_name])
    
    # Initialize extensions
    db.init_app(app)
    
    # Create tables, apply lightweight schema upgrades, then load initial data.
    # Order matters: load_annotators() queries the new is_admin/is_active columns,
    # so the upgrade must run before it.
    with app.app_context():
        db.create_all()
    
    ensure_schema_upgrades(app)
    
    with app.app_context():
        load_annotators(app)
        load_session_pool(app)
    
    return app


app = create_app(os.environ.get('APP_CONFIG', 'development'))


def login_required(f):
    """Decorator to require login."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'annotator_id' not in session:
            flash('Please login first', 'error')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function


def admin_required(f):
    """Decorator to require an admin session in addition to being logged in."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'annotator_id' not in session:
            flash('Please login first', 'error')
            return redirect(url_for('login'))
        if not session.get('is_admin'):
            flash('Admin access required', 'error')
            return redirect(url_for('select_model'))
        return f(*args, **kwargs)
    return decorated_function


# ============================================================================
# ROUTES
# ============================================================================

@app.route('/')
def index():
    """Landing page."""
    return render_template('index.html')


@app.route('/login', methods=['GET', 'POST'])
def login():
    """Login page."""
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        annotator_id = request.form.get('annotatorId', '').strip().upper()
        
        # Validate credentials
        annotator = Annotator.query.filter_by(
            email=email,
            annotator_id=annotator_id
        ).first()
        
        if annotator and not annotator.is_active:
            flash('This account has been disabled. Contact your research administrator.', 'error')
        elif annotator:
            session['annotator_id'] = annotator.annotator_id
            session['annotator_name'] = annotator.name
            session['annotator_email'] = annotator.email
            session['affiliation'] = annotator.affiliation
            session['is_admin'] = annotator.is_admin
            session.permanent = True
            
            flash(f'Welcome, {annotator.name}!', 'success')
            return redirect(url_for('select_model'))
        else:
            flash('Invalid email or annotator ID', 'error')
    
    return render_template('login.html')


@app.route('/logout')
def logout():
    """Logout user."""
    session.clear()
    flash('You have been logged out', 'success')
    return redirect(url_for('index'))


@app.route('/instructions')
@login_required
def instructions():
    """Instructions page."""
    return render_template('instructions.html')


def annotator_progress(app, model_name, annotator_id):
    """(medical errors to annotate, how many this annotator has done) for one model.

    Counts only the medically relevant auto-detected errors, which is what the session
    completion gate requires, so the model cards show the real total and not an estimate.
    """
    required = {
        e['error_id']
        for utt in get_visible_utterances(app, model_name, annotator_id)
        for e in (utt.extra_data or {}).get('errors', [])
        if e.get('is_medical')
    }
    done = {
        a.error_id for a in Annotation.query.filter_by(annotator_id=annotator_id, model_name=model_name)
    } & required
    return len(required), len(done)


def session_rows_for(annotator_id):
    """One row per session assigned to this annotator: region and, per model, medical errors done / required."""
    pool = {p.utterance_id: p for p in SessionPool.query.all()}
    rows = {}
    for model in ASSIGNED_MODELS:
        ensure_model_loaded(app, model)
        done_ids = {a.error_id for a in Annotation.query.filter_by(annotator_id=annotator_id, model_name=model)}
        for utt in get_visible_utterances(app, model, annotator_id):
            req = [e['error_id'] for e in (utt.extra_data or {}).get('errors', []) if e.get('is_medical')]
            row = rows.setdefault(utt.utterance_id, {'utterance_id': utt.utterance_id,
                                                     'region': pool[utt.utterance_id].region if utt.utterance_id in pool else '',
                                                     'models': {}})
            row['models'][model] = {'required': len(req), 'done': len(done_ids & set(req))}
    return sorted(rows.values(), key=lambda r: (r['region'], r['utterance_id']))



@app.before_request
def _resolve_blinded_model():
    va = request.view_args or {}
    if 'annotator_id' in session and _re.fullmatch(r'model-[a-z]', va.get('model_name', '') or ''):
        va['model_name'] = real_model_name(va['model_name'], session['annotator_id'])


@app.route('/select_model')
@login_required
def select_model():
    """Annotator home: only the models and sessions an admin has assigned to this annotator."""
    me = session['annotator_id']
    models = []
    for name in ASSIGNED_MODELS:
        ensure_model_loaded(app, name)
        total = len(get_visible_utterances(app, name, me))
        total_errors, done_errors = annotator_progress(app, name, me)
        al = model_alias_map(me)[name]
        models.append({'name': name, 'alias': al['alias'], 'display_name': al['label'], 'total_utterances': total,
                       'user_annotations': Annotation.query.filter_by(annotator_id=me, model_name=name).count(),
                       'total_errors': total_errors, 'done_errors': done_errors, 'loaded': total > 0})
    models = sorted((m for m in models if m['total_utterances'] > 0), key=lambda m: m['display_name'])
    return render_template('select_assigned.html', models=models, sessions=session_rows_for(me),
                           model_labels={})


@app.route('/select_model_full')
@login_required
def select_model_full():
    """The earlier page: every full-corpus model, no assignment. Kept as a backup. Subset and assigned models are not listed."""
    models = [m for m in get_available_models(app) if m['name'] not in SUBSET_MODELS and m['name'] not in ASSIGNED_MODELS]

    # Get stats for each model
    for model in models:
        ensure_model_loaded(app, model['name'])
        total_utterances = len(get_visible_utterances(app, model['name']))
        user_annotations = Annotation.query.filter_by(
            annotator_id=session['annotator_id'],
            model_name=model['name']
        ).count()
        
        model['total_utterances'] = total_utterances
        model['user_annotations'] = user_annotations
        model['total_errors'], model['done_errors'] = annotator_progress(app, model['name'], session['annotator_id'])
        model['loaded'] = total_utterances > 0
    
    return render_template('select_model.html', models=models)


@app.route('/annotate_subset')
@login_required
def annotate_subset():
    """Model selection restricted to ACTIVE_SUBSET_MODELS (the best/worst pair).

    Same page and same annotation flow as /select_model; only the model list
    differs. Annotation itself still goes through /annotate/<model_name>.
    """
    available = {m['name']: m for m in get_available_models(app)}
    models = [available[n] for n in ACTIVE_SUBSET_MODELS if n in available]

    for model in models:
        ensure_model_loaded(app, model['name'])
        model['total_utterances'] = len(get_visible_utterances(app, model['name']))
        model['user_annotations'] = Annotation.query.filter_by(
            annotator_id=session['annotator_id'],
            model_name=model['name']
        ).count()
        model['total_errors'], model['done_errors'] = annotator_progress(app, model['name'], session['annotator_id'])
        model['loaded'] = model['total_utterances'] > 0

    return render_template('select_model.html', models=models, subset=True)


# ============================================================================
# ADMIN
# ============================================================================

def _assigned_overview_row(model, annotators):
    """Progress for an assigned model: each annotator is measured against only the sessions assigned to them."""
    ensure_model_loaded(app, model['name'])
    rows, grand_sessions, grand_errors = [], 0, 0
    for annotator in annotators:
        utts = get_visible_utterances(app, model['name'], annotator.annotator_id)
        if not utts:
            continue
        per_session = {u.utterance_id: [e['error_id'] for e in (u.extra_data or {}).get('errors', []) if e.get('is_medical')] for u in utts}
        required = {eid for ids in per_session.values() for eid in ids}
        anns = Annotation.query.filter_by(annotator_id=annotator.annotator_id, model_name=model['name']).all()
        done = {a.error_id for a in anns}
        grand_sessions += len(utts); grand_errors += len(required)
        rows.append({'annotator_id': annotator.annotator_id, 'name': annotator.name, 'is_active': annotator.is_active,
                     'total_annotations': len(anns),
                     'sessions_complete': sum(all(e in done for e in ids) for ids in per_session.values()),
                     'sessions_total': len(utts),
                     'progress_pct': round(len(done & required) / len(required) * 100, 1) if required else 0})
    return {'name': model['name'], 'display_name': model['display_name'] + ' (assigned)', 'total_sessions': grand_sessions,
            'total_errors': grand_errors, 'annotators': rows}


def compute_progress_overview():
    """Build a per-model, per-annotator progress summary for the admin dashboard.

    "Complete" for a session means every auto-detected error in it has an
    Annotation row from that annotator (mirrors the client-side completion
    gate in annotate.js).
    """
    models = get_available_models(app)
    annotators = Annotator.query.order_by(Annotator.name).all()
    overview = []
    
    for model in models:
        if model['name'] in ASSIGNED_MODELS:
            overview.append(_assigned_overview_row(model, annotators))
            continue
        utterances = get_visible_utterances(app, model['name'])
        session_error_ids = {}
        total_errors = 0
        for utt in utterances:
            # Only medically-relevant errors are required/counted, matching the
            # client-side completion gate in annotate.js.
            error_ids = [
                e['error_id'] for e in (utt.extra_data or {}).get('errors', [])
                if e.get('is_medical')
            ]
            session_error_ids[utt.utterance_id] = error_ids
            total_errors += len(error_ids)
        
        model_row = {
            'name': model['name'],
            'display_name': model['display_name'],
            'total_sessions': len(utterances),
            'total_errors': total_errors,
            'annotators': []
        }
        
        for annotator in annotators:
            anns = Annotation.query.filter_by(
                annotator_id=annotator.annotator_id, model_name=model['name']
            ).all()
            annotated_error_ids = {a.error_id for a in anns}
            
            sessions_complete = 0
            for error_ids in session_error_ids.values():
                if all(eid in annotated_error_ids for eid in error_ids):
                    sessions_complete += 1
            
            unique_annotated = len(annotated_error_ids & {eid for ids in session_error_ids.values() for eid in ids})
            model_row['annotators'].append({
                'annotator_id': annotator.annotator_id,
                'name': annotator.name,
                'is_active': annotator.is_active,
                'total_annotations': len(anns),
                'sessions_complete': sessions_complete,
                'sessions_total': len(utterances),
                'progress_pct': round((unique_annotated / total_errors * 100) if total_errors else 0, 1)
            })
        
        overview.append(model_row)
    
    return overview


@app.route('/admin')
@admin_required
def admin_dashboard():
    """Admin overview: annotator counts + per-model/per-annotator progress."""
    overview = compute_progress_overview()
    return render_template(
        'admin_dashboard.html',
        overview=overview,
        total_annotators=Annotator.query.count(),
        active_annotators=Annotator.query.filter_by(is_active=True).count(),
        total_annotations=Annotation.query.count()
    )


@app.route('/admin/annotators', methods=['GET', 'POST'])
@admin_required
def admin_annotators():
    """List annotators, add new ones, and toggle active/admin status."""
    if request.method == 'POST':
        action = request.form.get('action')
        
        if action == 'add':
            annotator_id = request.form.get('annotatorId', '').strip().upper()
            name = request.form.get('name', '').strip()
            email = request.form.get('email', '').strip().lower()
            affiliation = request.form.get('affiliation', '').strip()
            make_admin = request.form.get('isAdmin') == 'on'
            
            if not (annotator_id and name and email):
                flash('Annotator ID, name, and email are required', 'error')
            elif Annotator.query.filter_by(annotator_id=annotator_id).first():
                flash(f'Annotator ID {annotator_id} already exists', 'error')
            elif Annotator.query.filter_by(email=email).first():
                flash(f'Email {email} is already registered', 'error')
            else:
                annotator = Annotator(
                    annotator_id=annotator_id,
                    name=name,
                    email=email,
                    affiliation=affiliation or None,
                    is_admin=make_admin,
                    is_active=True
                )
                db.session.add(annotator)
                db.session.commit()
                flash(f'Annotator {annotator_id} ({name}) added and enabled', 'success')
        
        elif action == 'toggle_active':
            target = Annotator.query.filter_by(annotator_id=request.form.get('annotatorId')).first()
            if target:
                if target.annotator_id == session['annotator_id'] and target.is_active:
                    flash('You cannot disable your own account', 'error')
                else:
                    target.is_active = not target.is_active
                    db.session.commit()
                    flash(f"{target.name} is now {'enabled' if target.is_active else 'disabled'}", 'success')
        
        elif action == 'toggle_admin':
            target = Annotator.query.filter_by(annotator_id=request.form.get('annotatorId')).first()
            if target:
                if target.annotator_id == session['annotator_id']:
                    flash('You cannot change your own admin status', 'error')
                else:
                    target.is_admin = not target.is_admin
                    db.session.commit()
                    flash(f"Admin access {'granted to' if target.is_admin else 'revoked from'} {target.name}", 'success')
        
        return redirect(url_for('admin_annotators'))
    
    annotators = Annotator.query.order_by(Annotator.name).all()
    return render_template('admin_annotators.html', annotators=annotators)


def _assign_pool_view():
    """Everything the Assign page needs: one row per pool session with its assignments and medical-error counts."""
    for m in ASSIGNED_MODELS:
        ensure_model_loaded(app, m)
    pool = SessionPool.query.order_by(SessionPool.region, SessionPool.utterance_id).all()
    assigned = {}
    for a in Assignment.query.all():
        assigned.setdefault((a.utterance_id, a.model_name), []).append(a.annotator_id)
    rated = {(a.utterance_id, a.model_name) for a in db.session.query(Annotation.utterance_id, Annotation.model_name).distinct()}
    med = {}
    for u in AnnotationData.query.filter(AnnotationData.model_name.in_(ASSIGNED_MODELS)):
        med[(u.utterance_id, u.model_name)] = sum(1 for e in (u.extra_data or {}).get('errors', []) if e.get('is_medical'))
        med[('audio', u.utterance_id)] = _has_audio_file(app, (u.extra_data or {}).get('audio_file', ''))
    rows = []
    for p in pool:
        rows.append({'utterance_id': p.utterance_id, 'region': p.region, 'released': p.released, 'reason': p.reason,
                     'audio': med.get(('audio', p.utterance_id), False),
                     'models': {m: {'assigned': assigned.get((p.utterance_id, m), []), 'medical': med.get((p.utterance_id, m), 0),
                                    'has_ratings': (p.utterance_id, m) in rated} for m in ASSIGNED_MODELS}})
    return rows


@app.route('/admin/assign', methods=['GET', 'POST'])
@admin_required
def admin_assign():
    """Assign sessions (with their models) to annotators, and release or hold back sessions in the pool."""
    if request.method == 'POST':
        action = request.form.get('action')
        models = [m for m in request.form.getlist('models') if m in ASSIGNED_MODELS] or list(ASSIGNED_MODELS)
        target = request.form.get('annotatorId', '')
        allow_overlap = request.form.get('allowOverlap') == 'on'
        picked = request.form.getlist('sessions')
        who = Annotator.query.filter_by(annotator_id=target).first() if target else None

        def assign(ids, annotator, note_label):
            made, skipped = 0, []
            for uid in ids:
                for m in models:
                    if Assignment.query.filter_by(annotator_id=annotator.annotator_id, model_name=m, utterance_id=uid).first():
                        continue
                    other = Assignment.query.filter_by(model_name=m, utterance_id=uid).first()
                    if other and not allow_overlap:
                        skipped.append(f'{uid[:18]} ({m.split("_")[0]}) is with {other.annotator_id}')
                        continue
                    db.session.add(Assignment(annotator_id=annotator.annotator_id, model_name=m, utterance_id=uid,
                                              assigned_by=session['annotator_id']))
                    made += 1
            db.session.commit()
            flash(f'{note_label}: {made} assignment(s) made for {annotator.name}.' + (f' Skipped, already assigned: {"; ".join(skipped[:5])}{"…" if len(skipped) > 5 else ""}' if skipped else ''),
                  'success' if made else 'error')

        if action in ('assign_selected', 'assign_random') and not who:
            flash('Choose an annotator first.', 'error')
        elif action == 'assign_selected':
            released = {p.utterance_id for p in SessionPool.query.filter_by(released=True)}
            assign([u for u in picked if u in released], who, 'Assigned selected sessions')
        elif action == 'assign_random':
            region = request.form.get('region')
            try:
                n = max(1, int(request.form.get('count', '0')))
            except ValueError:
                n = 0
            taken = {(a.utterance_id, a.model_name) for a in Assignment.query.all()}
            free = [p.utterance_id for p in SessionPool.query.filter_by(released=True, region=region)
                    if allow_overlap or not any((p.utterance_id, m) in taken for m in models)]
            import random as _random
            chosen = _random.sample(free, min(n, len(free)))
            if not chosen:
                flash(f'No unassigned released {region} sessions left.', 'error')
            else:
                assign(chosen, who, f'Random {region}: {len(chosen)} session(s)')
        elif action == 'unassign_selected':
            removed, kept = 0, 0
            for uid in picked:
                for m in models:
                    for a in Assignment.query.filter_by(model_name=m, utterance_id=uid).all():
                        has = Annotation.query.filter_by(annotator_id=a.annotator_id, model_name=m, utterance_id=uid).first()
                        if has and request.form.get('force') != 'on':
                            kept += 1
                        else:
                            db.session.delete(a); removed += 1
            db.session.commit()
            flash(f'Removed {removed} assignment(s).' + (f' {kept} kept because ratings already exist (tick "even if rated" to remove; the ratings themselves are never deleted).' if kept else ''),
                  'success' if removed else 'error')
        elif action in ('release_selected', 'hold_selected'):
            on = action == 'release_selected'
            for p in SessionPool.query.filter(SessionPool.utterance_id.in_(picked)):
                p.released = on
                p.reason = 'released' if on else 'held back by admin'
            db.session.commit()
            flash(f'{len(picked)} session(s) {"released" if on else "held back"}.', 'success')
        elif action == 'release_random':
            region = request.form.get('region')
            try:
                n = max(1, int(request.form.get('count', '0')))
            except ValueError:
                n = 0
            import random as _random
            held = [p for p in SessionPool.query.filter_by(released=False, region=region) if (p.reason or '').startswith('held')]
            chosen = _random.sample(held, min(n, len(held)))
            for p in chosen:
                p.released = True; p.reason = 'released'
            db.session.commit()
            flash(f'Released {len(chosen)} more {region} session(s).' if chosen else f'No held-back {region} sessions to release.', 'success' if chosen else 'error')
        return redirect(url_for('admin_assign', region=request.args.get('region', '')))

    rows = _assign_pool_view()
    region_filter = request.args.get('region', '')
    summary = []
    for reg in REGIONS:
        rr = [r for r in rows if r['region'] == reg]
        released = [r for r in rr if r['released']]
        summary.append({'region': reg, 'sessions': len(rr), 'released': len(released),
                        'unassigned': sum(1 for r in released if not any(r['models'][m]['assigned'] for m in ASSIGNED_MODELS)),
                        'held': sum(1 for r in rr if not r['released'] and (r['reason'] or '').startswith('held')),
                        'earlier': sum(1 for r in rr if not r['released'] and (r['reason'] or '').startswith('already'))})
    load_by_annotator = {x.annotator_id: {'sessions': len({r.utterance_id for r in Assignment.query.filter_by(annotator_id=x.annotator_id)})} for x in Annotator.query.all()}
    return render_template('admin_assign.html', rows=[r for r in rows if not region_filter or r['region'] == region_filter],
                           summary=summary, annotators=Annotator.query.filter_by(is_active=True).order_by(Annotator.name).all(),
                           models=ASSIGNED_MODELS, labels={m: MODEL_DISPLAY_NAMES.get(m, m) for m in ASSIGNED_MODELS},
                           regions=REGIONS, region_filter=region_filter, load=load_by_annotator)


@app.route('/admin/annotations')
@admin_required
def admin_annotations():
    """Browse/filter completed annotations across all annotators."""
    model_filter = request.args.get('model', '')
    annotator_filter = request.args.get('annotator', '')
    
    query = Annotation.query
    if model_filter:
        query = query.filter_by(model_name=model_filter)
    if annotator_filter:
        query = query.filter_by(annotator_id=annotator_filter)
    
    annotations = query.order_by(Annotation.timestamp.desc()).limit(500).all()
    
    return render_template(
        'admin_annotations.html',
        annotations=annotations,
        models=get_available_models(app),
        annotators=Annotator.query.order_by(Annotator.name).all(),
        model_filter=model_filter,
        annotator_filter=annotator_filter,
        truncated=query.count() > 500
    )


@app.route('/admin/export')
@admin_required
def admin_export():
    """Export annotations across all annotators (optionally filtered) as JSON."""
    model_filter = request.args.get('model')
    annotator_filter = request.args.get('annotator')
    
    query = Annotation.query
    if model_filter:
        query = query.filter_by(model_name=model_filter)
    if annotator_filter:
        query = query.filter_by(annotator_id=annotator_filter)
    
    annotations = query.all()
    
    return jsonify({
        'exported_at': datetime.utcnow().isoformat(),
        'exported_by': session['annotator_id'],
        'model_filter': model_filter or 'all',
        'annotator_filter': annotator_filter or 'all',
        'total_annotations': len(annotations),
        'annotations': [a.to_dict() for a in annotations]
    })


@app.route('/annotate/<model_name>')
@login_required
def annotate(model_name):
    """Annotation interface for specific model."""
    if model_name in ASSIGNED_MODELS and not assigned_utterance_ids(model_name, session['annotator_id']):
        flash('No sessions are assigned to you for this model yet.', 'error')
        return redirect(url_for('select_model'))
    # Auto-load model data if not already loaded
    loaded = ensure_model_loaded(app, model_name)
    if loaded is not None:
        result, status = loaded
        if status != 200:
            flash(f'Error loading model data: {result.get("error")}', 'error')
            return redirect(url_for('select_model'))
        if model_name not in ASSIGNED_MODELS:
            flash(f'Loaded {result["loaded"]} utterances for {model_name}', 'success')
    
    # Get or create annotation progress for this model
    progress = AnnotationProgress.query.filter_by(
        annotator_id=session['annotator_id'],
        model_name=model_name
    ).first()
    
    if not progress:
        progress = AnnotationProgress(
            annotator_id=session['annotator_id'],
            model_name=model_name
        )
        db.session.add(progress)
        db.session.commit()
    
    # Get total utterances for this model (only sessions with audio present)
    total_utterances = len(get_visible_utterances(app, model_name, session['annotator_id']))
    
    # Get annotation stats for this user and model
    total_annotations = Annotation.query.filter_by(
        annotator_id=session['annotator_id'],
        model_name=model_name
    ).count()
    
    return render_template(
        'annotate.html',
        model_name=model_name,
        model_alias=model_alias_map(session['annotator_id'])[model_name]['alias'] if model_name in ASSIGNED_MODELS else None,
        model_label=model_alias_map(session['annotator_id'])[model_name]['label'] if model_name in ASSIGNED_MODELS else None,
        free_navigation=model_name in SUBSET_MODELS,
        current_index=progress.current_utterance_index if progress else 0,
        total_utterances=total_utterances,
        total_annotations=total_annotations
    )


# ============================================================================
# API ENDPOINTS
# ============================================================================

def _blind(d, model_name):
    if model_name in ASSIGNED_MODELS:
        d.pop('model_name', None)
        md = d.get('metadata')
        if isinstance(md, dict):
            d['metadata'] = {k: v for k, v in md.items() if k not in ('model', 'wer')}
    return d


@app.route('/api/utterances/<model_name>')
@login_required
def get_utterances(model_name):
    """Get all utterances for a specific model (only sessions with audio present)."""
    utterances = get_visible_utterances(app, model_name)
    return jsonify([_blind(utt.to_dict(), model_name) for utt in utterances])


@app.route('/api/utterance/<model_name>/<int:index>')
@login_required
def get_utterance_by_index(model_name, index):
    """Get utterance by index for a specific model (only sessions with audio present)."""
    utterances = get_visible_utterances(app, model_name)
    if 0 <= index < len(utterances):
        return jsonify(_blind(utterances[index].to_dict(), model_name))
    return jsonify({'error': 'Index out of range'}), 404


@app.route('/api/audio')
@login_required
def get_audio():
    """Serve a session audio file from within the configured audio base directory."""
    rel_path = request.args.get('path', '').strip()
    if not rel_path:
        return jsonify({'error': 'path is required'}), 400

    if app.config.get('AUDIO_STORAGE') == 'gcs':
        bucket_name = app.config.get('GCS_BUCKET')
        if not bucket_name:
            return jsonify({'error': 'GCS_BUCKET is not configured'}), 503
        try:
            from google.cloud import storage
            from datetime import timedelta

            object_name = rel_path.replace('\\', '/').lstrip('/')
            if object_name.startswith('data/final_audio/'):
                object_name = object_name[len('data/final_audio/'):]
            elif object_name.startswith('final_audio/'):
                object_name = object_name[len('final_audio/'):]
            if not object_name or '..' in Path(object_name).parts:
                return jsonify({'error': 'Invalid audio path'}), 403

            client = storage.Client()
            blob = client.bucket(bucket_name).blob(
                f"{app.config.get('GCS_PREFIX', 'final_audio').strip('/')}/{object_name}"
            )
            signed_url = blob.generate_signed_url(
                version='v4',
                expiration=timedelta(seconds=app.config.get('GCS_SIGNED_URL_TTL', 900)),
                method='GET',
            )
            return redirect(signed_url)
        except Exception as e:
            app.logger.exception('Unable to create signed audio URL')
            return jsonify({'error': f'Unable to serve audio: {e}'}), 503

    audio_base = app.config['AUDIO_BASE_DIR']
    requested = (audio_base / rel_path).resolve()

    # Prevent path traversal outside the audio base directory
    if not requested.is_relative_to(audio_base):
        return jsonify({'error': 'Invalid audio path'}), 403

    if not requested.is_file():
        return jsonify({'error': 'Audio file not found'}), 404

    guessed_type, _ = mimetypes.guess_type(str(requested))
    return send_file(requested, mimetype=guessed_type or 'application/octet-stream', conditional=True)


@app.route('/api/annotations/<model_name>', methods=['GET', 'POST'])
@login_required
def handle_annotations(model_name):
    """Get or save annotations for a specific model."""
    if request.method == 'GET':
        # Get all annotations for current user and model
        annotations = Annotation.query.filter_by(
            annotator_id=session['annotator_id'],
            model_name=model_name
        ).all()
        out = [ann.to_dict() for ann in annotations]
        if model_name in ASSIGNED_MODELS:
            for o in out:
                o.pop('modelName', None)
        return jsonify(out)
    
    elif request.method == 'POST':
        # Save new annotation
        data = request.get_json()
        
        try:
            # Each error must have an error_id to support multiple annotations of the same text
            error_id = data.get('errorId')
            if not error_id:
                return jsonify({'error': 'error_id is required'}), 400
            if model_name in ASSIGNED_MODELS and data.get('utteranceId') not in assigned_utterance_ids(model_name, session['annotator_id']):
                return jsonify({'error': 'This session is not assigned to you'}), 403
            
            # Upsert annotation using error_id as unique identifier
            existing = Annotation.query.filter_by(
                annotator_id=session['annotator_id'],
                error_id=error_id
            ).first()
            
            if existing:
                existing.taxonomy = data['taxonomy']
                existing.error_class = data.get('errorClass', [])
                existing.severity = data['severity']
                existing.timestamp = datetime.utcnow()
                existing.human_transcript = data.get('humanTranscript')
                existing.human_transcript_ner = data.get('humanTranscriptNER')
                existing.asr_transcript = data.get('asrTranscript')
                existing.asr_reconstructed = data.get('asrReconstructed')
                existing.utterance_index = data.get('utteranceIndex')
                existing.start_idx = data.get('startIdx')
                existing.end_idx = data.get('endIdx')
                existing.source = data.get('source', 'auto')
                action = 'updated'
            else:
                annotation = Annotation(
                    annotator_id=session['annotator_id'],
                    error_id=error_id,
                    model_name=model_name,
                    utterance_id=data['utteranceId'],
                    error_type=data['errorType'],
                    error_match=data['errorMatch'],
                    taxonomy=data['taxonomy'],
                    error_class=data.get('errorClass', []),
                    severity=data['severity'],
                    utterance_index=data.get('utteranceIndex'),
                    human_transcript=data.get('humanTranscript'),
                    human_transcript_ner=data.get('humanTranscriptNER'),
                    asr_transcript=data.get('asrTranscript'),
                    asr_reconstructed=data.get('asrReconstructed'),
                    start_idx=data.get('startIdx'),
                    end_idx=data.get('endIdx'),
                    source=data.get('source', 'auto')
                )
                db.session.add(annotation)
                action = 'created'
            
            db.session.commit()
            
            # Get updated count
            count = Annotation.query.filter_by(
                annotator_id=session['annotator_id'],
                model_name=model_name
            ).count()
            
            return jsonify({
                'success': True,
                'action': action,
                'count': count
            })
        
        except Exception as e:
            db.session.rollback()
            return jsonify({'error': str(e)}), 400


@app.route('/api/progress/<model_name>', methods=['GET', 'POST'])
@login_required
def handle_progress(model_name):
    """Get or update annotation progress for a specific model."""
    progress = AnnotationProgress.query.filter_by(
        annotator_id=session['annotator_id'],
        model_name=model_name
    ).first()
    
    if not progress:
        progress = AnnotationProgress(
            annotator_id=session['annotator_id'],
            model_name=model_name
        )
        db.session.add(progress)
        db.session.commit()
    
    if request.method == 'GET':
        return jsonify(progress.to_dict())
    
    elif request.method == 'POST':
        data = request.get_json()
        
        if 'currentUtteranceIndex' in data:
            progress.current_utterance_index = data['currentUtteranceIndex']
        
        if 'completedUtterances' in data:
            progress.completed_utterances = data['completedUtterances']
        
        progress.last_accessed = datetime.utcnow()
        db.session.commit()
        
        return jsonify(progress.to_dict())


@app.route('/api/stats/<model_name>')
@login_required
def get_stats(model_name):
    """Get annotation statistics for a specific model."""
    annotator_id = session['annotator_id']
    
    total_utterances = AnnotationData.query.filter_by(model_name=model_name).count()
    total_annotations = Annotation.query.filter_by(
        annotator_id=annotator_id,
        model_name=model_name
    ).count()
    
    # Count errors in all utterances for this model
    utterances = AnnotationData.query.filter_by(model_name=model_name).all()
    total_errors = 0
    for utt in utterances:
        # Count error markers
        total_errors += utt.asr_reconstructed.count('[DEL:')
        total_errors += utt.asr_reconstructed.count('[SUB:')
        total_errors += utt.asr_reconstructed.count('[INS:')
    
    progress = AnnotationProgress.query.filter_by(
        annotator_id=annotator_id,
        model_name=model_name
    ).first()
    current_index = progress.current_utterance_index if progress else 0
    
    return jsonify({
        'totalUtterances': total_utterances,
        'totalAnnotations': total_annotations,
        'totalErrors': total_errors,
        'currentIndex': current_index,
        'progress': round((total_annotations / total_errors * 100) if total_errors > 0 else 0, 1)
    })


@app.route('/api/export')
@login_required
def export_annotations():
    """Export annotations to JSON (optionally filtered by model)."""
    model_name = request.args.get('model')  # Optional model filter
    
    query = Annotation.query.filter_by(annotator_id=session['annotator_id'])
    if model_name:
        query = query.filter_by(model_name=model_name)
    
    annotations = query.all()
    
    export_data = {
        'exported_at': datetime.utcnow().isoformat(),
        'annotator_id': session['annotator_id'],
        'annotator_name': session['annotator_name'],
        'annotator_email': session['annotator_email'],
        'model_filter': model_name if model_name else 'all',
        'total_annotations': len(annotations),
        'annotations': [ann.to_dict() for ann in annotations]
    }
    
    return jsonify(export_data)


# ============================================================================
# ERROR HANDLERS
# ============================================================================

@app.errorhandler(404)
def not_found(error):
    """404 error handler."""
    return render_template('error.html', error='Page not found'), 404


@app.errorhandler(500)
def internal_error(error):
    """500 error handler."""
    db.session.rollback()
    return render_template('error.html', error='Internal server error'), 500


# ============================================================================
# CLI COMMANDS
# ============================================================================

@app.cli.command()
def init_db():
    """Initialize the database."""
    db.create_all()
    load_annotators()
    print("Database initialized successfully!")


@app.cli.command()
def backfill_medical_flags():
    """Add is_medical to already-loaded AnnotationData rows' error metadata.

    Needed because load_model_data() only computes errors (with is_medical)
    for newly-ingested utterances - existing rows keep whatever was stored at
    ingestion time. This updates extra_data['errors'] in place, preserving the
    original error_id/start_idx/etc for every error so previously-submitted
    Annotation rows (which reference error_id) are never orphaned; it only
    adds/refreshes the is_medical key and the ner_type/ner_group/ner_text keys
    (the NER entity each error sits inside, matched by word position).
    """
    updated_utterances = 0
    updated_errors = 0
    for utt in AnnotationData.query.all():
        extra_data = utt.extra_data or {}
        errors = extra_data.get('errors')
        if not errors:
            continue
        medical_vocab = ErrorExtractor.build_medical_vocab(extra_data.get('human_transcript_ner'))
        ner_hits = ErrorExtractor._ner_for_errors(
            extra_data.get('asr_reconstructed') or utt.asr_reconstructed or '',
            extra_data.get('human_transcript_ner'))
        changed = False
        for idx, error in enumerate(errors):
            hit = ner_hits[idx] if idx < len(ner_hits) else None
            ner = {
                'ner_type': hit[2] if hit else None,
                'ner_group': ErrorExtractor.NER_GROUPS.get(hit[2], 'Other') if hit else None,
                'ner_text': hit[3] if hit else None,
                'ner_match': hit[4] if hit else None,
            }
            for key, value in ner.items():
                if error.get(key) != value:
                    error[key] = value
                    changed = True
                    updated_errors += 1
            is_medical = ErrorExtractor._is_medical_error(
                error.get('error_type'), error.get('error_text', ''), medical_vocab
            )
            if error.get('is_medical') != is_medical:
                error['is_medical'] = is_medical
                changed = True
                updated_errors += 1
        if changed:
            extra_data['errors'] = errors
            utt.extra_data = extra_data
            flag_modified(utt, 'extra_data')
            db.session.add(utt)
            updated_utterances += 1
    db.session.commit()
    print(f"Backfilled is_medical/NER fields on {updated_errors} value(s) across {updated_utterances} utterance(s).")


@app.cli.command()
def load_sample_data():
    """Load sample annotation data."""
    sample_file = Path(__file__).parent / 'data' / 'whisper_annotation_data.json'
    if sample_file.exists():
        with open(sample_file) as f:
            data = json.load(f)
        
        for item in data[:10]:  # Load first 10 for testing
            utterance = AnnotationData(
                utterance_id=item['utterance_id'],
                human_transcript=item['human_transcript'],
                asr_reconstructed=item['asr_reconstructed'],
                extra_data=item
            )
            db.session.add(utterance)
        
        db.session.commit()
        print("Sample data loaded!")
    else:
        print("No sample data file found")


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
