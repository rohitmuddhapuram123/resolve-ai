"""Offline process coordination, with the BAND listener replaced by a double."""

import asyncio

import pytest

from backend import payment_runtime


def test_listener_and_poller_shutdown_together(monkeypatch):
    async def check():
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def listener(*args, **kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        async def poller(*args):
            await started.wait()
            raise RuntimeError("synthetic fatal persistence error")

        monkeypatch.setattr(payment_runtime, "run_listener", listener)
        monkeypatch.setattr(payment_runtime, "poll_role", poller)
        with pytest.raises(RuntimeError, match="synthetic fatal"):
            await payment_runtime.run_listener_and_poll(None, None, "atlas", None, 1)
        assert stopped.is_set()

    asyncio.run(check())
