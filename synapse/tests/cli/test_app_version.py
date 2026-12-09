import json

from synapse.cli.build import DEFAULT_APP_VERSION, app_version, validate_manifest


def _manifest(tmp_path, **fields):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"name": "my-app", **fields}))
    return validate_manifest(str(path))


def test_version_comes_from_the_manifest(tmp_path):
    assert app_version(_manifest(tmp_path, version="1.4.2")) == "1.4.2"


def test_missing_version_falls_back_to_the_default(tmp_path):
    assert app_version(_manifest(tmp_path)) == DEFAULT_APP_VERSION


def test_invalid_versions_are_rejected(tmp_path):
    for bad in ["v1.0", "1.0-2", "", "1 0", 3]:
        assert _manifest(tmp_path, version=bad) is False, bad


def test_debian_style_versions_are_accepted(tmp_path):
    for good in ["2", "1.0.0", "1.2.0~rc1", "1.2.0+dev.3"]:
        assert app_version(_manifest(tmp_path, version=good)) == good
