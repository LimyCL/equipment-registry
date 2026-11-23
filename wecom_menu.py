"""WeCom quick-query cards. Clicks send text commands through normal authorization."""

import asyncio
from collections import OrderedDict
from copy import deepcopy
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone


LOG = logging.getLogger(__name__)
# This installation's LAN address. A container environment override is optional.
WEB_URL = os.getenv("WECOM_REGISTRY_URL", "http://localhost:18080")
MENU_COMMANDS = {"菜单", "/菜单", "帮助", "/帮助", "/help", "/start"}
PLAN_HELP_COMMANDS = {"保养帮助", "维保帮助", "/保养帮助", "保养计划怎么用", "新增保养计划", "修改保养计划", "停用保养计划"}
PLAN_LIST_COMMANDS = {"保养计划", "维保计划", "/计划", "全部保养计划", "全部维保计划"}


def plan_help():
    day = (datetime.now(timezone(timedelta(hours=8))).date() + timedelta(days=7)).isoformat()
    return ("保养计划常用说法\n"
            "查看：/计划（全部，含停用）；/未来计划（今天以后，含今天）；/维保（未来两周）\n"
            "指定设备：查看101室示例风机的保养计划\n\n"
            "新增示例：给101室的示例风机新增保养计划：清灰保养，"
            f"{day}执行，每30天一次，提前3天提醒。\n"
            f"改期示例：把101室示例风机的清灰保养计划改到{day}。\n"
            "停用示例：停用101室示例风机的清灰保养计划。\n\n"
            "预览后可说：提前改成3天。核对最新预览后回复：确认；不执行则回复：放弃。\n"
            "示例中的设备、地点、日期请换成实际值；有同名计划时补充原到期日期。"
            "无序列号时提供地点，同地点同名多台还需进一步选择。计划按日期，不支持具体时分。\n"
            "提醒：/提醒预览 只查看范围；/提醒测试 仅给自己发送测试消息。\n"
            "以上是示例，不是固定口令，也可以自然描述需求。")


def plan_hint():
    return ("\n\n常用操作：\n"
            "查看未来计划：/未来计划\n"
            "新增：设备名称＋地点＋计划名称＋日期＋周期＋提前提醒天数\n"
            "改期或停用：说明设备地点、计划名称，以及需要的修改\n"
            "发送「保养帮助」查看完整示例。新增或修改均需核对预览后确认。")


def plan_help_card():
    return card("保养快捷操作", [("全部计划", "/计划"), ("未来计划", "/未来计划"), ("操作示例", "/保养帮助")])


def usage_guide(message):
    """Exact help topics only; ordinary requests retain their normal query path."""
    topic = message.strip().rstrip("。！？?!")
    if topic in PLAN_HELP_COMMANDS:
        return plan_help(), plan_help_card()
    if topic in {"常用语", "操作指南", "使用指南", "怎么用", "/指南", "功能帮助"}:
        return ("常用操作指南\n设备：查目录、参数、数量和地点。\n保养：查计划、新增、改期、停用。\n"
                "记录：查说明书、故障、解决方案、保养记录、其他和归档记录。\n"
                "提醒：预览提醒范围、测试收信。\n点击下方分类查看示例。"
                "不用死记口令，也可以自然描述；写入操作需核对预览后确认。"), card(
                    "操作指南", [("设备查询", "/设备帮助"), ("保养计划", "/保养帮助"), ("记录与提醒", "/更多帮助")])
    if topic in {"设备", "设备帮助", "/设备帮助", "设备怎么查", "设备参数", "设备数量"}:
        return ("设备查询示例\n目录：/设备；只看集合：/集合；只看独立设备：/独立\n"
                "筛选：101室有哪些设备？\n数量：DEMO-A下位机一共有多少台？\n"
                "参数：查看101室示例风机的型号和供应商联系方式\n分组统计：按地点统计空压机数量\n"
                "重名时补充地点或序列号；同地点仍重名时从目录打开目标设备。\n"
                "翻页：下一页、上一页；集合中可按卡片展开设备。\n示例中的设备和地点请换成实际值。"), card(
                    "设备快捷入口", [("设备目录", "/设备"), ("设备集合", "/集合"), ("独立设备", "/独立")])
    if topic in {"记录", "记录帮助", "/记录帮助", "说明书帮助", "故障帮助", "说明书", "故障", "解决方案", "保养记录", "归档记录"}:
        return ("设备记录查询示例\n说明书：查看101室示例风机的说明书记录\n"
                "故障：查看空压机最近一次故障记录\n解决方案：查看冷水机的解决方案记录\n"
                "保养记录：查看101室示例风机的保养记录\n其他记录：查看这台设备的其他记录\n"
                "归档：查看101室示例风机已归档的记录\n"
                "保养计划是待执行安排，保养记录是历史资料；归档是状态，不是记录类别。\n"
                "也可从设备参数卡片点击保养记录、其他记录、归档记录。附件预览和登记记录请在网页操作。"), card(
                    "记录查询入口", [("先选设备", "/设备"), ("保养计划帮助", "/保养帮助"), ("返回指南", "/指南")])
    if topic in {"提醒", "提醒帮助", "/提醒帮助", "提醒怎么用"}:
        return ("提醒使用说明\n/提醒预览：查看符合条件的计划及接收人数，不发送。\n"
                "/提醒测试：仅给你发送测试消息，不影响计划。\n"
                "/提醒立即发送：向全部授权账号发送今天尚未发送的符合条件提醒，不只是你自己。\n"
                "自动提醒在北京时间每天9点后扫描，包含提前提醒和逾期计划；同一到期事项每人每天一次。"
                "完成后请在网页登记；停用计划不再提醒。服务器及机器人需保持运行。"), card(
                    "提醒快捷入口", [("只预览范围", "/提醒预览"), ("测试本人收信", "/提醒测试"), ("返回指南", "/指南")])
    if topic in {"/更多帮助", "更多帮助"}:
        return "请选择记录查询或提醒帮助。", card("更多操作指南", [
            ("设备记录", "/记录帮助"), ("保养提醒", "/提醒帮助"), ("返回指南", "/指南")])
    return None
HELP_TEXT = ("设备台账快捷菜单\n/设备：设备目录（集合与独立设备）\n/集合：设备集合\n/独立：独立设备\n"
             "/维保：未来两周启用计划（含今天）\n"
             "/计划：全部保养计划（含停用）\n/未来计划：今天及以后的启用计划，不限两周\n"
             "/保养帮助：新增、查看、改期、停用示例\n"
             "/指南：设备、记录、保养、提醒的分类示例\n"
             "/今日：今天到期的启用计划\n/逾期：今天之前到期的启用计划\n"
             "/提醒预览：查看提醒范围\n/提醒测试：仅向自己发送测试消息\n/提醒立即发送：向全部授权账号发送今日未发送提醒\n"
             "下一页 / 上一页：继续最近一次查询\n/菜单：打开菜单\n/id：查看自己的企业微信账号标识")


def card(title, entries, description=""):
    result = {"card_type": "text_notice", "main_title": {"title": title},
              "card_action": {"type": 1, "url": WEB_URL},
              "jump_list": [{"type": 3, "title": label, "question": command} for label, command in entries]}
    if description:
        result["sub_title_text"] = description
    return result


def menu_card(more=False):
    if more:
        return card("更多快捷操作", [("今日维保", "/今日"), ("逾期维保", "/逾期"), ("常用操作指南", "/指南")],
                    "/今日：今天到期\n/逾期：今天之前到期\n/菜单：返回主菜单\n/id：我的账号标识")
    return card("设备台账快捷菜单", [("设备目录", "/设备"), ("近两周维保", "/维保"), ("更多快捷查询", "/更多")],
                "/设备：集合与独立设备\n/维保：含今天的未来14天计划\n/指南：分类操作示例")


class QueryCards:
    """Bind page links to their original query and user, not the latest chat query."""

    def __init__(self, capacity=512, ttl=86400):
        self.items = OrderedDict()
        self.capacity = capacity
        self.ttl = ttl

    def prune(self):
        now = time.monotonic()
        for key, item in list(self.items.items()):
            if item[0] <= now:
                del self.items[key]

    def for_result(self, sender, query, page_info):
        if not page_info.get("paginated"):
            return menu_card()
        self.prune()
        page = page_info["page"]
        targets = []
        if page_info["has_previous"] and page > 1:
            targets.append(("上一页", page - 1))
        if page_info["has_next"] and page < 10000:
            targets.append(("下一页", page + 1))
        entries = []
        if targets:
            token = secrets.token_hex(12)
            self.items[token] = (time.monotonic() + self.ttl, sender, deepcopy(query), {p for _, p in targets})
            while len(self.items) > self.capacity:
                self.items.popitem(last=False)
            entries = [(title, f"/翻页 {token} {target}") for title, target in targets]
        entries.append(("返回主菜单", "/菜单"))
        title = {"equipment": "设备列表", "plans": "维保计划", "records": "设备记录"}[query["dataset"]]
        return card(f"{title} · 第 {page} 页", entries)

    def resolve(self, message, sender):
        if not message.startswith("/翻页"):
            return None
        self.prune()
        match = re.fullmatch(r"/翻页\s+([0-9a-f]{24})\s+([0-9]{1,5})", message)
        item = self.items.get(match[1]) if match else None
        if not item or item[1] != sender or int(match[2]) not in item[3]:
            raise ValueError("翻页入口已失效或不属于此账号，请从菜单重新查询。")
        return {**deepcopy(item[2]), "page": int(match[2])}


class CatalogCards:
    """Read-only button actions bound to the recipient and a short-lived card."""

    def __init__(self, capacity=512, ttl=86400):
        self.capacity, self.ttl = capacity, ttl
        self.items, self.latest, self.events = OrderedDict(), OrderedDict(), OrderedDict()

    def prune(self):
        for cache in (self.items, self.latest):
            for key, value in list(cache.items()):
                if value[0] <= time.monotonic():
                    del cache[key]
            while len(cache) > self.capacity:
                cache.popitem(last=False)

    def clear_latest(self, sender):
        self.latest.pop(sender, None)

    def for_result(self, sender, view):
        self.prune()
        task_id = "registry_catalog_" + secrets.token_hex(12)
        actions = {}

        def button(label, action):
            key = "open_" + str(len(actions))
            actions[key] = deepcopy(action)
            return {"text": label, "key": key}

        buttons = [button(label, action) for label, action in view["controls"]]
        more = [button(label, action) for label, action in (
            ("设备集合", {"view": "overview", "scope": "collections"}),
            ("独立设备", {"view": "overview", "scope": "standalone"}),
            ("快捷菜单", {"view": "menu"}))]
        self.items[task_id] = (time.monotonic() + self.ttl, sender, actions)
        self.latest[sender] = (time.monotonic() + self.ttl, deepcopy(view["choices"]), deepcopy(view["action"]))
        self.prune()
        return {"card_type": "button_interaction", "main_title": {"title": view["title"][:26]},
                "button_list": buttons, "action_menu": {"desc": "设备导航", "action_list": more}, "task_id": task_id}

    def resolve_click(self, frame, sender):
        self.prune()
        event = frame.get("body", {}).get("event", {})
        if not isinstance(event, dict):
            raise ValueError("无法识别这个入口，请发送 /设备 重新打开。")
        data = event.get("template_card_event", event)
        if not isinstance(data, dict):
            raise ValueError("无法识别这个入口，请发送 /设备 重新打开。")
        task_id, key = data.get("task_id"), data.get("event_key")
        item = self.items.get(task_id) if isinstance(task_id, str) else None
        if not item or item[1] != sender or not isinstance(key, str) or key not in item[2]:
            raise ValueError("目录入口已失效或不属于此账号，请发送 /设备 重新打开。")
        return deepcopy(item[2][key]), task_id

    def claim_event(self, frame, sender):
        body = frame.get("body", {})
        identity = body.get("msgid") or frame.get("headers", {}).get("req_id")
        if not identity:
            return False
        key = (sender, identity)
        if key in self.events:
            return False
        self.events[key] = True
        while len(self.events) > self.capacity:
            self.events.popitem(last=False)
        return True

    def resolve_text(self, message, sender, parse_number=None):
        phrase = re.sub(r"\s+", "", message).rstrip("。！？?!")
        if phrase in {"独立设备", "独立设备列表", "查看独立设备", "查看独立设备列表"}:
            return {"view": "overview", "scope": "standalone"}
        if phrase in {"设备集合", "设备集合列表", "查看设备集合", "查看设备集合列表"}:
            return {"view": "overview", "scope": "collections"}
        if message in ("/集合", "/独立"):
            return {"view": "overview", "scope": "collections" if message == "/集合" else "standalone"}
        self.prune()
        current = self.latest.get(sender)
        numbered = re.fullmatch(r"/?展开\s*([0-9]{1,5})", message)
        key = numbered[1] if numbered else {"主设备参数": "main", "/主设备": "main",
                                           "下一页": "next", "上一页": "previous", "/返回": "back"}.get(message)
        if key is not None:
            if not current:
                if numbered or message == "/主设备":
                    raise ValueError("请先发送 /设备 打开目录，再选择设备。")
                return None
            if key not in current[1]:
                raise ValueError("当前目录没有这个入口或已到页尾，请使用消息下方的入口。")
            return deepcopy(current[1][key])
        page = re.fullmatch(r"第?\s*([0-9一二两三四五六七八九十]+)\s*页", message)
        if current and page and parse_number and current[2].get("view") != "device":
            number = parse_number(page[1])
            if number:
                return {**deepcopy(current[2]), "page": number}
        return None


def check_reply(response):
    if isinstance(response, dict) and response.get("errcode", 0) != 0:
        raise RuntimeError("WeCom error code " + str(response["errcode"]))


async def welcome(client, frame, authorized, identity):
    fallback = HELP_TEXT if authorized else "此账号尚未获得台账访问权限。\n你的企业微信 User ID：" + identity
    body = {"msgtype": "template_card", "template_card": menu_card()} if authorized else {
        "msgtype": "text", "text": {"content": fallback}}
    try:
        # The welcome event has a five-second reply window; never wait for model or DB.
        async with asyncio.timeout(3):
            check_reply(await client.reply_welcome(frame, body))
        return True
    except Exception as exc:
        LOG.warning("Quick welcome failed (%s)", type(exc).__name__)
    if authorized:
        try:
            async with asyncio.timeout(1.5):
                check_reply(await client.reply_welcome(frame, {"msgtype": "text", "text": {"content": fallback}}))
            return True
        except Exception as exc:
            LOG.warning("Text welcome failed (%s)", type(exc).__name__)
    return False


async def reply_menu(client, frame, stream, more=False):
    try:
        check_reply(await client.reply_template_card(frame, menu_card(more)))
    except Exception as exc:
        LOG.warning("Quick menu card failed (%s)", type(exc).__name__)
        await client.reply_stream(frame, stream, HELP_TEXT, True)


async def reply_result(client, frame, stream, answer, navigation=None):
    if navigation is not None:
        try:
            check_reply(await client.reply_stream_with_card(frame, stream, answer, True, template_card=navigation))
            return
        except Exception as exc:
            LOG.warning("Query navigation card failed (%s)", type(exc).__name__)
    await client.reply_stream(frame, stream, answer, True)


async def acknowledge_click(client, frame, sender, task_id):
    updated = card("正在读取台账", [])
    updated["task_id"] = task_id
    try:
        async with asyncio.timeout(3):
            check_reply(await client.update_template_card(frame, updated, userids=[sender]))
    except Exception as exc:
        LOG.warning("Catalog acknowledgement failed (%s)", type(exc).__name__)


async def send_result(client, sender, answer, navigation):
    # Active markdown messages use a smaller payload than stream replies.
    while answer:
        encoded = answer.encode("utf-8")
        part = encoded[:3500].decode("utf-8", errors="ignore")
        check_reply(await client.send_message(sender, {"msgtype": "markdown", "markdown": {"content": part}}))
        answer = answer[len(part):]
    if navigation is not None:
        check_reply(await client.send_message(sender, {"msgtype": "template_card", "template_card": navigation}))
