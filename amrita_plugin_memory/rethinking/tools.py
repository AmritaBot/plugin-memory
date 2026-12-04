"""潜意识工具处理器。

所有 subconscious_* 通过 bound_to 注册到隔离的 Subconscious 工具管理器，
不污染全局 ToolsManager；knowledge_suggest 面向对话 LLM，注册到全局管理器。
"""

import asyncio
import base64
import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, cast

from amrita.platform import registry
from amrita.platform.dto import PRIVATE, Scope
from amrita.utils.send import resolve_sender
from amrita_core import ToolContext, on_tools
from amrita_core.libchat import call_completion, get_last_response
from amrita_core.types import CONTENT_LIST_TYPE, Message
from chromadb import GetResult
from chromadb.api.types import Include
from jinja2 import Template
from nonebot import logger

from ..keys import parse_target_user, resolve_user_uni_id
from ..permissions import (
    can_read_knowledge,
    can_read_profile,
    get_event_from_tool_ctx,
)
from ..profile_store import PROFILE_PATH, read_profile
from ..vector import AsyncUserMemory, MemoryMetadata, get_db_conn
from . import _state
from .consts import DEFAULT_SEND_PROMPT, ensure_prompt_file, load_character_prompt
from .schedule import resolve_timezone
from .schemas import (
    DELETE_MEMORY_SCHEMA,
    DUPLICATE_HELPER_SCHEMA,
    GET_CONTEXT_SCHEMA,
    GET_MEMORY_STATS_SCHEMA,
    GET_PROFILE_SCHEMA,
    ITER_STOP_SCHEMA,
    KNOWLEDGE_CREATE_SCHEMA,
    KNOWLEDGE_DELETE_SCHEMA,
    KNOWLEDGE_LIST_SCHEMA,
    KNOWLEDGE_READ_SCHEMA,
    KNOWLEDGE_SEARCH_SCHEMA,
    KNOWLEDGE_SUGGEST_SCHEMA,
    KNOWLEDGE_UPDATE_SCHEMA,
    LIST_MEMORY_SCHEMA,
    READ_CHAT_CONTEXT_SCHEMA,
    READ_MEMORY_SCHEMA,
    READ_PROFILE_SCHEMA,
    READ_SESSIONS_SCHEMA,
    READ_SUGGESTIONS_SCHEMA,
    SEND_TO_USER_SCHEMA,
    UPDATE_MEMORY_SCHEMA,
    UPDATE_PROFILE_SCHEMA,
    WRITE_MEMORY_SCHEMA,
)

try:  # chromadb 自带 numpy；缺了只是少一层预筛，不影响主流程
    import numpy as _np
except ImportError:
    _np = None

# duplicate_helper 单次返回的记忆条数默认值 / 上限
_DUPLICATE_DEFAULT_LIMIT = 40
_DUPLICATE_MAX_LIMIT = 200

# get_context 里向量库操作的超时上限（秒），超时只标 stale 不阻塞循环
_CONTEXT_DB_TIMEOUT = 8.0

_SUBCONSCIOUS_TOOLS = _state.get_tools_manager()


def _make_operator() -> AsyncUserMemory:
    return AsyncUserMemory(get_db_conn())


def _get_partition_id() -> str:
    uid = _state.get_target_user_id()
    if not uid:
        raise RuntimeError("target_user_id not configured")
    return resolve_user_uni_id(uid)


def _tools_err(message: str) -> str:
    return json.dumps(
        {"status": "error", "message": message}, ensure_ascii=False, indent=2
    )


def _tools_ok(**extra: Any) -> str:
    return json.dumps({"status": "success", **extra}, ensure_ascii=False, indent=2)


@on_tools(READ_MEMORY_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_read_memory(data: dict[str, Any]) -> str:
    ope = _make_operator()
    await ope.init()
    pid = _get_partition_id()
    try:
        top_k = int(data.get("top_k", 5))
        importance_raw = data.get("importance")
        if importance_raw is not None and importance_raw not in (
            "low",
            "medium",
            "high",
        ):
            importance_raw = None
        result = await ope.query_notes(
            pid,
            str(data["query"]),
            top_k=top_k,
            importance=(importance_raw if importance_raw is not None else None),
            mode=data.get("mode"),
            vector_weight=data.get("vector_weight"),
        )
        return json.dumps(result, ensure_ascii=False, indent=2, default=str)
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"subconscious_read_memory error: {e}"
        )
        return _tools_err(str(e))


@on_tools(WRITE_MEMORY_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_write_memory(data: dict[str, Any]) -> str:
    ope = _make_operator()
    await ope.init()
    pid = _get_partition_id()
    try:
        if data["importance"] not in ("low", "medium", "high"):
            return _tools_err(f"Excepted importance value, got {data['importance']}")
        meta = MemoryMetadata(
            importance=data["importance"], tags=str(data["tags"]), scope="user"
        )
        await ope.add_note(pid, str(data["content"]), metadata=meta)
        return _tools_ok(id=meta.memory_id)
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"subconscious_write_memory error: {e}"
        )
        return _tools_err(str(e))


@on_tools(UPDATE_MEMORY_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_update_memory(data: dict[str, Any]) -> str:
    ope = _make_operator()
    await ope.init()
    pid = _get_partition_id()
    try:
        result = await ope.get_all_notes(pid, include=["metadatas", "documents"])
        mem_id = str(data["id"])
        if not result or not result.get("ids"):
            return _tools_err("未找到任何记忆")
        ids: list[str] = result["ids"]
        try:
            idx = ids.index(mem_id)
        except ValueError:
            return _tools_err(f"未找到ID为 {mem_id} 的记忆")
        metadatas: Sequence[Mapping[str, Any]] = result.get("metadatas") or [
            {} for _ in ids
        ]
        documents: list[str] = result.get("documents") or ["" for _ in ids]
        existing_doc = documents[idx] if idx < len(documents) else ""
        existing_meta = metadatas[idx] if idx < len(metadatas) else {}
        new_content = str(data.get("content", existing_doc))
        new_tags = str(data.get("tags", existing_meta.get("tags", "")))
        new_importance = str(
            data.get("importance", existing_meta.get("importance", "medium"))
        )
        if new_importance not in ("low", "medium", "high"):
            new_importance = "medium"
        created_at_str = str(existing_meta.get("created_at", ""))
        try:
            created_at = datetime.fromisoformat(created_at_str)
        except ValueError:
            created_at = datetime.now(timezone.utc)
        meta = MemoryMetadata(
            memory_id=mem_id,
            importance=new_importance,
            tags=new_tags,
            scope="user",
            created_at=created_at,
        )
        await ope.update_note(pid, new_content, metadata=meta)
        return _tools_ok(message="记忆更新成功", id=mem_id)
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"subconscious_update_memory error: {e}"
        )
        return _tools_err(str(e))


@on_tools(DELETE_MEMORY_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_delete_memory(data: dict[str, Any]) -> str:
    ope = _make_operator()
    await ope.init()
    pid = _get_partition_id()
    try:
        result = await ope.get_all_notes(pid, include=["metadatas"])
        mem_id = str(data["id"])
        if not result or not result.get("ids"):
            return _tools_err("未找到任何记忆")
        ids: list[str] = result["ids"]
        if mem_id not in ids:
            return _tools_err(f"未找到ID为 {mem_id} 的记忆")
        await ope.delete_note(pid, mem_id)
        return _tools_ok(message="记忆删除成功", id=mem_id)
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"subconscious_delete_memory error: {e}"
        )
        return _tools_err(str(e))


@on_tools(LIST_MEMORY_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_list_memory(data: dict[str, Any]) -> str:
    ope = _make_operator()
    await ope.init()
    pid = _get_partition_id()
    try:
        limit = int(data.get("limit", 10))
        result: GetResult = await ope.get_all_notes(
            pid, include=["metadatas", "documents"]
        )
        if not result or not result.get("ids"):
            return _tools_ok(memories=[], total=0)
        ids: list[str] = result["ids"]
        documents: list[str] = result.get("documents") or ["" for _ in ids]
        metadatas: Sequence[Mapping[str, Any]] = result.get("metadatas") or [
            {} for _ in ids
        ]
        memories: list[dict[str, Any]] = []
        for i, doc_id in enumerate(ids):
            if i >= limit:
                break
            meta = metadatas[i] if i < len(metadatas) else {}
            doc = documents[i] if i < len(documents) else ""
            memories.append(
                {
                    "id": doc_id,
                    "tags": meta.get("tags", ""),
                    "importance": meta.get("importance", "medium"),
                    "content_preview": doc[:80] + "..." if len(doc) > 80 else doc,
                }
            )
        return _tools_ok(memories=memories, total=len(ids))
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"subconscious_list_memory error: {e}"
        )
        return _tools_err(str(e))


@on_tools(ITER_STOP_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_iter_stop(data: dict[str, Any]) -> str:
    summary = str(data.get("summary", ""))
    if not _state.is_context_fetched():
        # 没取环境就收工：周期算无效，不写摘要。惩罚保持不清零，
        # 下一次调度仍带着这轮攒的量，避免"空转一轮还被当成完成"
        logger.warning("[Subconscious] iter_stop without get_context, cycle invalid")
        _state.mark_cycle_invalid()
        return _tools_err(
            "本轮未调用 subconscious_get_context，周期无效。"
            "请先取当前环境再决定是否整理记忆"
        )
    _state.set_last_iter_summary(summary)
    logger.info(f"[Subconscious] iter_stop: summary={summary[:80]}")
    return json.dumps(
        {"status": "acknowledged", "message": "推理循环已确认结束"}, ensure_ascii=False
    )


@on_tools(SEND_TO_USER_SCHEMA, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_send_to_user(data: dict[str, Any]) -> str:
    runner = _state.get_runner()
    if runner is None or not runner._config.allow_send_to_user:
        return _tools_err("allow_send_to_user 未启用")
    intent = str(data.get("intent", ""))
    if not intent:
        return _tools_err("intent 不能为空")
    memory_context = str(data.get("memory_context", ""))
    try:
        content = await _generate_send_content(intent, memory_context)
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"[Subconscious] Generate send content failed: {e}"
        )
        return _tools_err(str(e))
    # 持久化：保证消息在多次对话中连贯
    ts = datetime.now(timezone.utc).isoformat()
    pending = _state.get_pending()
    pending.append({"content": content, "timestamp": ts})
    await runner._save_state()
    try:
        await _send_private_text(runner._config.target_user_id, content)
        logger.info(f"[Subconscious] Message sent: {content[:80]}")
        return _tools_ok(status="sent", content=content, timestamp=ts)
    except Exception as e:
        logger.warning(f"[Subconscious] Send failed (queued): {e}")
        return _tools_ok(status="queued", content=content, timestamp=ts)


async def _send_private_text(target_user_id: str, content: str) -> None:
    """按平台优先顺序尝试可用 Bot 的 Sender，单路失败时继续回退。"""
    from nonebot import get_bots

    platform, raw_uid = parse_target_user(target_user_id)
    if not raw_uid:
        raise ValueError("target_user_id 未配置")
    scope = Scope(platform=platform, kind=PRIVATE, id=raw_uid)
    bots = list(get_bots().values())
    if not bots:
        raise RuntimeError("没有可用的 Bot 连接")
    matched = [
        b
        for b in bots
        if (port := registry.resolve_bot(b)) is not None and port.name == platform
    ]
    last_err: Exception | None = None
    for bot in (*matched, *(b for b in bots if b not in matched)):
        sender = resolve_sender(bot, scope)
        if sender is None:
            continue
        try:
            await sender.send_text(content)
            return
        except Exception as e:
            last_err = e
            logger.warning(
                f"[Subconscious] 通过 Bot {bot.self_id} 发送失败，尝试回退: {e}"
            )
    if last_err is not None:
        raise RuntimeError(f"向 {scope} 发送消息失败: {last_err}") from last_err
    raise RuntimeError(f"当前没有可向 {scope} 发送消息的平台端口")


@on_tools(READ_CHAT_CONTEXT_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_read_chat_context(data: dict[str, Any]) -> str:
    uid_str = _state.get_target_user_id()
    if not uid_str:
        return _tools_err("target_user_id not configured")
    try:
        uni_id = resolve_user_uni_id(uid_str)
    except ValueError as e:
        return _tools_err(str(e))
    limit = int(data.get("limit", 10))
    try:
        from nonebot_plugin_amrita.memory import CachedUserDataRepository

        repo = CachedUserDataRepository()
        mem = await repo.get_memory(uni_id)
        messages = mem.memory_json.messages
        recent = messages[-limit:] if len(messages) > limit else messages
        return json.dumps(
            {
                "total_messages": len(messages),
                "recent": [m.model_dump(mode="json") for m in recent],
            },
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"subconscious_read_chat_context error: {e}"
        )
        return _tools_err(str(e))


async def _generate_send_content(intent: str, memory_context: str) -> str:
    runner = _state.get_runner()
    if runner is None:
        raise RuntimeError("Runner not initialized")
    prompt_path = (runner._prompt_dir / runner._config.prompt_send_file).resolve()
    ensure_prompt_file(prompt_path, DEFAULT_SEND_PROMPT)
    character_prompt = await load_character_prompt()
    template: Template = Template(prompt_path.read_text(encoding="utf-8"))
    system_content: str = await asyncio.to_thread(
        template.render,
        intent=intent,
        memory_context=memory_context,
        current_time=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        character_prompt=character_prompt,
    )
    preset = await _state.get_preset()
    messages: CONTENT_LIST_TYPE = [
        Message(role="system", content=system_content),
        Message(
            role="user",
            content=f"请说一句自然的问候/关心/分享的话。意图：{intent}。"
            + (f" 相关记忆：{memory_context}" if memory_context else ""),
        ),
    ]
    response = await get_last_response(call_completion(messages, preset=preset))
    return response.content.strip()


def _cluster_candidates(
    ids: Sequence[str], embeddings: Sequence[Any], threshold: float
) -> list[list[str]]:
    """按余弦相似度把候选记忆聚成重复簇；向量不可用时返回空。"""
    if _np is None or len(ids) < 2 or len(embeddings) != len(ids):
        return []
    try:
        matrix = _np.asarray(embeddings, dtype=_np.float32)
        if matrix.ndim != 2 or matrix.shape[0] != len(ids):
            return []
        norms = _np.linalg.norm(matrix, axis=1, keepdims=True)
        matrix = matrix / _np.where(norms == 0, 1.0, norms)
        similar = (matrix @ matrix.T) >= threshold
        parent = list(range(len(ids)))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                if not similar[i, j]:
                    continue
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri

        groups: dict[int, list[str]] = {}
        for i, doc_id in enumerate(ids):
            groups.setdefault(find(i), []).append(doc_id)
        return [g for g in groups.values() if len(g) > 1]
    except Exception as e:
        logger.debug(f"[Subconscious] Candidate clustering failed: {e}")
        return []


_DUPLICATE_SORT_KEYS = ("created_at", "importance", "length")


def _make_duplicate_cursor(sort_by: str, key: Any, doc_id: str) -> str:
    """把 (排序方式, 排序键, id) 编成不透明游标。"""
    raw = json.dumps([sort_by, key, doc_id], ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _parse_duplicate_cursor(cursor: str, sort_by: str) -> tuple[Any, str] | None:
    """解析游标；排序方式变了或格式不对就返回 None（当作从头开始）。"""
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        parsed = json.loads(raw)
    except Exception:
        return None
    if not isinstance(parsed, list) or len(parsed) != 3:
        return None
    c_sort, key, doc_id = parsed
    if c_sort != sort_by or not isinstance(doc_id, str) or not doc_id:
        return None
    if sort_by == "created_at" and not isinstance(key, str):
        return None
    if sort_by in ("importance", "length") and not isinstance(key, int):
        return None
    return key, doc_id


@on_tools(DUPLICATE_HELPER_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_duplicate_helper(data: dict[str, Any]) -> str:
    """返回指定范围内的记忆分片 + LLM 合并指导 prompt。

    Python 侧只做过滤、排序、分片，并用已存向量预筛近邻候选簇；
    "哪些是重复的"仍交给 LLM 判断。
    """
    ope = _make_operator()
    await ope.init()
    pid = _get_partition_id()
    try:
        sort_by = str(data.get("sort_by", "created_at"))
        if sort_by not in _DUPLICATE_SORT_KEYS:
            sort_by = "created_at"
        # 正文只在按长度排序时全量取，其余情况只取当前分片的正文
        include: Include = ["metadatas", "embeddings"]
        if sort_by == "length":
            include.append("documents")
        result = await ope.get_all_notes(pid, include=include)
        if not result or not result.get("ids"):
            return _tools_ok(
                total=0,
                returned=0,
                instruction="记忆库为空，无需整理。",
                memories=[],
            )
        ids: list[str] = result["ids"]
        documents = result.get("documents")
        metadatas: Sequence[Mapping[str, Any]] = result.get("metadatas") or [
            {} for _ in ids
        ]
        raw_embeddings = result.get("embeddings")
        embeddings: Sequence[Any] = (
            [] if raw_embeddings is None else cast(Sequence[Any], raw_embeddings)
        )

        tag_filter = data.get("tag")
        imp_filter = data.get("importance")
        importance_order = {"high": 0, "medium": 1, "low": 2}
        items: list[dict[str, Any]] = []
        for i, doc_id in enumerate(ids):
            meta = metadatas[i] if i < len(metadatas) else {}
            if tag_filter and str(meta.get("tags", "")) != tag_filter:
                continue
            if imp_filter and str(meta.get("importance", "")) != imp_filter:
                continue
            doc = documents[i] if documents and i < len(documents) else ""
            item: dict[str, Any] = {
                "id": str(doc_id),
                "content": doc,
                "tags": meta.get("tags", ""),
                "importance": meta.get("importance", "medium"),
                "created_at": str(meta.get("created_at", "")),
                "length": len(doc),
                "embedding": embeddings[i] if i < len(embeddings) else None,
            }
            if sort_by == "importance":
                item["_key"] = importance_order.get(str(item["importance"]), 1)
            elif sort_by == "length":
                item["_key"] = -int(item["length"])
            else:
                item["_key"] = str(item["created_at"])
            items.append(item)

        # 排序键后面缀 id，保证全序稳定，游标才能不重不漏
        items.sort(key=lambda x: (x["_key"], x["id"]))

        total = len(items)
        limit = int(data.get("limit") or _DUPLICATE_DEFAULT_LIMIT)
        limit = max(1, min(limit, _DUPLICATE_MAX_LIMIT))
        # 游标指向上片最后一条，前几片被删改也不会让后面的记忆前移漏看
        passed = 0
        cursor = str(data.get("cursor") or "")
        if cursor:
            parsed = _parse_duplicate_cursor(cursor, sort_by)
            if parsed is not None:
                while (
                    passed < total
                    and (items[passed]["_key"], items[passed]["id"]) <= parsed
                ):
                    passed += 1
        shard = items[passed : passed + limit]
        if not shard:
            return _tools_ok(
                total=total,
                returned=0,
                has_more=False,
                instruction="本范围内没有更多可检查的记忆。",
                memories=[],
            )

        threshold = float(data.get("similarity_threshold") or 0.85)
        # 跨分片聚类：相似记忆可能落在不同分片，只看当前分片会漏判
        all_groups = _cluster_candidates(
            [it["id"] for it in items],
            [it["embedding"] for it in items],
            threshold,
        )
        shard_ids = {it["id"] for it in shard}
        cluster_ids = [group for group in all_groups if shard_ids.intersection(group)]

        has_more = passed + len(shard) < total
        next_cursor = ""
        if has_more:
            last = shard[-1]
            next_cursor = _make_duplicate_cursor(sort_by, last["_key"], last["id"])

        # 补齐当前分片的正文（前面为省内存没有全量取）
        if sort_by != "length":
            shard_docs = await ope.get_all_notes(
                pid, include=["documents"], ids=[it["id"] for it in shard]
            )
            doc_map = {
                str(k): v
                for k, v in zip(
                    shard_docs.get("ids") or [], shard_docs.get("documents") or []
                )
            }
            for it in shard:
                doc = doc_map.get(it["id"]) or ""
                it["content"] = doc
                it["length"] = len(doc)

        for it in items:
            it.pop("embedding", None)
            it.pop("_key", None)

        tag_hint = f" tag='{tag_filter}'" if tag_filter else ""
        imp_hint = f" importance={imp_filter}" if imp_filter else ""
        instruction = (
            f"以下是{tag_hint}{imp_hint}记忆的第 {passed + 1}~{passed + len(shard)} 条"
            f"（共 {total} 条）。请逐条阅读，识别内容重复或高度相似的条目。\n\n"
            f"对于每组重复条目：\n"
            f"1. 用 subconscious_update_memory 将最重要的那一条更新为合并后的精炼内容\n"
            f"2. 用 subconscious_delete_memory 删除其余冗余条目\n\n"
            f"注意事项：\n"
            f"- 仅合并真正重复/高度相似的条目，不要合并不同主题的记忆\n"
            f"- 合并时保留更丰富的细节，去除重复表述\n"
            f"- 完成后调用 subconscious_get_memory_stats 验证总量是否下降"
        )
        payload: dict[str, Any] = {
            "total": total,
            "returned": len(shard),
            "passed": passed,
            "has_more": has_more,
            "instruction": instruction,
            "memories": shard,
        }
        if next_cursor:
            payload["next_cursor"] = next_cursor
        if cluster_ids:
            payload["candidate_duplicate_groups"] = cluster_ids
            payload["instruction"] += (
                f"\n\n已用向量预筛出 {len(cluster_ids)} 组高相似候选簇"
                f"（similarity >= {threshold}），见 candidate_duplicate_groups，"
                f"优先在这些簇内裁决是否合并。"
            )
        if has_more:
            payload["instruction"] += (
                "\n\n本片已结束，如需检查后续记忆，"
                "把 next_cursor 原样传回 cursor 再调一次。"
            )
        return _tools_ok(**payload)
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"subconscious_duplicate_helper error: {e}"
        )
        return _tools_err(str(e))


@on_tools(GET_CONTEXT_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_get_context(data: dict[str, Any]) -> str:
    """聚合本轮运行环境；单项失败只标 stale，不中断。"""
    stale: list[str] = []
    runner = _state.get_runner()
    cfg = runner._config if runner is not None else None

    tz_cfg = getattr(cfg, "idle_timezone", "Asia/Shanghai") if cfg else "Asia/Shanghai"
    # 与调度侧共用同一份解析，避免规划窗口与回报钟点分处两个时区
    tz, tz_name, tz_fell_back = resolve_timezone(tz_cfg)
    if tz_fell_back:
        stale.append("timezone")

    now = datetime.now(timezone.utc)
    local = now.astimezone(tz)

    last_at = _state.get_last_run_at()
    if last_at > 0:
        gap_minutes = int((now.timestamp() - last_at) // 60)
        last_run_iso = datetime.fromtimestamp(last_at, tz).isoformat()
    else:
        gap_minutes = None
        last_run_iso = None

    suggested = _state.get_knowledge_suggestions()

    total = None
    low_count = None
    threshold = None
    memory_hint = ""
    try:
        ope = _make_operator()
        await asyncio.wait_for(ope.init(), timeout=_CONTEXT_DB_TIMEOUT)
        pid = _get_partition_id()
        total = await asyncio.wait_for(
            ope.count_user_notes(pid), timeout=_CONTEXT_DB_TIMEOUT
        )
        threshold = getattr(cfg, "memory_warn_threshold", 100) if cfg else 100
        if total > threshold:
            result = await asyncio.wait_for(
                ope.get_all_notes(pid, include=["metadatas"]),
                timeout=_CONTEXT_DB_TIMEOUT,
            )
            low_count = sum(
                1
                for m in (result.get("metadatas") or [])
                if isinstance(m, dict) and m.get("importance") == "low"
            )
            memory_hint = (
                f"记忆库已有 {total} 条（低重要性 {low_count} 条），"
                "建议本轮优先用 subconscious_duplicate_helper 整理合并。"
            )
    except Exception as e:
        logger.warning(f"[Subconscious] get_context memory stats failed: {e}")
        stale.append("memory_stats")

    plan_info = None
    try:
        if runner is not None and getattr(runner, "_planner", None) is not None:
            plan_info = runner._planner.last_plan_dict()
    except Exception:
        stale.append("idle_plan")

    _state.mark_context_fetched()
    return json.dumps(
        {
            "status": "success",
            "now": local.strftime("%Y-%m-%d %H:%M:%S"),
            "timezone": tz_name,
            "timezone_fallback": tz_fell_back,
            "weekday": local.strftime("%A"),
            "last_run_at": last_run_iso,
            "minutes_since_last_run": gap_minutes,
            "last_run_summary": _state.get_last_iter_summary() or None,
            "pending_knowledge_suggestions": {
                "count": len(suggested),
                "ids": [s.get("kid") or s.get("title") or "?" for s in suggested][:20],
            },
            "memory_total": total,
            "memory_low_importance": low_count,
            "memory_warn_threshold": threshold,
            "memory_hint": memory_hint,
            "idle_plan": plan_info,
            "stale": stale,
        },
        ensure_ascii=False,
    )


@on_tools(GET_MEMORY_STATS_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_get_memory_stats(data: dict[str, Any]) -> str:
    """返回记忆库统计概览。"""
    ope = _make_operator()
    await ope.init()
    pid = _get_partition_id()
    try:
        result = await ope.get_all_notes(pid, include=["metadatas", "documents"])
        if not result or not result.get("ids"):
            return _tools_ok(
                total=0,
                by_importance={},
                by_tag={},
                oldest_created=None,
                newest_created=None,
                avg_length=0,
            )
        ids: list[str] = result["ids"]
        documents: list[str] = result.get("documents") or ["" for _ in ids]
        metadatas: Sequence[Mapping[str, Any]] = result.get("metadatas") or [
            {} for _ in ids
        ]

        by_importance: dict[str, int] = {}
        by_tag: dict[str, int] = {}
        total_length = 0
        oldest: str | None = None
        newest: str | None = None

        for i in range(len(ids)):
            meta = metadatas[i] if i < len(metadatas) else {}
            doc = documents[i] if i < len(documents) else ""
            imp = str(meta.get("importance", "medium"))
            tag = str(meta.get("tags", ""))
            by_importance[imp] = by_importance.get(imp, 0) + 1
            if tag:
                by_tag[tag] = by_tag.get(tag, 0) + 1
            total_length += len(doc)
            created_at = str(meta.get("created_at", ""))
            if created_at:
                if oldest is None or created_at < oldest:
                    oldest = created_at
                if newest is None or created_at > newest:
                    newest = created_at

        return _tools_ok(
            total=len(ids),
            by_importance=by_importance,
            by_tag=by_tag,
            oldest_created=oldest,
            newest_created=newest,
            avg_length=total_length // len(ids) if ids else 0,
        )
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"subconscious_get_memory_stats error: {e}"
        )
        return _tools_err(str(e))


def _get_kb_manager():
    """获取 KnowledgeBaseManager 实例，未初始化或已禁用则报错。"""
    runner = _state.get_runner()
    if runner is None:
        raise RuntimeError("SubconsciousRunner not initialized")
    if (
        not runner._config.enabled
        or not runner._config.enable_knowledge
        or runner._kb_manager is None
    ):
        raise RuntimeError(
            "全局知识库未启用（enabled=false 或 enable_knowledge=false）"
        )
    return runner._kb_manager


@on_tools(KNOWLEDGE_LIST_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_knowledge_list(data: dict[str, Any]) -> str:
    try:
        kb = _get_kb_manager()
        items = await kb.list_all()
        return json.dumps(
            {"status": "success", "items": items, "total": len(items)},
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"knowledge_list error: {e}"
        )
        return _tools_err(str(e))


@on_tools(KNOWLEDGE_READ_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_knowledge_read(data: dict[str, Any]) -> str:
    try:
        kb = _get_kb_manager()
        result = await kb.read(
            str(data["kid"]),
            start_line=data.get("start_line"),
            end_line=data.get("end_line"),
        )
        if "error" in result:
            return _tools_err(str(result["error"]))
        return json.dumps({"status": "success", **result}, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"knowledge_read error: {e}"
        )
        return _tools_err(str(e))


@on_tools(KNOWLEDGE_CREATE_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_knowledge_create(data: dict[str, Any]) -> str:
    try:
        kb = _get_kb_manager()
        body = str(data["body"])
        if len(body) > 10000:
            return _tools_err(f"Body too long ({len(body)} chars, max 10000)")
        kid = await kb.create(
            title=str(data["title"]),
            summary=str(data["summary"]),
            body=body,
        )
        return _tools_ok(kid=kid)
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"knowledge_create error: {e}"
        )
        return _tools_err(str(e))


@on_tools(KNOWLEDGE_UPDATE_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_knowledge_update(data: dict[str, Any]) -> str:
    try:
        kb = _get_kb_manager()
        kid = str(data["kid"])
        title = data.get("title")
        summary = data.get("summary")
        body = data.get("body")
        if title is None and summary is None and body is None:
            return _tools_err("At least one of title/summary/body must be provided")
        if body is not None and len(str(body)) > 10000:
            return _tools_err(f"Body too long ({len(str(body))} chars, max 10000)")
        result = await kb.update(
            kid,
            title=str(title) if title is not None else None,
            summary=str(summary) if summary is not None else None,
            body=str(body) if body is not None else None,
        )
        if result != "ok":
            return _tools_err(result)
        return _tools_ok(message="知识更新成功", kid=kid)
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"knowledge_update error: {e}"
        )
        return _tools_err(str(e))


@on_tools(KNOWLEDGE_DELETE_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_knowledge_delete(data: dict[str, Any]) -> str:
    try:
        kb = _get_kb_manager()
        kid = str(data["kid"])
        result = await kb.delete(kid)
        if result != "ok":
            return _tools_err(result)
        return _tools_ok(message="知识删除成功", kid=kid)
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"knowledge_delete error: {e}"
        )
        return _tools_err(str(e))


@on_tools(KNOWLEDGE_SEARCH_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_knowledge_search(data: dict[str, Any]) -> str:
    try:
        kb = _get_kb_manager()
        top_k = int(data.get("top_k", 5))
        items = await kb.search(str(data["query"]), top_k=top_k)
        return json.dumps(
            {"status": "success", "items": items, "total": len(items)},
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"knowledge_search error: {e}"
        )
        return _tools_err(str(e))


# 会话侧只读入口：同一套实现，额外校验 LP 节点 memory.knowledge


def _deny_knowledge() -> str:
    return _tools_err(
        "无权限读取知识库（需要 LP 节点 memory.knowledge，或 lp.admin / 超级用户）"
    )


@on_tools(KNOWLEDGE_LIST_SCHEMA, strict=True, custom_run=True)
async def knowledge_list_authorized(ctx: ToolContext) -> str | None:
    """对话 LLM 列出知识库条目，需要 memory.knowledge 权限。"""
    if not await can_read_knowledge(get_event_from_tool_ctx(ctx)):
        return _deny_knowledge()
    return await subconscious_knowledge_list(ctx.data)


@on_tools(KNOWLEDGE_READ_SCHEMA, strict=True, custom_run=True)
async def knowledge_read_authorized(ctx: ToolContext) -> str | None:
    """对话 LLM 读取知识库条目，需要 memory.knowledge 权限。"""
    if not await can_read_knowledge(get_event_from_tool_ctx(ctx)):
        return _deny_knowledge()
    return await subconscious_knowledge_read(ctx.data)


@on_tools(KNOWLEDGE_SEARCH_SCHEMA, strict=True, custom_run=True)
async def knowledge_search_authorized(ctx: ToolContext) -> str | None:
    """对话 LLM 语义搜索知识库，需要 memory.knowledge 权限。"""
    if not await can_read_knowledge(get_event_from_tool_ctx(ctx)):
        return _deny_knowledge()
    return await subconscious_knowledge_search(ctx.data)


# 会话侧只读入口：用户画像，仅画像所有者（DMN 目标用户）可读


def _deny_profile() -> str:
    return _tools_err("无权限读取该画像（仅离线巩固循环的目标用户可读自己的画像）")


@on_tools(READ_PROFILE_SCHEMA, strict=True, custom_run=True)
async def read_profile_authorized(ctx: ToolContext) -> str | None:
    """对话 LLM 读取用户画像，仅限 DMN 目标用户本人。"""
    if not await can_read_profile(get_event_from_tool_ctx(ctx)):
        return _deny_profile()
    try:
        profile = read_profile(
            PROFILE_PATH,
            start_line=ctx.data.get("start_line"),
            end_line=ctx.data.get("end_line"),
        )
        return _tools_ok(**profile)
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"read_profile error: {e}"
        )
        return _tools_err(str(e))


# 知识建议：对话 LLM -> 潜意识 Agent 审查管线


@on_tools(KNOWLEDGE_SUGGEST_SCHEMA, strict=True)
async def knowledge_suggest(data: dict[str, Any]) -> str:
    """对话 LLM 提交知识建议，加入队列等待潜意识 Agent 审查。"""
    action = str(data["action"])
    suggestion = {
        "action": action,
        "title": str(data["title"]),
        "summary": str(data["summary"]),
        "body": str(data["body"]),
        "reason": str(data.get("reason", "")),
        "kid": str(data["kid"]) if action == "update" and data.get("kid") else "",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    _state.add_knowledge_suggestion(suggestion)
    # 触发持久化
    runner = _state.get_runner()
    if runner is not None:
        await runner._save_state()
    logger.info(
        f"[Subconscious] Knowledge suggestion queued: "
        f"action={action}, title={suggestion['title'][:50]}"
    )
    return _tools_ok(
        message=(
            "知识建议已提交，后台记忆管家将在下一轮推理中审查。"
            if action == "create"
            else "更新建议已提交，后台记忆管家将在下一轮推理中审查。"
        ),
        action=action,
    )


@on_tools(READ_SUGGESTIONS_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_read_suggestions(data: dict[str, Any]) -> str:
    """潜意识 Agent 读取待审查的知识建议并清空队列。"""
    suggestions = list(_state.get_knowledge_suggestions())
    _state.set_knowledge_suggestions([])
    # 持久化空队列
    runner = _state.get_runner()
    if runner is not None:
        await runner._save_state()
    logger.info(
        f"[Subconscious] Read {len(suggestions)} knowledge suggestions, queue cleared"
    )
    return json.dumps(
        {"status": "success", "suggestions": suggestions, "total": len(suggestions)},
        ensure_ascii=False,
        indent=2,
    )


def _get_runner():
    """获取 SubconsciousRunner 实例，未初始化则报错。"""
    runner = _state.get_runner()
    if runner is None:
        raise RuntimeError("SubconsciousRunner not initialized")
    return runner


@on_tools(READ_SESSIONS_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_read_sessions(data: dict[str, Any]) -> str:
    try:
        runner = _get_runner()
        n = int(data.get("n", 5))
        items = await runner._read_recent_sessions(n)
        return json.dumps(
            {"status": "success", "sessions": items, "total": len(items)},
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"read_sessions error: {e}"
        )
        return _tools_err(str(e))


@on_tools(GET_PROFILE_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_get_profile(data: dict[str, Any]) -> str:
    try:
        runner = _get_runner()
        profile = await runner._read_profile(
            start_line=data.get("start_line"),
            end_line=data.get("end_line"),
        )
        return json.dumps(
            {"status": "success", **profile},
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"get_profile error: {e}"
        )
        return _tools_err(str(e))


@on_tools(UPDATE_PROFILE_SCHEMA, strict=True, bound_to=_SUBCONSCIOUS_TOOLS)
async def subconscious_update_profile(data: dict[str, Any]) -> str:
    try:
        runner = _get_runner()
        await runner._update_profile(
            summary=str(data["summary"]),
            new_lines=str(data["new_lines"]),
            start_line=data.get("start_line"),
            end_line=data.get("end_line"),
        )
        return _tools_ok(message="画像增量更新成功")
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).exception(
            f"update_profile error: {e}"
        )
        return _tools_err(str(e))
