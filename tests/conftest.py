"""Test fixtures: build an isolated, deterministic tape set per test session."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_sample_volumes import build_volumes  # noqa: E402


@pytest.fixture(scope="session")
def volumes_dir(tmp_path_factory) -> Path:
    dest = tmp_path_factory.mktemp("volumes")
    build_volumes(dest, quiet=True)
    return dest


@pytest.fixture()
def app(volumes_dir):
    from app import create_app

    application = create_app(volumes_dir=volumes_dir, testing=True)
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def catalog(app):
    return app.extensions["catalog_store"].get()
