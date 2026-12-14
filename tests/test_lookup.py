from __future__ import annotations

from pathlib import Path

import httpx

from whale2.memory.workspace import MemoryWorkspace
from whale2.tools.lookup import LookupService


def _service(workspace: MemoryWorkspace, handler, **kwargs) -> LookupService:
    return LookupService(
        workspace,
        None,
        web_enabled=True,
        http_transport=httpx.MockTransport(handler),
        **kwargs,
    )


async def test_baidu_baike_fallback_hit_and_writes_jargon(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        host = request.url.host
        if host == "zh.wikipedia.org":
            return httpx.Response(404)
        if host == "zh.moegirl.org.cn":
            return httpx.Response(404)
        if host == "baike.baidu.com":
            return httpx.Response(
                200,
                text=(
                    '<html><head><meta name="description" '
                    'content="赛博梗：群友口癖，意思是 \'笑死我了\' 的谐音梗。" />'
                    "</head></html>"
                ),
            )
        return httpx.Response(404)

    workspace = MemoryWorkspace(tmp_path)
    service = _service(workspace, handler)
    result = await service.lookup("赛博梗")

    assert result.found is True
    assert result.source == "web"
    assert "笑死我了" in result.summary
    assert "赛博梗" in workspace.load_jargon()
    assert any("baike.baidu.com" in url for url in calls)


async def test_baidu_generic_description_is_filtered_and_not_written(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "baike.baidu.com":
            return httpx.Response(
                200,
                text=(
                    '<html><head><meta name="description" '
                    'content="百度百科是一部内容开放、自由的网络百科全书，旨在创造一个涵盖所有领域知识的中文信息收集平台。" />'
                    "</head></html>"
                ),
            )
        return httpx.Response(404)

    workspace = MemoryWorkspace(tmp_path)
    service = _service(workspace, handler)
    result = await service.lookup("完全生僻词")

    assert result.found is False
    assert result.source == "none"
    assert "完全生僻词" not in workspace.load_jargon()


async def test_all_sources_fail_negative_cache_skips_second_lookup(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    workspace = MemoryWorkspace(tmp_path)
    service = _service(workspace, handler, negative_ttl_seconds=3600.0)

    first = await service.lookup("三源全失败词")
    assert first.found is False
    assert calls == 3

    second = await service.lookup("三源全失败词")
    assert second.found is False
    assert calls == 3  # 第二次 0 次 HTTP
    assert "最近查过" in second.summary


async def test_negative_cache_expires_after_ttl(tmp_path: Path) -> None:
    calls = 0
    now = [100.0]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    workspace = MemoryWorkspace(tmp_path)
    service = _service(
        workspace,
        handler,
        negative_ttl_seconds=10.0,
        clock=lambda: now[0],
    )

    assert (await service.lookup("会过期的词")).found is False
    assert calls == 3
    now[0] = 111.0
    assert (await service.lookup("会过期的词")).found is False
    assert calls == 6  # TTL 过期后重新尝试三源


async def test_lookup_searches_daily_logs_for_cross_day_recall(tmp_path: Path) -> None:
    workspace = MemoryWorkspace(tmp_path)
    workspace.daily_dir.mkdir(parents=True, exist_ok=True)
    (workspace.daily_dir / "2026-12-01.md").write_text(
        "# 群聊大事记 · 2026-12-01\n\n- 阿明 手搓了输入法增强脚本，被大家封为手搓仙人\n",
        encoding="utf-8",
    )
    service = LookupService(workspace, l0_store=None, web_enabled=False)
    res = await service.lookup("手搓仙人", prefer_history=True)
    assert res.found is True
    assert res.source == "daily_log"
    assert "[2026-12-01]" in res.summary
    assert "阿明" in res.summary


async def test_lookup_web_not_hijacked_by_l0_chatter(tmp_path: Path) -> None:
    from whale2.legacy_db import ChatMessage
    from whale2.memory.store import L0Store

    def handler(request: httpx.Request) -> httpx.Response:
        if "zh.wikipedia.org" in str(request.url):
            return httpx.Response(200, json={"extract": "《空洞骑士：丝之歌》是动作冒险游戏。"})
        return httpx.Response(404)

    workspace = MemoryWorkspace(tmp_path)
    l0 = L0Store(":memory:")
    l0.append_many([ChatMessage("m1", 1000, "u1", "阿哲", "丝之歌今天出了吗", False)])
    try:
        service = LookupService(
            workspace,
            l0,
            web_enabled=True,
            http_transport=httpx.MockTransport(handler),
        )
        # prefer_history=False 时不能被 L0 普通闲聊截胡，应直接走联网查询
        res = await service.lookup("丝之歌", prefer_history=False)
        assert res.found is True
        assert res.source == "web"
        assert "动作冒险游戏" in res.summary
    finally:
        l0.close()


async def test_lookup_filters_junk_queries_fallback_head_term_and_skips_generic_bio(
    tmp_path: Path,
) -> None:
    from whale2.memory.store import L0Store

    ws = MemoryWorkspace(tmp_path)
    l0 = L0Store(":memory:")
    service = LookupService(ws, l0, web_enabled=True)
    queried: list[str] = []

    async def _fake_web(term: str) -> str | None:
        queried.append(term)
        if term == "极限竞速地平线5":
            return "《极限竞速：地平线5》是开放世界赛车游戏。"
        if term == "某演员":
            return "某演员是日本演员、模特、歌手、声优。"
        return None

    service._free_web_summary = _fake_web  # type: ignore[method-assign]
    try:
        # 1. 激活码/网址直接拦截，不发网络请求也不污染负缓存
        junk = await service.lookup("NKRXX-HBVDR-NZEC7-8Q4NN-KC94Z", prefer_history=False)
        assert junk.found is False and junk.source == "none"
        url_junk = await service.lookup("https://example.com/abc", prefer_history=False)
        assert url_junk.found is False and queried == []

        # 2. 多词长短语自动回退核心词条命中外部百科，且工具/游戏类正常写入 JARGON.md
        multi = await service.lookup("极限竞速 地平线5 口碑 玩法评价", prefer_history=False)
        assert multi.found is True and multi.source == "web"
        assert "赛车游戏" in multi.summary
        assert "极限竞速地平线5" in ws.load_jargon()

        # 3. 通用百科人物传记当轮可参考，但不写入群黑话词典 JARGON.md
        bio = await service.lookup("某演员", prefer_history=False)
        assert bio.found is True and bio.source == "web"
        assert "某演员" not in ws.load_jargon()
    finally:
        l0.close()
