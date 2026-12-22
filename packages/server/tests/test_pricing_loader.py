"""Where the pricing table is loaded from, in a checkout and in the image (#375)."""

import json
from pathlib import Path

import pricing
from pricing import _DEFAULT_PRICING_JSON, _candidate_paths, _load_pricing_table

# The Dockerfile copies packages/server to /app, so the module is
# /app/pricing.py, whose only parents are /app and /.
IMAGE_MODULE = Path("/app/pricing.py")
CHECKOUT_MODULE = Path("/repo/packages/server/pricing.py")


def test_image_layout_uses_the_package_local_file():
    assert _candidate_paths(IMAGE_MODULE, None) == [Path("/app/pricing.json")]


def test_checkout_layout_falls_back_to_the_repository_file():
    assert _candidate_paths(CHECKOUT_MODULE, None) == [
        Path("/repo/packages/server/pricing.json"),
        Path("/repo/pricing.json"),
    ]


def test_configured_file_is_tried_first():
    assert _candidate_paths(IMAGE_MODULE, "/etc/agentscope/pricing.json") == [
        Path("/etc/agentscope/pricing.json"),
        Path("/app/pricing.json"),
    ]


def test_module_at_the_filesystem_root_has_only_its_own_directory():
    assert _candidate_paths(Path("/pricing.py"), None) == [Path("/pricing.json")]


def test_loading_in_the_image_layout_does_not_crash(monkeypatch):
    """Importing pricing in the image raised IndexError and uvicorn exited.

    /app/pricing.json does not exist on the test machine, so the loader falls
    back to the embedded table instead of crashing.
    """
    monkeypatch.delenv("AGENTSCOPE_PRICING_FILE", raising=False)
    expected = pricing._normalise_pricing(json.loads(_DEFAULT_PRICING_JSON))
    assert _load_pricing_table(IMAGE_MODULE) == expected


def test_loading_in_the_image_layout_reads_the_package_local_file(
    tmp_path, monkeypatch
):
    """The image's /app/pricing.json is used: stand in for it via the
    configured path, the only way to place a file at a known location."""
    custom = tmp_path / "pricing.json"
    custom.write_text(json.dumps({"Model-X": {"input": 1, "output": 2}}))
    monkeypatch.setenv("AGENTSCOPE_PRICING_FILE", str(custom))
    assert _load_pricing_table(IMAGE_MODULE) == {
        "model-x": {"input": 1.0, "output": 2.0}
    }
