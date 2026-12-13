"""
Basic functionality tests for media_preview_generator.
"""

import pytest


class TestBasicFunctionality:
    """Test basic functionality without complex mocking."""

    def test_package_imports(self):
        """Test that the package can be imported."""
        import re

        import media_preview_generator

        assert hasattr(media_preview_generator, "__version__")
        # Version should be in PEP 440 format (e.g., "2.0.0", "2.1.2.post0", "0.0.0+unknown", "2.3.1.dev5+g1234abc")
        # Pattern matches setuptools-scm generated versions
        version_pattern = r"^\d+\.\d+\.\d+(?:\.(?:post|dev)\d+)?(?:\+[a-zA-Z0-9.-]+)?$"
        assert re.match(version_pattern, media_preview_generator.__version__), (
            f"Version '{media_preview_generator.__version__}' doesn't match PEP 440 format"
        )

    def test_no_cli_module(self):
        """Test that CLI module has been removed."""
        import importlib

        with pytest.raises(ModuleNotFoundError):
            importlib.import_module("media_preview_generator.cli")
