"""Unit tests for settings, config file parsing and CLI overrides."""

import argparse
import os
import tempfile
import unittest

from MobaXSuite.config import (
    ConfigError,
    Settings,
    apply_overrides,
    load_settings,
    validate,
)


class DefaultsTests(unittest.TestCase):
    def test_defaults_run_without_arguments(self):
        settings = Settings()
        self.assertEqual(settings.listen_host, "127.0.0.1")
        self.assertEqual(settings.listen_port, 2222)
        self.assertEqual(settings.target_host, "127.0.0.1")
        self.assertEqual(settings.target_port, 22)
        self.assertEqual(validate(settings).log_level, "INFO")

    def test_validate_rejects_bad_values(self):
        with self.assertRaises(ConfigError):
            validate(Settings(target_port=0))
        with self.assertRaises(ConfigError):
            validate(Settings(listen_port=70000))
        with self.assertRaises(ConfigError):
            validate(Settings(chunk_size=10))
        with self.assertRaises(ConfigError):
            validate(Settings(connect_timeout=0))
        with self.assertRaises(ConfigError):
            validate(Settings(log_level="LOUD"))


class ConfigFileTests(unittest.TestCase):
    def write_config(self, text):
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".ini", delete=False, encoding="utf-8"
        )
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_reads_file_values(self):
        path = self.write_config(
            "[relay]\n"
            "listen_host = 0.0.0.0\n"
            "listen_port = 2022\n"
            "target_host = example.com\n"
            "target_port = 2200\n"
            "connect_timeout = 2.5\n"
            "chunk_size = 8192\n"
            "backlog = 4\n"
            "log_level = debug\n"
            "log_file = /tmp/mobaxstream.log\n"
        )
        settings = load_settings(path)
        self.assertEqual(settings.listen_host, "0.0.0.0")
        self.assertEqual(settings.listen_port, 2022)
        self.assertEqual(settings.target_host, "example.com")
        self.assertEqual(settings.target_port, 2200)
        self.assertEqual(settings.connect_timeout, 2.5)
        self.assertEqual(settings.chunk_size, 8192)
        self.assertEqual(settings.backlog, 4)
        self.assertEqual(settings.log_level, "DEBUG")
        self.assertEqual(settings.log_file, "/tmp/mobaxstream.log")

    def test_partial_file_falls_back_to_defaults(self):
        path = self.write_config("[relay]\ntarget_host = example.com\n")
        settings = load_settings(path)
        self.assertEqual(settings.target_host, "example.com")
        self.assertEqual(settings.listen_port, 2222)
        self.assertEqual(settings.target_port, 22)

    def test_missing_section_is_an_error(self):
        path = self.write_config("[other]\nx = 1\n")
        with self.assertRaises(ConfigError):
            load_settings(path)

    def test_bad_integer_is_an_error(self):
        path = self.write_config("[relay]\ntarget_port = ssh\n")
        with self.assertRaises(ConfigError):
            load_settings(path)

    def test_explicit_missing_file_is_an_error(self):
        with self.assertRaises(ConfigError):
            load_settings("/nonexistent/mobaxstream.ini")


class OverrideTests(unittest.TestCase):
    def test_cli_values_win(self):
        base = Settings()
        args = argparse.Namespace(
            listen_host=None,
            listen_port=3333,
            target_host="example.com",
            target_port=None,
            connect_timeout=None,
            chunk_size=None,
            backlog=None,
            log_level="warning",
            log_file=None,
        )
        merged = apply_overrides(base, args)
        self.assertEqual(merged.listen_port, 3333)
        self.assertEqual(merged.target_host, "example.com")
        self.assertEqual(merged.log_level, "WARNING")
        self.assertEqual(merged.target_port, 22)       # untouched default
        self.assertEqual(base.listen_port, 2222)       # original not mutated

    def test_no_overrides_returns_same_object(self):
        base = Settings()
        merged = apply_overrides(base, argparse.Namespace())
        self.assertIs(merged, base)


if __name__ == "__main__":
    unittest.main()
