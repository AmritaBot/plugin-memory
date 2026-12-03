"""NoneBot2 命令：/memory（基于 Alconna 与 Envelope，平台无关）。"""

from __future__ import annotations

from datetime import datetime, tzinfo
from typing import Any

from amrita.platform.di import EnvelopeNBDep
from amrita.platform.dto import Envelope
from amrita.plugins.chat.check_rule import is_group_admin
from amrita.plugins.chat.utils.functions import split_message_into_chats
from amrita.plugins.chat.utils.sql import get_uni_user_id
from amrita.plugins.menu.models import MatcherData
from amrita.plugins.perm.API.admin import is_lp_admin_for
from amrita.plugins.perm.identity import matches_superuser
from amrita.utils.send import send_forward_msg
from arclet.alconna import Alconna, AllParam, Args, Namespace
from arclet.alconna import config as alc_config
from nonebot import get_driver, logger
from nonebot.adapters import Bot
from nonebot.exception import FinishedException
from nonebot.matcher import Matcher
from nonebot_plugin_alconna import AlconnaResult, CommandResult, UniMessage, on_alconna

from .config import DataManager
from .keys import make_scope_id
from .memo import get_memo
from .vector import AsyncUserMemory, get_db_conn

# 禁用 Alconna 内置 --help/--comp/shortcut 拦截，把自由参数完整交给业务 handler
_MEMORY_CMD_NAMESPACE = Namespace(
    "amrita_memory_cmd",
    disable_builtin_options={"help", "shortcut", "completion"},
)
alc_config.namespaces[_MEMORY_CMD_NAMESPACE.name] = _MEMORY_CMD_NAMESPACE

memory_cmd = on_alconna(
    Alconna("memory", Args["args?", AllParam], namespace=_MEMORY_CMD_NAMESPACE),
    aliases={"记忆"},
    use_cmd_start=True,
    auto_send_output=False,
    default_state=MatcherData(
        name="记忆管理",
        description="查看/搜索/删除长期记忆，回看备忘录",
        usage="/memory (list|search|delete|memo) [参数]",
    ).model_dump(),
)


def _extract_raw_args(result: CommandResult) -> str:
    """从 Alconna 解析结果提取纯文本参数串。"""
    raw = result.result.main_args.get("args")
    if raw is None:
        return ""
    if hasattr(raw, "extract_plain_text"):
        return str(raw.extract_plain_text())
    return str(raw)


def _label(scope: str) -> str:
    return "👥群共享" if scope == "group" else "👤个人"


@memory_cmd.handle()
async def _(
    bot: Bot,
    env: EnvelopeNBDep,
    matcher: Matcher,
    result: CommandResult = AlconnaResult(),
):
    args_list = _extract_raw_args(result).strip().split(maxsplit=1)
    sub = args_list[0].lower() if args_list else ""
    rest = args_list[1] if len(args_list) > 1 else ""

    if sub in ("memo", "备忘录"):
        uni_id = get_uni_user_id(env)
        content = await get_memo(uni_id)
        if not content:
            await matcher.finish("当前作用域还没有备忘录")
        await _send_memo_forward(bot, env, matcher, content)
        await matcher.finish()

    if sub in ("dmn", "run", "触发"):
        # 管理入口不进菜单，普通用户按未知选项处理
        if not await _is_admin(env):
            await matcher.finish(f"未知选项：{sub}")
        await matcher.finish(await _trigger_dmn())

    if sub in ("heatmap", "heat", "热图", "热度图"):
        if not await _is_admin(env):
            await matcher.finish(f"未知选项：{sub}")
        await _send_heatmap(matcher)
        await matcher.finish()

    ope = AsyncUserMemory(get_db_conn())
    await ope.init()

    user_partition = make_scope_id(
        env.actor.user_id, is_group=False, platform=env.actor.platform
    )
    if env.is_group:
        available_scopes = {"group", "user"}
        partitions = {
            "group": get_uni_user_id(env),
            "user": user_partition,
        }
    else:
        available_scopes = {"user"}
        partitions = {"user": user_partition}

    # 解析子命令: /memory [scope] [action] [args...]
    if sub in available_scopes:
        scope = sub
        action = rest.split(maxsplit=1)[0] if rest else ""
        action_args = rest.split(maxsplit=1)[1] if rest and " " in rest else ""
    elif sub in ("list", "search", "delete"):
        # 老格式兼容 /memory list 等 -> 默认以个人范围执行
        scope = "user"
        action = sub
        action_args = rest
    else:
        scope = None
        action = ""
        action_args = ""

    pid = partitions.get(scope) if scope else None

    if scope and pid and action in ("", "list"):
        await _handle_list(matcher, ope, pid, scope, action_args)
    elif scope and pid and action == "search":
        await _handle_search(matcher, ope, pid, scope, action_args)
    elif scope and pid and action == "delete":
        await _handle_delete(bot, env, matcher, ope, pid, scope, action_args)
    else:
        hint = (
            "用法:\n"
            "/memory user list           — 列出个人记忆\n"
            "/memory user search <关键词> — 搜索个人记忆\n"
            "/memory user delete <ID>    — 删除个人记忆"
        )
        if "group" in available_scopes:
            hint += (
                "\n"
                "/memory group list          — 列出群共享记忆\n"
                "/memory group search <关键词> — 搜索群共享记忆\n"
                "/memory group delete <ID>    — 删除群共享记忆(仅管理/群主)"
            )
        await matcher.finish(hint)


async def _is_admin(env: Envelope) -> bool:
    """超级用户或持有 lp.admin 权限节点。"""
    if matches_superuser(env, get_driver().config.superusers):
        return True
    try:
        return await is_lp_admin_for(env)
    except Exception:
        return False


async def _trigger_dmn() -> str:
    """手动触发潜意识调度，返回给用户的提示文案。调用前需已校验权限。"""
    cfg = (await DataManager().safe_get_config()).subconscious
    if not cfg.enabled:
        return "潜意识调度未启用：subconscious.enabled 为 false"
    if not cfg.target_user_id:
        return "潜意识调度未启用：subconscious.target_user_id 为空"

    from .rethinking import _state

    runner = _state.get_runner()
    if runner is None:
        return "潜意识调度未启动：钩子挂载失败或启动异常，检查日志"
    await runner.trigger_now()
    return "已触发，潜意识将在后台跑一轮"


_WD_SHORT = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


async def _send_heatmap(matcher: Matcher) -> None:
    """渲染 7×12 热度图并发送，附带下次运行时间。"""
    from .rethinking import _state
    from .rethinking.heatmap import render_heatmap_png

    cfg = (await DataManager().safe_get_config()).subconscious
    if not cfg.enabled:
        await matcher.finish("潜意识调度未启用：subconscious.enabled 为 false")
    runner = _state.get_runner()
    if runner is None:
        await matcher.finish("潜意识调度未启动：钩子挂载失败或启动异常，检查日志")

    snap = runner.scheduler_snapshot()
    planner = runner.planner
    caption = _heatmap_caption(snap, planner.tz)
    try:
        png = render_heatmap_png(
            planner,
            next_run=snap["next_run"],
            plan=snap["plan"],
            penalty=int(snap["penalty"]),
        )
    except Exception as e:
        # 出图失败不能连文字状态一起吞掉，退回纯文本
        logger.opt(exception=e, colors=True, raw=True).error(
            f"[Subconscious] Heatmap render failed: {e}"
        )
        await matcher.finish(caption)

    await memory_cmd.send(UniMessage.image(raw=png))
    await matcher.finish(caption)


def _heatmap_caption(snap: dict[str, Any], tz: tzinfo) -> str:
    """图下那行状态：下次触发时刻、窗口长度与当前是否在跑。"""
    next_run: datetime | None = snap["next_run"]
    if next_run is None:
        head = "下次运行：尚未排期，等用户下一条消息触发规划"
    else:
        local = next_run.astimezone(tz)
        head = (
            f"下次运行：{local.strftime('%m-%d')} "
            f"{_WD_SHORT[local.weekday()]} {local.strftime('%H:%M')}"
        )

    plan = snap["plan"]
    if plan is None:
        return f"{head}\n暂无规划记录，热度图只反映历史观测。"
    end = plan.end.astimezone(tz)
    state = "运行中" if snap["is_running"] else "待命"
    return (
        f"{head}\n"
        f"窗口 {plan.start.strftime('%H:%M')}-{end.strftime('%H:%M')} · "
        f"{plan.length_minutes} 分钟 · tier={plan.tier} · "
        f"penalty #{snap['penalty']} · {state}"
    )


MEMO_SEGMENT_CHARS = 600


def _pack_memo_nodes(content: str) -> list[str]:
    """按行装箱成转发节点，单行过长时再按句切，不从句子中间断开。"""
    units: list[str] = []
    for line in content.splitlines(keepends=True):
        if len(line) <= MEMO_SEGMENT_CHARS:
            units.append(line)
        else:
            units.extend(split_message_into_chats(line, max_length=MEMO_SEGMENT_CHARS))
    nodes: list[str] = []
    buf = ""
    for unit in units:
        if buf and len(buf) + len(unit) > MEMO_SEGMENT_CHARS:
            nodes.append(buf)
            buf = unit
        else:
            buf += unit
    if buf:
        nodes.append(buf)
    packed = [n.rstrip("\n") for n in nodes if n.strip()]
    return packed or [content]


async def _send_memo_forward(
    bot: Bot, env: Envelope, matcher: Matcher, content: str
) -> None:
    """以合并转发发送备忘录，由 Amrita 公共出站底座按平台能力转发或降级文本。"""
    nodes = _pack_memo_nodes(content)
    try:
        await send_forward_msg(
            bot,
            env,
            "备忘录",
            uin=env.self_id or str(bot.self_id),
            msgs=nodes,
        )
    except Exception as e:
        logger.warning(f"[Memo] forward failed, fallback to text: {e}")
        for node in nodes:
            await matcher.send(node)


async def _handle_list(
    matcher: Matcher,
    ope: AsyncUserMemory,
    partition_id: str,
    scope: str,
    arg: str = "",
):
    try:
        size = 10
        page = int(arg.strip()) if arg.strip().isdigit() else 1
        page = max(1, page)
        total = await ope.count_user_notes(partition_id)
        if total == 0:
            await matcher.finish(f"{_label(scope)} 暂无记忆")

        pages = (total + size - 1) // size
        page = min(page, pages)
        offset = (page - 1) * size
        result = await ope.get_all_notes(
            partition_id,
            include=["metadatas", "documents"],
            limit=size,
            offset=offset,
        )
        ids = result.get("ids") or []
        documents = result.get("documents") or [""] * len(ids)
        metadatas = result.get("metadatas") or [{}] * len(ids)

        lines = [f"📋 {_label(scope)} 记忆列表（第 {page}/{pages} 页，共 {total} 条）:"]
        for i, doc_id in enumerate(ids):
            meta = metadatas[i] if i < len(metadatas) else {}
            doc = documents[i] if i < len(documents) else ""
            preview = doc[:50] + "..." if len(doc) > 50 else doc
            lines.append(
                f"[{meta.get('importance', '-')}] [{doc_id}] "
                f"{preview} | tag: {meta.get('tags', '-')}"
            )
        if page < pages:
            lines.append(f"下一页: /memory {scope} list {page + 1}")

        await matcher.finish("\n".join(lines))
    except FinishedException:
        return
    except Exception as e:
        await matcher.finish(f"列出记忆失败: {e}")


async def _handle_search(
    matcher: Matcher,
    ope: AsyncUserMemory,
    partition_id: str,
    scope: str,
    query: str,
):
    if not query:
        await matcher.finish("请提供搜索关键词，例如: /memory user search 喜欢什么")

    try:
        res = await ope.query_notes(partition_id, query, top_k=10)
        if not res or not res.get("ids") or not res["ids"]:
            await matcher.finish(f"{_label(scope)} 未找到与「{query}」相关的记忆")

        flat_ids = res["ids"][0]
        if not flat_ids:
            await matcher.finish(f"{_label(scope)} 未找到与「{query}」相关的记忆")

        raw_docs = res.get("documents")
        flat_docs = raw_docs[0] if raw_docs else []
        raw_metas = res.get("metadatas")
        flat_metas = raw_metas[0] if raw_metas else []
        raw_dist = res.get("distances")
        distances: list[float] = raw_dist[0] if raw_dist else []

        lines = [f"🔍 {_label(scope)} 搜索「{query}」结果（距离越小越相似）:"]
        for i, doc_id in enumerate(flat_ids):
            meta = flat_metas[i] if i < len(flat_metas) else {}
            doc = flat_docs[i] if i < len(flat_docs) else ""
            dist = distances[i] if i < len(distances) else None
            dist_text = f"{dist:.4f}" if dist is not None else "-"
            preview = doc[:50] + "..." if len(doc) > 50 else doc
            lines.append(
                f"[{meta.get('importance', '-')}] [{doc_id}] "
                f"{preview} | tag: {meta.get('tags', '-')} | 距离: {dist_text}"
            )

        await matcher.finish("\n".join(lines))
    except FinishedException:
        return
    except Exception as e:
        await matcher.finish(f"搜索记忆失败: {e}")


async def _handle_delete(
    bot: Bot,
    env: Envelope,
    matcher: Matcher,
    ope: AsyncUserMemory,
    partition_id: str,
    scope: str,
    doc_id: str,
):
    if not doc_id:
        await matcher.finish("请提供要删除的记忆 ID")

    try:
        result = await ope.get_all_notes(partition_id, include=["metadatas"])
        all_ids: list[str] = result.get("ids") or []

        if doc_id in all_ids:
            resolved_id = doc_id
        else:
            matches = [mid for mid in all_ids if mid.startswith(doc_id)]
            if len(matches) == 0:
                await matcher.finish(
                    f"{_label(scope)} 未找到匹配的记忆: {doc_id}\n"
                    f"提示: 使用 /memory {scope} list 查看全部 ID"
                )
            elif len(matches) > 1:
                await matcher.finish(
                    f"{_label(scope)} 前缀 '{doc_id}' 匹配多条记忆，请提供更完整的 ID:\n"
                    + "\n".join(f"  - {m}" for m in matches)
                )
            resolved_id = matches[0]

        if scope == "group" and not await is_group_admin(env, bot):
            await matcher.finish(
                f"❌ 无权删除{_label(scope)}记忆，仅管理员和群主可删除"
            )

        await ope.delete_note(partition_id, resolved_id)
        await matcher.finish(f"✅ 已删除 {_label(scope)} 记忆: [{resolved_id}]")
    except FinishedException:
        return
    except Exception as e:
        await matcher.finish(f"删除记忆失败: {e}")
