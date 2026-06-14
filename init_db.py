#!/usr/bin/env python3
"""Run this once after first deploy to create DB tables."""
from app import app, db
with app.app_context():
    db.create_all()
    print("Database tables created.")
