"""Pytest configuration: keep domain modules importable without Postgres/Redis.

The application reads required settings at import time, so populate a minimal
environment before any ``core``/``domain`` module that imports config.  The
reconciliation engine itself is stdlib-only.
"""
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("PROJECT_ID", "test-project")
os.environ.setdefault("JWT_SECRET", "test-secret-key-at-least-32-characters-long")
os.environ.setdefault("SEED_DEMO", "false")
