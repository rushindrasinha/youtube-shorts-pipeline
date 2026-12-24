"""Tests for pipeline/config.py — key resolution, utilities."""

import json
import os
from pathlib import Path
from unittest.mock import patch

from verticals.config import _get_key, extract_keywords, get_firecrawl_key, load_config


class TestGetKey:
    def test_env_var_priority(self):
        with patch.dict(os.environ, {"TEST_API_KEY": "from_env"}):
            assert _get_key("TEST_API_KEY") == "from_env"

    def test_returns_empty_for_missing(self):
        with patch.dict(os.environ, {}, clear=True):
            assert _get_key("NONEXISTENT_KEY_XYZ") == ""

    @patch("verticals.config.CONFIG_FILE")
    def test_reads_from_config(self, mock_path):
        mock_path.exists.return_value = True
        mock_path.read_text.return_value = json.dumps({"MY_KEY": "from_config"})

        with patch.dict(os.environ, {}, clear=True):
            result = _get_key("MY_KEY")
            assert result == "from_config"

    def test_get_firecrawl_key_from_env(self):
        with patch.dict(os.environ, {"FIRECRAWL_API_KEY": "fc-test-123"}, clear=True):
            assert get_firecrawl_key() == "fc-test-123"

    @patch("verticals.config.CONFIG_FILE")
    def test_get_firecrawl_key_from_config(self, mock_path):
        mock_path.exists.return_value = True
        mock_path.read_text.return_value = json.dumps({"FIRECRAWL_API_KEY": "fc-cfg-456"})
        with patch.dict(os.environ, {}, clear=True):
            assert get_firecrawl_key() == "fc-cfg-456"


class TestExtractKeywords:
    def test_basic_extraction(self):
        result = extract_keywords("The quick brown fox jumps over the lazy dog")
        words = result.split()
        assert "the" not in words
        assert "over" not in words
        assert len(words) <= 4

    def test_lowercase(self):
        result = extract_keywords("UPPER Case Words HERE")
        for w in result.split():
            assert w == w.lower()


class TestLoadConfig:
    @patch("verticals.config.CONFIG_FILE")
    def test_loads_valid_json(self, mock_path):
        mock_path.exists.return_value = True
        mock_path.read_text.return_value = json.dumps({"key": "value"})
        assert load_config() == {"key": "value"}

    @patch("verticals.config.CONFIG_FILE")
    def test_returns_empty_for_missing(self, mock_path):
        mock_path.exists.return_value = False
        assert load_config() == {}

    @patch("verticals.config.CONFIG_FILE")
    def test_returns_empty_for_invalid_json(self, mock_path):
        mock_path.exists.return_value = True
        mock_path.read_text.return_value = "not json"
        assert load_config() == {}
