from shutil import copyfile
from stat import S_IMODE

import pytest
from dotenv import dotenv_values

from scripts.init_env import ROOT, TEMPLATES, initialize


@pytest.fixture
def backend(tmp_path):
    for template in TEMPLATES.values():
        copyfile(ROOT / template, tmp_path / template)
    return tmp_path


@pytest.mark.parametrize("profile", ["local", "server"])
def test_fresh_install_uses_the_template_without_runtime(backend, profile):
    template = dotenv_values(backend / TEMPLATES[profile])
    target = backend / ".env.local"
    initialize(backend, profile)
    settings = dotenv_values(target)
    assert settings["APP_ENV"] == profile
    assert settings["ONLYOFFICE_ENABLED"] == "false"
    assert settings["JWT_SECRET_KEY"] != settings["ONLYOFFICE_JWT_SECRET"]
    for name in ("JWT_SECRET_KEY", "ONLYOFFICE_JWT_SECRET"):
        assert not template[name]
        assert len(bytes.fromhex(settings[name])) == 32
        template[name] = settings[name]
    assert settings == template
    assert S_IMODE(target.stat().st_mode) == 0o600
    assert not (backend / ".runtime").exists()

    before = target.read_bytes()
    initialize(backend, profile)
    assert target.read_bytes() == before


def test_upgrade_preserves_site_settings_and_imports_only_office_keys(backend):
    target = backend / ".env.local"
    target.write_text("POSTGRES_DB=existing\nONLYOFFICE_ENABLED=false\nONLYOFFICE_JWT_SECRET=\n")
    runtime = backend / ".runtime"
    runtime.mkdir()
    secret = "old-docs-key-" * 3
    (runtime / "onlyoffice.env").write_text(
        f"ONLYOFFICE_JWT_SECRET={secret}\nONLYOFFICE_ENABLED=true\n"
        "ONLYOFFICE_API_URL=http://custom:5000\nPOSTGRES_DB=other\nUNUSED=value\n"
    )
    initialize(backend, "server")
    result = dotenv_values(target)
    assert result["POSTGRES_DB"] == "existing"
    assert "JWT_SECRET_KEY" not in result
    assert "UNUSED" not in result
    assert result["ONLYOFFICE_JWT_SECRET"] == secret
    assert result["ONLYOFFICE_ENABLED"] == "false"
    assert result["ONLYOFFICE_API_URL"] == "http://custom:5000"
    assert result["ONLYOFFICE_INTERNAL_URL"] == "http://172.30.33.2"


@pytest.mark.parametrize("secret", ["too-short", "same-as-login-" * 3])
def test_invalid_docs_secret_leaves_existing_configuration_intact(backend, secret):
    target = backend / ".env.local"
    before = f"JWT_SECRET_KEY={'same-as-login-' * 3}\nONLYOFFICE_JWT_SECRET={secret}\n"
    target.write_text(before)
    with pytest.raises(SystemExit, match="独立 Docs 密钥"):
        initialize(backend, "local")
    assert target.read_text() == before
