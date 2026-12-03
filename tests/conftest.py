"""Shared fixtures: the test catalogue of :mod:`catalogue_fixtures`."""

import copy

import pytest
from catalogue_fixtures import FIXTURE_VOICES, write_catalogue


@pytest.fixture
def fixture_catalogue(tmp_path):
    """Path to a copy of :data:`catalogue_fixtures.FIXTURE_VOICES`, written for this test."""
    return write_catalogue(tmp_path / "fixture_voices.json", copy.deepcopy(FIXTURE_VOICES))
