import os
import uuid
import zipfile
import subprocess
import json
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template, g
from flask_sqlalchemy import SQLAlchemy
from flask_bcrypt import Bcrypt
import jwt

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'change-this-in-production')
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///clipcutter.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024  # 500MB upload limit

UPLOAD_DIR = Path('uploads')
OUTPUT_DIR = Path('outputs')
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

MAX_DURATION_SECONDS = 300  # 5 minutes hard cap

db = SQLAlchemy(app)
bcrypt = Bcrypt(app)


# ── Models ──────────────────────────────────────────────────────────────────

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    jobs = db.relationship('Job', backref='user', lazy=True)

class Job(db.Model):
    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    filename = db.Column(db.String(256), nullable=False)
    status = db.Column(db.String(32), default='queued')  # queued, processing, done, error
    output_format = db.Column(db.String(8), default='mp4')
    clip_count = db.Column(db.Integer, default=0)
    error_msg = db.Column(db.String(512))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    download_token = db.Column(db.String(64), unique=True)


# ── Auth helpers ─────────────────────────────────────────────────────────────

def make_token(user_id):
    payload = {
        'user_id': user_id,
        'exp': datetime.utcnow() + timedelta(days=30)
    }
    return jwt.encode(payload, app.config['SECRET_KEY'], algorithm='HS256')

def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.headers.get('Authorization', '')
        if not auth.startswith('Bearer '):
            return jsonify({'error': 'Missing token'}), 401
        token = auth.split(' ', 1)[1]
        try:
            payload = jwt.decode(token, app.config['SECRET_KEY'], algorithms=['HS256'])
            g.user = User.query.get(payload['user_id'])
            if not g.user:
                return jsonify({'error': 'User not found'}), 401
        except jwt.ExpiredSignatureError:
            return jsonify({'error': 'Token expired'}), 401
        except jwt.InvalidTokenError:
            return jsonify({'error': 'Invalid token'}), 401
        return f(*args, **kwargs)
    return decorated


# ── Video helpers ─────────────────────────────────────────────────────────────

def get_duration(filepath):
    """Return video duration in seconds using ffprobe."""
    cmd = [
        'ffprobe', '-v', 'quiet', '-print_format', 'json',
        '-show_format', filepath
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    data = json.loads(result.stdout)
    return float(data['format']['duration'])


def detect_cuts(filepath):
    """
    Detect hard cut points using ffmpeg scene detection.
    Returns list of timestamps (in seconds) where cuts occur.
    Filters out transitions by requiring high scene score (>0.4).
    """
    cmd = [
        'ffprobe', '-v', 'quiet', '-print_format', 'json',
        '-show_frames', '-select_streams', 'v',
        '-show_entries', 'frame=pkt_pts_time,tags',
        '-f', 'lavfi',
        f'movie={filepath},select=gt(scene\\,0.4)',
        filepath
    ]
    # Use ffmpeg's scene filter directly — cleaner
    scene_cmd = [
        'ffmpeg', '-i', filepath,
        '-vf', 'select=gt(scene\\,0.4),showinfo',
        '-vsync', 'vfr', '-f', 'null', '-'
    ]
    result = subprocess.run(scene_cmd, capture_output=True, text=True)

    cuts = [0.0]
    for line in result.stderr.split('\n'):
        if 'pts_time:' in line and 'showinfo' in line:
            try:
                pts_part = [p for p in line.split() if p.startswith('pts_time:')][0]
                t = float(pts_part.split(':')[1])
                if t > 0.5:  # ignore cuts within first 0.5s
                    cuts.append(t)
            except (IndexError, ValueError):
                continue
    return sorted(set(cuts))


def extract_clips(filepath, cuts, duration, output_format, output_dir):
    """
    Extract each segment between cut points.
    Uses stream copy (no re-encode) for speed when format matches input.
    Falls back to fast encode for format conversion.
    Returns list of output clip paths.
    """
    input_ext = Path(filepath).suffix.lower().lstrip('.')
    segments = list(zip(cuts, cuts[1:] + [duration]))
    clips = []

    for i, (start, end) in enumerate(segments):
        seg_duration = end - start
        if seg_duration < 0.5:  # skip sub-half-second fragments
            continue

        out_name = f'clip_{i+1:03d}.{output_format}'
        out_path = output_dir / out_name

        if output_format == input_ext:
            # Stream copy — no quality loss, very fast
            cmd = [
                'ffmpeg', '-y',
                '-ss', str(start),
                '-i', filepath,
                '-t', str(seg_duration),
                '-c', 'copy',
                '-avoid_negative_ts', '1',
                str(out_path)
            ]
        else:
            # Re-encode to target format
            cmd = [
                'ffmpeg', '-y',
                '-ss', str(start),
                '-i', filepath,
                '-t', str(seg_duration),
                '-c:v', 'libx264', '-preset', 'fast', '-crf', '18',
                '-c:a', 'aac', '-b:a', '192k',
                str(out_path)
            ]

        subprocess.run(cmd, capture_output=True)
        if out_path.exists() and out_path.stat().st_size > 0:
            clips.append(out_path)

    return clips


def zip_clips(clips, zip_path):
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for clip in clips:
            zf.write(clip, clip.name)


def process_job(job_id):
    """Full processing pipeline for a job."""
    with app.app_context():
        job = Job.query.get(job_id)
        if not job:
            return

        job.status = 'processing'
        db.session.commit()

        try:
            video_path = str(UPLOAD_DIR / job_id / job.filename)
            job_output_dir = OUTPUT_DIR / job_id
            job_output_dir.mkdir(parents=True, exist_ok=True)

            # Check duration
            duration = get_duration(video_path)
            if duration > MAX_DURATION_SECONDS:
                job.status = 'error'
                job.error_msg = f'Video is {duration:.0f}s — max is {MAX_DURATION_SECONDS}s (5 min).'
                db.session.commit()
                return

            # Detect cuts
            cuts = detect_cuts(video_path)

            # Extract clips
            clips = extract_clips(video_path, cuts, duration, job.output_format, job_output_dir)
            job.clip_count = len(clips)

            # Zip everything
            zip_path = OUTPUT_DIR / f'{job_id}.zip'
            zip_clips(clips, zip_path)

            # Generate download token
            job.download_token = str(uuid.uuid4()).replace('-', '')
            job.status = 'done'
            db.session.commit()

        except Exception as e:
            job.status = 'error'
            job.error_msg = str(e)[:500]
            db.session.commit()


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/register', methods=['POST'])
def register():
    data = request.get_json()
    email = (data.get('email') or '').strip().lower()
    password = data.get('password') or ''

    if not email or not password:
        return jsonify({'error': 'Email and password required'}), 400
    if len(password) < 8:
        return jsonify({'error': 'Password must be at least 8 characters'}), 400
    if User.query.filter_by(email=email).first():
        return jsonify({'error': 'Email already registered'}), 409

    pw_hash = bcrypt.generate_password_hash(password).decode('utf-8')
    user = User(email=email, password_hash=pw_hash)
    db.session.add(user)
    db.session.commit()

    return jsonify({'token': make_token(user.id), 'email': user.email}), 201

@app.route('/api/login', methods=['POST'])
def login():
    data = request.get_json()
    email = (data.get('email') or '').strip().lower()
    password = data.get('password') or ''

    user = User.query.filter_by(email=email).first()
    if not user or not bcrypt.check_password_hash(user.password_hash, password):
        return jsonify({'error': 'Invalid email or password'}), 401

    return jsonify({'token': make_token(user.id), 'email': user.email})

@app.route('/api/upload', methods=['POST'])
@require_auth
def upload():
    if 'video' not in request.files:
        return jsonify({'error': 'No file uploaded'}), 400

    file = request.files['video']
    output_format = request.form.get('format', 'mp4').lower()
    if output_format not in ('mp4', 'mov', 'original'):
        output_format = 'mp4'

    job_id = str(uuid.uuid4())
    upload_dir = UPLOAD_DIR / job_id
    upload_dir.mkdir(parents=True)

    filename = file.filename
    save_path = upload_dir / filename
    file.save(str(save_path))

    # Quick size sanity check
    if save_path.stat().st_size < 1000:
        save_path.unlink()
        return jsonify({'error': 'File too small — probably not a valid video'}), 400

    # Resolve 'original' format
    if output_format == 'original':
        output_format = Path(filename).suffix.lower().lstrip('.') or 'mp4'

    job = Job(
        id=job_id,
        user_id=g.user.id,
        filename=filename,
        output_format=output_format,
        status='queued'
    )
    db.session.add(job)
    db.session.commit()

    # Process synchronously (use Celery/RQ for async in production)
    process_job(job_id)

    return jsonify({'job_id': job_id})

@app.route('/api/status/<job_id>')
@require_auth
def job_status(job_id):
    job = Job.query.filter_by(id=job_id, user_id=g.user.id).first()
    if not job:
        return jsonify({'error': 'Job not found'}), 404

    resp = {
        'status': job.status,
        'clip_count': job.clip_count,
        'filename': job.filename,
    }
    if job.status == 'done':
        resp['download_token'] = job.download_token
    if job.status == 'error':
        resp['error'] = job.error_msg
    return jsonify(resp)

@app.route('/api/jobs')
@require_auth
def list_jobs():
    jobs = Job.query.filter_by(user_id=g.user.id).order_by(Job.created_at.desc()).limit(20).all()
    return jsonify([{
        'id': j.id,
        'filename': j.filename,
        'status': j.status,
        'clip_count': j.clip_count,
        'created_at': j.created_at.isoformat(),
        'download_token': j.download_token if j.status == 'done' else None
    } for j in jobs])

@app.route('/download/<token>')
def download(token):
    """Public download link — anyone with the token can download."""
    job = Job.query.filter_by(download_token=token, status='done').first()
    if not job:
        return 'Download link invalid or expired.', 404
    zip_path = OUTPUT_DIR / f'{job.id}.zip'
    if not zip_path.exists():
        return 'File not found.', 404
    return send_file(
        str(zip_path),
        as_attachment=True,
        download_name=f'{Path(job.filename).stem}_clips.zip'
    )


if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    app.run(debug=False, host='0.0.0.0', port=5000)
