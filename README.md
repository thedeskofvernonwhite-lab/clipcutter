# ClipCutter

Drop a video. Get clean cuts — every shot, frame-accurate, no transitions.

---

## What it does

- Users register/log in with email + password
- Upload a video (up to 5 minutes, 500 MB)
- Detects every hard cut using FFmpeg scene detection
- Exports each clean shot as an individual clip
- Packages all clips into a `.zip`
- Generates a shareable download link (anyone with the link can download)

---

## Deploy to Render (free)

### 1. Push to GitHub

```bash
git init
git add .
git commit -m "initial"
gh repo create clipcutter --public --push
```

Or manually create a repo at github.com and push.

### 2. Create a Render account

Go to https://render.com and sign up (free).

### 3. Deploy via Blueprint

- Go to **New → Blueprint**
- Connect your GitHub repo
- Render reads `render.yaml` and auto-creates:
  - A web service with FFmpeg installed
  - A PostgreSQL database
  - A persistent disk for uploads/outputs

### 4. Initialize the database

In the Render dashboard → your web service → **Shell**:

```bash
python init_db.py
```

### 5. Your app is live

Render gives you a URL like `https://clipcutter.onrender.com`

Share that link. Users register, upload, get clips.

---

## Run locally

```bash
# Install ffmpeg
brew install ffmpeg         # macOS
sudo apt install ffmpeg     # Ubuntu

# Install Python deps
pip install -r requirements.txt

# Run
python app.py
# → http://localhost:5000
```

---

## Tech stack

| Layer | Tool |
|-------|------|
| Backend | Flask (Python) |
| Video | FFmpeg + scene detection |
| Auth | JWT tokens + bcrypt |
| Database | PostgreSQL (SQLite locally) |
| Hosting | Render (free tier) |

---

## Limits

| Constraint | Value |
|------------|-------|
| Max video duration | 5 minutes (300s) |
| Max upload size | 500 MB |
| Scene threshold | 0.4 (filters fades/transitions) |
| Clip min length | 0.5 seconds |

---

## Notes

- Clips are extracted with **stream copy** (no re-encode) when the output format matches input — near-instant, zero quality loss.
- Format conversion (e.g. MKV → MP4) uses libx264 fast preset, CRF 18 — high quality, reasonable speed.
- Download links are permanent tokens — they don't expire unless you delete the job from the DB.
- For high traffic, swap synchronous processing in `app.py` for Celery + Redis.
