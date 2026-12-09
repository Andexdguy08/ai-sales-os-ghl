"""Test setup. Every test runs on a temporary SQLite file with mock/simulated adapters and a frozen clock.
No test can reach GHL, Gemini, Retell or ElevenLabs: the modes are forced before the app is imported."""
import os
import shutil
from datetime import datetime, timezone

os.environ.update({"GHL_MODE": "mock", "VOICE_MODE": "simulator", "LLM_MODE": "fallback", "OS_DISABLE_ENGINE": "1",
                   "OS_WEBHOOK_SECRET": "test-secret-123", "GHL_TOKEN_FILE": "/nonexistent/token",
                   "GHL_WEBHOOK_PUBLIC_KEY_FILE": "/nonexistent/key", "GHL_MAPPING_FILE": "/nonexistent/mapping.json"})
for name in ("GEMINI_API_KEY", "RETELL_API_KEY", "ELEVENLABS_API_KEY", "TEST_CALL_NUMBER", "GHL_WEBHOOK_PUBLIC_KEY",
             "OS_ALLOW_REMOTE_UI", "OS_CONFIG_DIR"):
    os.environ.pop(name, None)

import pytest  # noqa: E402

from app import clock, config, db, seed  # noqa: E402

NOW = datetime(2026, 11, 30, 14, 0, 0, tzinfo=timezone.utc)   # a Monday, mid working day in the US


@pytest.fixture(autouse=True)
def frozen_clock():
    clock.set_fixed(NOW)
    yield
    clock.set_fixed(None)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    """Empty database with the schema only."""
    monkeypatch.setenv("OS_DB_PATH", str(tmp_path / "test.db"))
    connection = db.connect()
    db.init(connection)
    yield connection
    connection.close()


@pytest.fixture(scope="session")
def seeded_template(tmp_path_factory):
    path = tmp_path_factory.mktemp("seed") / "seeded.db"
    os.environ["OS_DB_PATH"] = str(path)
    clock.set_fixed(NOW)
    connection = db.connect()
    counts = seed.run(connection)
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    os.environ.pop("OS_DB_PATH", None)
    return path, counts


@pytest.fixture
def seeded(tmp_path, monkeypatch, seeded_template):
    """A private copy of the fully seeded demo database."""
    path = tmp_path / "seeded.db"
    shutil.copy(seeded_template[0], path)
    monkeypatch.setenv("OS_DB_PATH", str(path))
    connection = db.connect()
    yield connection
    connection.close()


@pytest.fixture
def client(seeded):
    from fastapi.testclient import TestClient

    from app.main import app
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def config_copy(tmp_path, monkeypatch):
    """A writable copy of config/, so a test can change a rule and prove the outcome changes without code changes."""
    target = tmp_path / "config"
    shutil.copytree(config.ROOT / "config", target)
    monkeypatch.setenv("OS_CONFIG_DIR", str(target))
    return target


def make_closer(conn, key, *, tz="UTC", start="09:00", end="17:00", cap=5, specs=("generalist",), grades=("A", "B"),
                days=(0, 1, 2, 3, 4, 5, 6)):
    conn.execute(
        "INSERT INTO closers(key, name, ghl_user_id, timezone, work_start, work_end, work_days, daily_cap, specialisations, grades)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)", (key, key.title(), f"user_{key}", tz, start, end, db.j(list(days)), cap,
                                         db.j(list(specs)), db.j(list(grades))))
    return db.one(conn, "SELECT * FROM closers WHERE key=?", (key,))


def make_lead(conn, ext_id, name=None):
    conn.execute("INSERT INTO leads(ext_id, name, created_at) VALUES(?,?,?)", (ext_id, name or ext_id, clock.now_iso()))
    return db.one(conn, "SELECT * FROM leads WHERE ext_id=?", (ext_id,))
