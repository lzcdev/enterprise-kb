"""P2 状态外置测试：会话 TTL/容量淘汰 + 工厂选后端 + Redis 延迟导入。"""
import pytest

from app.agent.factory import build_agent
from app.agent.memory import InMemorySessionStore, RedisSessionStore, build_session_store
from app.security.ratelimit import RedisWindowLimiter, get_limiter
from app.config import settings


def test_session_ttl_expires(monkeypatch):
    """超过 TTL 的会话被清理，get 返回空。"""
    store = InMemorySessionStore(ttl_seconds=1)
    store.append("t1", "s1", "user", "hi")
    assert len(store.get("t1", "s1")) == 1
    # 直接改最后访问时间模拟闲置超时（无需真的 sleep）
    store._last_access[("t1", "s1")] -= 2
    assert store.get("t1", "s1") == []
    assert store.count() == 0


def test_session_max_sessions_evicts_oldest():
    """超过 max_sessions 时淘汰最久未活动的会话。"""
    store = InMemorySessionStore(max_sessions=2)
    store.append("t1", "s1", "user", "a")
    store.append("t1", "s2", "user", "b")
    store.append("t1", "s3", "user", "c")  # 触发淘汰 s1
    assert store.get("t1", "s1") == []
    assert len(store.get("t1", "s2")) == 1
    assert len(store.get("t1", "s3")) == 1


def test_session_turn_truncation_still_works():
    """原有 max_turns 截断行为不受 TTL 改动影响。"""
    store = InMemorySessionStore(max_turns=2)
    for i in range(10):
        store.append("t1", "s1", "user", f"m{i}")
    assert len(store.get("t1", "s1")) == 4  # 2 轮 = 4 条


def test_build_session_store_defaults_to_memory():
    """默认后端是 memory（零依赖），带 TTL 配置。"""
    store = build_session_store()
    assert isinstance(store, InMemorySessionStore)
    assert store.ttl_seconds == settings.SESSION_TTL_SECONDS


def test_build_session_store_rejects_unknown(monkeypatch):
    monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", "bogus")
    with pytest.raises(ValueError, match="SESSION_STORE_BACKEND"):
        build_session_store()


def test_build_agent_uses_factory_session_store():
    """build_agent 走工厂（带 TTL），而不是直接 new 一个无 TTL 的。"""
    agent = build_agent()
    assert isinstance(agent.sessions, InMemorySessionStore)
    assert agent.sessions.ttl_seconds is not None


def test_redis_backends_delay_import(monkeypatch):
    """redis 包未安装时，选 redis 后端报清晰错误（不影响 memory 档）。"""
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "redis":
            raise ImportError("No module named 'redis'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(RuntimeError, match="pip install redis"):
        RedisSessionStore()
    with pytest.raises(RuntimeError, match="pip install redis"):
        RedisWindowLimiter(max_calls=10, window_seconds=60)


def test_validate_runtime_flags_missing_redis_only_when_selected():
    """选 redis 后端但没装包时报出来；默认 memory 档不受影响。"""
    from app.config import Settings, validate_runtime
    base = dict(TIER="prototype")
    assert not any("redis" in p for p in validate_runtime(Settings(**base)))
    problems = validate_runtime(Settings(**{**base, "SESSION_STORE_BACKEND": "redis"}))
    # 当前环境没装 redis 包（find_spec 为 None）；若 CI 装了则这条不出现，兼容处理
    if __import__("importlib.util", fromlist=["find_spec"]).find_spec("redis") is None:
        assert any("redis" in p for p in problems)
