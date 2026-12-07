"""AstrBot 4.29.4 与 4.30.3 双版本兼容单测（脱网 Mock）。"""

from __future__ import annotations

import logging
import sys
import types

import _astrbot_stub as stub


class _V430ToolManager:
    """模拟 AstrBot 4.30.3 的 ``FunctionToolManager``：已移除 ``get_builtin_tool``。"""

    def get_full_tool_set(self):
        return stub.ToolSet()


class _V429ToolManager:
    """模拟 AstrBot 4.29.4 的 ``FunctionToolManager``：提供 ``get_builtin_tool``。"""

    def __init__(self, tool) -> None:
        self._tool = tool
        self.calls = 0

    def get_builtin_tool(self, name: str):
        self.calls += 1
        assert name == "astr_kb_search"
        return self._tool


class _SimpleContext:
    def __init__(self, manager, *, kb_names: list[str]) -> None:
        self._manager = manager
        self._kb_names = list(kb_names)

    def get_llm_tool_manager(self):
        return self._manager

    def get_config(self, umo=None):
        return {"kb_names": list(self._kb_names)}


def _install_mock_430_kb_module(monkeypatch, tool_cls) -> None:
    """往 ``sys.modules`` 注入最小模拟的 4.30 ``knowledge_base_tools`` 模块树。"""
    core_mod = types.ModuleType("astrbot.core")
    core_mod.__path__ = []
    rt_mod = types.ModuleType("astrbot.core.astr_agent_runtime")
    rt_mod.__path__ = []
    tools_mod = types.ModuleType("astrbot.core.astr_agent_runtime.tools")
    tools_mod.__path__ = []
    kb_mod = types.ModuleType(
        "astrbot.core.astr_agent_runtime.tools.knowledge_base_tools"
    )
    if tool_cls is not None:
        kb_mod.KnowledgeBaseQueryTool = tool_cls

    monkeypatch.setitem(sys.modules, "astrbot.core", core_mod)
    monkeypatch.setitem(sys.modules, "astrbot.core.astr_agent_runtime", rt_mod)
    monkeypatch.setitem(sys.modules, "astrbot.core.astr_agent_runtime.tools", tools_mod)
    monkeypatch.setitem(
        sys.modules,
        "astrbot.core.astr_agent_runtime.tools.knowledge_base_tools",
        kb_mod,
    )


def _messages(records: list[logging.LogRecord], level: int) -> list[str]:
    return [r.getMessage() for r in records if r.levelno == level]


def test_compat_430_resolves_knowledge_base_query_tool_without_get_builtin_tool(
    plugin_module, hook, logs, monkeypatch
):
    """AstrBot 4.30.3 形态：无 ``get_builtin_tool``，从 ``astr_agent_runtime`` 构造并缓存。"""
    created = []

    class _MockKnowledgeBaseQueryTool(stub.FunctionTool):
        def __init__(self) -> None:
            super().__init__(name="astr_kb_search", active=True)
            created.append(self)

    _install_mock_430_kb_module(monkeypatch, _MockKnowledgeBaseQueryTool)

    ctx = _SimpleContext(_V430ToolManager(), kb_names=["kb_430"])
    plugin = plugin_module.KBSearchToolPlugin(ctx, config={})

    req1 = stub.ProviderRequest()
    req2 = stub.ProviderRequest()
    hook(plugin, req1)
    hook(plugin, req2)

    assert len(created) == 1, "4.30 工具实例应只构造一次并缓存复用"
    assert req1.func_tool is not None
    assert req2.func_tool is not None
    assert req1.func_tool.get_tool("astr_kb_search") is created[0]
    assert req2.func_tool.get_tool("astr_kb_search") is created[0]
    assert _messages(logs, logging.WARNING) == []
    assert _messages(logs, logging.ERROR) == []


def test_compat_430_prefers_runtime_tool_over_legacy_get_builtin_tool(
    plugin_module, hook, logs, monkeypatch
):
    """当 4.30 模块与旧 ``get_builtin_tool`` 同时存在时，优先使用 4.30 路径。"""
    v430_tool = stub.FunctionTool("astr_kb_search")
    v429_tool = stub.FunctionTool("astr_kb_search")
    legacy_mgr = _V429ToolManager(v429_tool)

    _install_mock_430_kb_module(monkeypatch, lambda: v430_tool)

    ctx = _SimpleContext(legacy_mgr, kb_names=["kb_both"])
    plugin = plugin_module.KBSearchToolPlugin(ctx, config={})
    req = stub.ProviderRequest()
    hook(plugin, req)

    assert req.func_tool is not None
    assert req.func_tool.get_tool("astr_kb_search") is v430_tool
    assert legacy_mgr.calls == 0, "命中 4.30 模块时不应再调用旧 get_builtin_tool"
    assert _messages(logs, logging.ERROR) == []


def test_compat_429_falls_back_smoothly_to_get_builtin_tool(plugin_module, hook, logs):
    """AstrBot 4.29.4 形态：无 4.30 模块时静默回退 ``get_builtin_tool`` 且不污染 sys.modules。"""
    v429_tool = stub.FunctionTool("astr_kb_search")
    mgr = _V429ToolManager(v429_tool)
    ctx = _SimpleContext(mgr, kb_names=["kb_429"])
    plugin = plugin_module.KBSearchToolPlugin(ctx, config={})

    req = stub.ProviderRequest()
    hook(plugin, req)

    assert req.func_tool is not None
    assert req.func_tool.get_tool("astr_kb_search") is v429_tool
    assert mgr.calls == 1
    assert "astrbot.core" not in sys.modules
    assert _messages(logs, logging.WARNING) == []
    assert _messages(logs, logging.ERROR) == []


def test_compat_430_constructor_error_logs_once_and_self_heals(
    plugin_module, hook, logs, monkeypatch
):
    """4.30 工具构造抛异常且无旧注册表时：一次性 ERROR，恢复后自动自愈。"""
    state = {"broken": True}
    good_tool = stub.FunctionTool("astr_kb_search")

    def _factory():
        if state["broken"]:
            raise RuntimeError("kb tool init boom")
        return good_tool

    _install_mock_430_kb_module(monkeypatch, _factory)

    ctx = _SimpleContext(_V430ToolManager(), kb_names=["kb_430"])
    plugin = plugin_module.KBSearchToolPlugin(ctx, config={})

    for _ in range(2):
        req = stub.ProviderRequest()
        hook(plugin, req)
        assert req.func_tool is None

    errors = _messages(logs, logging.ERROR)
    assert len(errors) == 1
    assert "kb tool init boom" in errors[0]

    # 故障恢复 → 下一请求自动注入
    state["broken"] = False
    req_ok = stub.ProviderRequest()
    hook(plugin, req_ok)
    assert req_ok.func_tool is not None
    assert req_ok.func_tool.get_tool("astr_kb_search") is good_tool


def test_compat_430_missing_class_and_no_legacy_getter_warns_once(
    plugin_module, hook, logs, monkeypatch
):
    """4.30 模块缺工具类且无 ``get_builtin_tool``：一次性 WARNING，不抛异常、不刷屏。"""
    _install_mock_430_kb_module(monkeypatch, None)

    ctx = _SimpleContext(_V430ToolManager(), kb_names=["kb_430"])
    plugin = plugin_module.KBSearchToolPlugin(ctx, config={})

    for _ in range(2):
        req = stub.ProviderRequest()
        hook(plugin, req)
        assert req.func_tool is None

    warnings = _messages(logs, logging.WARNING)
    assert len(warnings) == 1
    assert _messages(logs, logging.ERROR) == []
