import pytest

from labhq.test_guard import _ORIGINAL_HOME


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("LABHQ_TEST_REAL_HOME", str(_ORIGINAL_HOME))
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CACHE_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(home))
    for name in ("LABHQ_CONFIG", "LABHQ_WORKDIR", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
