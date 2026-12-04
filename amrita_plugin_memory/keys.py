"""L2 向量层分区键 — 统一跟随已安装 Amrita 的跨平台 uni_id 格式。

Amrita 的会话 ID 存在以下历史与现行格式，本模块需要同时识别：

- 历史格式：``user_{qq}`` / ``group_{群号}`` 或纯数字
- 现行跨平台格式：``{Platform}_Private_{id}`` / ``{Platform}_Group_{id}``
  （例如 ``QQPlatform_Private_{qq}``、``TelegramPlatform_Group_{-100...}``）

本模块不硬编码平台前缀，委托框架的 ``make_uni_id`` / ``platform.identity`` 生成，
并提供存量数据的幂等 Key 迁移器（保留已有跨平台前缀，仅归一化历史格式）。
"""

from __future__ import annotations

import re
from typing import Literal

from amrita.platform import registry
from amrita.platform.dto import PRIVATE, Envelope
from amrita.platform.identity import parse_uni_id, uni_id
from amrita.platform.shim import envelope_from
from amrita.plugins.chat.utils.sql import make_uni_id
from amrita.utils.events import event_user_id
from chromadb.api.models.Collection import Collection
from chromadb.api.types import Metadata
from nonebot import logger
from nonebot.adapters import Event

Scope = Literal["group", "user"]

# 集合 metadata 中的 Key 体系版本号，用于幂等迁移
KEY_SCHEMA_VERSION = 2
KEY_SCHEMA_VERSION_META = "key_schema_version"

_DEFAULT_PLATFORM = "qq"
_GROUP_KINDS = {"group", "Group"}
_PRIVATE_KINDS = {"user", "Private"}

# 已带平台前缀的现行格式（如 QQPlatform_Private_123、TelegramPlatform_Group_-100123）
_PLATFORM_ID_RE = re.compile(
    r"^(?P<prefix>.+?)_(?P<kind>Private|Group)_(?P<payload>\S+)$"
)
# 无平台前缀的历史格式（如 user_123 / group_456 / Private_123 / Group_456）
_LEGACY_ID_RE = re.compile(r"^(?P<kind>Private|Group|user|group)_(?P<payload>[0-9]+)$")
# 更早期的数据只有纯数字 ID，需借助 metadata 里的 scope 判别类型
_BARE_ID_RE = re.compile(r"^(?P<payload>[0-9]+)$")


def make_scope_id(
    payload: int | str,
    *,
    is_group: bool,
    platform: str = _DEFAULT_PLATFORM,
) -> str:
    """生成分区键 — 委托框架，自动跟随已安装 Amrita 的跨平台格式。"""
    return make_uni_id(payload, is_group=is_group, platform=platform)


def infer_event_platform(event: Event) -> str:
    """无法构造 Envelope 时推导原始事件平台名，避免非 QQ 事件误落默认分区。"""
    if (port := registry.resolve(event)) is not None:
        return port.name
    mod = type(event).__module__.lower()
    if "onebot" in mod or "milky" in mod or ".qq." in mod or mod.endswith(".qq"):
        return "qq"
    if mod.startswith("nonebot.adapters."):
        parts = mod.split(".")
        if len(parts) >= 3 and parts[2]:
            return parts[2]
    platform = getattr(event, "platform", None)
    if isinstance(platform, str) and platform.strip():
        return platform.strip().lower()
    return _DEFAULT_PLATFORM


def parse_target_user(
    raw_id: str, *, default_platform: str = _DEFAULT_PLATFORM
) -> tuple[str, str]:
    """将完整 uni_id、platform:id 或裸 ID 归一为 (platform, user_id)，裸 ID 默认归入 default_platform。"""
    value = raw_id.strip()
    if not value:
        return "", ""
    if parsed := parse_uni_id(value):
        if parsed.kind != PRIVATE:
            return "", ""
        return parsed.platform, parsed.id
    if ":" in value:
        prefix, rest = value.split(":", 1)
        if prefix.strip() and rest.strip():
            return prefix.strip().lower(), rest.strip()
    return default_platform, value


def resolve_user_uni_id(
    raw_id: str, *, default_platform: str = _DEFAULT_PLATFORM
) -> str:
    """将目标用户配置归一为私聊分区键，空配置抛 ValueError。"""
    platform, uid = parse_target_user(raw_id, default_platform=default_platform)
    if not uid:
        raise ValueError("target_user_id 未配置")
    return make_scope_id(uid, is_group=False, platform=platform)


def resolve_scope_uni_id(target: Envelope | Event, scope: str) -> str:
    """按 scope（group 群共享 / user 个人）提取分区键，私聊传 group 抛 ValueError。"""
    if isinstance(target, Envelope):
        env: Envelope | None = target
        raw_event: Event | None = None
    else:
        env = envelope_from(target, strict=False)
        raw_event = target

    if env is not None:
        if scope == "group":
            if not env.is_group:
                raise ValueError("当前不在群聊中，无法使用群共享记忆")
            return uni_id(env.scope)
        if scope == "user":
            if not env.actor.user_id:
                raise ValueError("事件缺少用户 ID")
            return make_scope_id(
                env.actor.user_id, is_group=False, platform=env.actor.platform
            )
        raise ValueError(f"无效的 scope: {scope}")

    assert raw_event is not None
    platform = infer_event_platform(raw_event)
    if scope == "group":
        group_id = getattr(raw_event, "group_id", None)
        if group_id is None:
            raise ValueError("当前不在群聊中，无法使用群共享记忆")
        return make_scope_id(group_id, is_group=True, platform=platform)
    if scope == "user":
        user_id = event_user_id(raw_event)
        if user_id is None:
            raise ValueError("Event has no user_id attribute")
        return make_scope_id(user_id, is_group=False, platform=platform)
    raise ValueError(f"无效的 scope: {scope}")


def to_current_format(raw: str, *, scope: str | None = None) -> str | None:
    """把任意历史格式的分区键规范化到当前框架格式。

    已是跨平台规范格式时原样返回（幂等，不篡改非 QQ 平台前缀）；
    无法识别或本插件未使用的类型返回 None。
    ``scope``（``"user"`` / ``"group"``）用于补全只有纯数字的历史键。
    """
    if _PLATFORM_ID_RE.match(raw):
        return raw
    if match := _LEGACY_ID_RE.match(raw):
        kind = match.group("kind")
        payload = match.group("payload")
        if kind in _GROUP_KINDS:
            return make_scope_id(payload, is_group=True)
        if kind in _PRIVATE_KINDS:
            return make_scope_id(payload, is_group=False)
        return None
    if (bare := _BARE_ID_RE.match(raw)) is not None and scope in ("user", "group"):
        return make_scope_id(bare.group("payload"), is_group=scope == "group")
    return None


def needs_key_migration(collection: Collection) -> bool:
    """判断集合是否需要 Key 迁移。"""
    meta = collection.metadata or {}
    return meta.get(KEY_SCHEMA_VERSION_META) != KEY_SCHEMA_VERSION


def migrate_collection_keys(collection: Collection, *, dry_run: bool = False) -> int:
    """把集合内全部 ``user_id`` 元数据改写为当前框架格式。

    只改 metadata，不重算向量（embedding 与 metadata 解耦）。
    幂等：靠集合 metadata 的 ``key_schema_version`` 标记，已迁移则直接返回。

    Returns:
        被改写的记忆条数。
    """
    meta = collection.metadata or {}
    if meta.get(KEY_SCHEMA_VERSION_META) == KEY_SCHEMA_VERSION:
        return 0

    result = collection.get(include=["metadatas"])
    ids = result.get("ids") or []
    metadatas = result.get("metadatas") or []

    target_ids: list[str] = []
    target_metas: list[Metadata] = []
    skipped = 0
    for doc_id, raw_meta in zip(ids, metadatas):
        if not raw_meta:
            continue
        current = raw_meta.get("user_id")
        if not isinstance(current, str):
            continue
        scope = raw_meta.get("scope")
        converted = to_current_format(
            current, scope=scope if isinstance(scope, str) else None
        )
        if converted is None:
            skipped += 1
            logger.warning(f"[Memory] 无法识别的分区键，已跳过：{current!r}")
            continue
        if converted == current:
            continue
        target_ids.append(doc_id)
        target_metas.append({**raw_meta, "user_id": converted})

    if dry_run:
        return len(target_ids)

    if target_ids:
        collection.update(ids=target_ids, metadatas=target_metas)
        logger.info(f"[Memory] Key migrated for {len(target_ids)} memories")
    if skipped:
        logger.warning(f"[Memory] {skipped} 条记忆的分区键无法识别，未迁移")
    collection.modify(metadata={**meta, KEY_SCHEMA_VERSION_META: KEY_SCHEMA_VERSION})
    return len(target_ids)
