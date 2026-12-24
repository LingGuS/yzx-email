"""测试环境的公共夹具：每个用例用独立的运行目录，离线桩 + 样例邮件 + 不外发。"""

import pytest


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("EMAIL_AGENT_WORKDIR", str(tmp_path / "rt"))
    monkeypatch.setenv("LLM_MODE", "mock")
    monkeypatch.setenv("MAIL_MODE", "fixture")
    monkeypatch.setenv("MAIL_SEND_MODE", "sink")
    monkeypatch.setenv("ALLOWED_READ_DIRS", f"uploads,evaluation/fixtures/uploads,{tmp_path}")
    from email_agent import runtime

    runtime.reset_runtime()
    yield
    runtime.reset_runtime()


@pytest.fixture
def rt(isolated_env):
    from email_agent.runtime import get_runtime

    return get_runtime()
