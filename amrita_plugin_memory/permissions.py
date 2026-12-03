"""会话侧读取权限校验（知识库 / 用户画像）。

知识库：会话侧（对话 LLM）可以读全局知识库，但需要 LP 节点 ``memory.knowledge``；
``lp.admin`` 与 ``.env`` 里的超级用户始终持有该权限。

用户画像：只对离线巩固循环（DMN）的目标用户开放只读，
比对 ``subconscious.target_user_id``，不做权限节点扩散。

潜意识循环内部调用均不受此限制。
"""

from __future__ import annotations

from typing import Any, cast

from amrita.platform.dto import Envelope
from amrita.platform.identity import parse_uni_id
from amrita.platform.shim import envelope_from
from amrita.plugins.perm.API.rules import PermTarget
from amrita.plugins.perm.identity import matches_superuser
from amrita.utils.events import event_user_id
from nonebot import get_driver, logger

from .keys import parse_target_user

# 读取知识库所需的权限节点
KNOWLEDGE_NODE = "memory.knowledge"
# 管理员节点，始终持有 KNOWLEDGE_NODE
ADMIN_NODE = "lp.admin"

_ENV_ADMINS = get_driver().config.superusers

_lp_warned = False


def _resolve_envelope(target: PermTarget) -> Envelope | None:
    """将 Envelope 或原始事件尝试归一化为 Envelope，失败返回 None。"""
    if target is None:
        return None
    if isinstance(target, Envelope):
        return target
    return envelope_from(target, strict=False)


async def _has_node(target: PermTarget, node: str) -> bool:
    """查询 LP 节点；LP 不可用时按无权限处理。"""
    global _lp_warned
    try:
        from amrita.plugins.perm.API.rules import has_any_permission
    except Exception:
        if not _lp_warned:
            _lp_warned = True
            logger.warning("[Memory] LitePerm 不可用，知识库读取仅对 .env 超级用户开放")
        return False
    try:
        return bool(await has_any_permission(target, node))
    except Exception as e:
        logger.opt(exception=e, colors=True, raw=True).warning(
            f"[Memory] 权限节点 {node} 校验失败: {e}"
        )
        return False


def matches_target_user(target: PermTarget, configured: str) -> bool:
    """判定事件发起者是否与配置的 target_user_id 匹配。

    裸 ID 仅比对 user_id；带平台前缀或完整 uni_id 时同时校验 platform。
    """
    value = configured.strip()
    if target is None or not value:
        return False
    env = _resolve_envelope(target)
    if env is not None:
        if not env.actor.user_id:
            return False
        if ":" not in value and parse_uni_id(value) is None:
            return env.actor.user_id == value
        cfg_platform, cfg_uid = parse_target_user(value)
        return env.actor.platform == cfg_platform and env.actor.user_id == cfg_uid
    if isinstance(target, Envelope):
        return False
    raw_uid = event_user_id(target)
    return raw_uid is not None and raw_uid == value


async def can_read_knowledge(target: PermTarget) -> bool:
    """是否允许读取全局知识库：超级用户 / lp.admin / memory.knowledge。"""
    if target is None:
        return False
    env = _resolve_envelope(target)
    if env is not None:
        if matches_superuser(env, _ENV_ADMINS):
            return True
    elif not isinstance(target, Envelope):
        raw_uid = event_user_id(target)
        if raw_uid is not None and raw_uid in _ENV_ADMINS:
            return True
    if await _has_node(target, ADMIN_NODE):
        return True
    return await _has_node(target, KNOWLEDGE_NODE)


async def get_dmn_target_user_id() -> str:
    """当前 DMN 目标用户 ID：优先取运行器中实际生效的值，回退到配置。"""
    try:
        from .rethinking import _state

        uid = _state.get_target_user_id()
        if uid:
            return str(uid)
    except Exception as e:
        logger.debug(f"[Memory] 取 DMN 运行器失败: {e}")
    try:
        from .config import DataManager

        cfg = (await DataManager().safe_get_config()).subconscious
        return str(cfg.target_user_id or "")
    except Exception as e:
        logger.debug(f"[Memory] 取 DMN 配置失败: {e}")
        return ""


async def can_read_profile(target: PermTarget) -> bool:
    """是否允许读取用户画像：仅 DMN 目标用户本人。"""
    if target is None:
        return False
    target_uid = await get_dmn_target_user_id()
    if not target_uid:
        return False
    return matches_target_user(target, target_uid)


def get_event_from_tool_ctx(ctx: Any) -> PermTarget:
    """从 ToolContext 里取出触发本次调用的 Envelope 或原始事件。"""
    try:
        from amrita.plugins.chat.runtime import try_get_amrita_ctx

        amrita_ctx = try_get_amrita_ctx(ctx.ctx.chat_object)
        if amrita_ctx is None:
            return None
        ctx_map = cast(dict[str, Any], amrita_ctx)
        return ctx_map.get("envelope") or ctx_map.get("event")
    except Exception as e:
        logger.debug(f"[Memory] 取事件失败: {e}")
        return None
