"""Regression tests for the coordinator callback without a running HA instance.

Run with: python -m unittest discover -s tests -v
The integration's pysma-plus dependency must be installed.
"""

import ast
import importlib.util
import logging
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pysmaplus as pysma

SOURCE = Path(__file__).resolve().parents[1] / "custom_components/pysmaplus/__init__.py"
BACKOFF_SPEC = importlib.util.spec_from_file_location(
    "backoff", SOURCE.with_name("backoff.py")
)
backoff_module = importlib.util.module_from_spec(BACKOFF_SPEC)
BACKOFF_SPEC.loader.exec_module(backoff_module)


class UpdateFailed(Exception):
    """Stand-in for HA's coordinator exception in this isolated callback test."""


def load_update_callback(device, backoff=None, entry_id="test-entry"):
    """Load the actual nested callback while replacing only its HA context."""
    tree = ast.parse(SOURCE.read_text())
    setup = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    callback = next(
        node
        for node in setup.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_update_data"
    )
    namespace = {
        "pysma": pysma,
        "sma": device,
        "sensor_def": [],
        "backoff": backoff or backoff_module.LoginBackoff(),
        "LoginBackoffActive": backoff_module.LoginBackoffActive,
        "entry": SimpleNamespace(
            entry_id=entry_id,
            data={"host": "test-inverter", "access": "ennexos", "device": "IGULD:SELF"}
        ),
        "CONF_HOST": "host",
        "CONF_ACCESS": "access",
        "CONF_DEVICE": "device",
        "_LOGGER": logging.getLogger("test.pysmaplus.coordinator"),
        "UpdateFailed": UpdateFailed,
    }
    exec(
        compile(ast.Module(body=[callback], type_ignores=[]), str(SOURCE), "exec"),
        namespace,
    )
    return namespace["async_update_data"]


class AuthenticationFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_terminal_authentication_failure_is_an_update_failure(self):
        error = pysma.exceptions.SmaAuthenticationException("HTTP 401 after retry")
        device = SimpleNamespace(read=AsyncMock(side_effect=error))
        with self.assertLogs("test.pysmaplus.coordinator", level="WARNING"):
            with self.assertRaises(UpdateFailed) as caught:
                await load_update_callback(device)()
        self.assertIs(caught.exception.__cause__, error)
        device.read.assert_awaited_once()

    async def test_connection_failure_remains_an_update_failure(self):
        error = pysma.exceptions.SmaConnectionException("Disconnected")
        device = SimpleNamespace(read=AsyncMock(side_effect=error))
        with self.assertLogs("test.pysmaplus.coordinator", level="WARNING"):
            with self.assertRaises(UpdateFailed) as caught:
                await load_update_callback(device)()
        self.assertIs(caught.exception.__cause__, error)

    async def test_successful_read_remains_successful(self):
        device = SimpleNamespace(read=AsyncMock(return_value=True))
        with self.assertNoLogs("test.pysmaplus.coordinator", level="WARNING"):
            self.assertIsNone(await load_update_callback(device)())
        device.read.assert_awaited_once_with([], "IGULD:SELF")


class LoginBackoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 0.0
        self.backoff = backoff_module.LoginBackoff(clock=lambda: self.now)
        self.rejected = pysma.exceptions.SmaAuthenticationException("rejected")

    async def fail(self, key, func):
        with self.assertRaises(pysma.exceptions.SmaAuthenticationException):
            await self.backoff.run(key, func)

    async def skipped(self, key, func):
        with self.assertRaises(backoff_module.LoginBackoffActive):
            await self.backoff.run(key, func)

    async def test_delay_doubles_up_to_the_maximum(self):
        read = AsyncMock(side_effect=self.rejected)
        await self.fail("a", read)
        for delay in (30, 60, 120, 240, 480, 900, 900):
            self.now += delay - 1
            await self.skipped("a", read)
            self.now += 1
            await self.fail("a", read)
        self.assertEqual(read.await_count, 8)

    async def test_healthy_entry_continues_and_does_not_reset_the_delay(self):
        bad = AsyncMock(side_effect=self.rejected)
        good = AsyncMock(return_value=True)
        await self.fail("a", bad)
        self.assertTrue(await self.backoff.run("b", good))
        await self.skipped("a", bad)

    async def test_only_one_failed_entry_tries_after_the_delay(self):
        read = AsyncMock(side_effect=self.rejected)
        await self.fail("a", read)
        await self.fail("b", read)
        self.now = 30
        await self.fail("a", read)
        await self.skipped("b", read)
        self.assertEqual(read.await_count, 3)

    async def test_success_releases_all_entries(self):
        bad = AsyncMock(side_effect=self.rejected)
        good = AsyncMock(return_value=True)
        await self.fail("a", bad)
        await self.fail("b", bad)
        self.now = 30
        await self.backoff.run("a", good)
        await self.backoff.run("b", good)
        self.assertEqual(good.await_count, 2)

    async def test_skipped_poll_is_a_quiet_update_failure(self):
        device = SimpleNamespace(read=AsyncMock(side_effect=self.rejected))
        callback = load_update_callback(device, self.backoff)
        with self.assertLogs("test.pysmaplus.coordinator", level="WARNING"):
            with self.assertRaises(UpdateFailed):
                await callback()
        with self.assertNoLogs("test.pysmaplus.coordinator", level="WARNING"):
            with self.assertRaises(UpdateFailed):
                await callback()
        device.read.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
