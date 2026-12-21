"""Shared test setup."""

import pytest

from colmi_ring_tools import ble


@pytest.fixture(autouse=True)
def no_stop_flush_pause(monkeypatch):
    """The 0.3 s wait between a stop packet and the disconnect is real time; tests that
    are about it set ble.STOP_FLUSH_PAUSE themselves."""
    monkeypatch.setattr(ble, "STOP_FLUSH_PAUSE", 0)
