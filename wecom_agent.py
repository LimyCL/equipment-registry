"""Private WeCom chat gateway for the equipment registry."""

import asyncio
import argparse
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
from threading import Event, Thread, Lock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import DB_PATH, audit, db, insert_maintenance_plan, update_maintenance_plan
from wecom_catalog import catalog_view, load_catalog
from wecom_reminder_worker import ReminderWorker
from wecom_menu import (MENU_COMMANDS, CatalogCards, QueryCards, acknowledge_click, menu_card,
                        reply_menu, reply_result, send_result, welcome)
from wecom_menu import PLAN_LIST_COMMANDS, plan_hint, usage_guide
from wecom_query import (DATASETS, enable_equipment_matching, equipment_predicate, equipment_key,
                        equipment_summary, query_registry)


LOG = logging.getLogger(__name__)
CHINA = timezone(timedelta(hours=8))
PAGE_SIZE = 10
MODEL_TIMEOUT = 60
MODEL_LOAD_TIMEOUT = 150
MODEL_CONTEXT = 4096
MODEL_OUTPUT_TOKENS = 256
ROUTER_VERSION = "structured-json-v2"
AGENT_RELEASE = "wecom-recovery-v1"
DEVICE_SNAPSHOT_FIELDS = ("id", "name", "code", "asset_number", "serial_number", "model", "location",
                          "manufacturer", "voltage", "current", "power", "owner", "status")
DEVICE_SNAPSHOT_SELECT = ", ".join("e." + field for field in DEVICE_SNAPSHOT_FIELDS)

def enum(*values):
    return {"type": "string", "enum": list(values)}


def tool(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties,
                           "required": required, "additionalProperties": False}}}


FIELD_NAMES = sorted({key for dataset in DATASETS.values() for key in dataset.fields})
STRING = {"type": "string"}
INTEGER = {"type": "integer"}
TOOLS = [
    tool("query_catalog", "按网页设备组织方式查看或统计设备目录；独立设备不是分类字段。", {
        "scope": enum("all", "standalone", "collections"), "mode": enum("list", "count"), "page": INTEGER,
    }, ["scope", "mode"]),
    tool("query_registry", "查询、计数、分组统计或查看企业设备、维保计划和记录详情。", {
        "dataset": enum(*DATASETS), "mode": enum("list", "count", "group", "detail"),
        "filters": {"type": "array", "maxItems": 10, "items": {"type": "object", "required": ["field", "op", "value"],
                    "additionalProperties": False,
                    "properties": {"field": enum("equipment", *FIELD_NAMES),
                                   "op": enum("contains", "eq", "ne", "gt", "gte", "lt", "lte"), "value": STRING}}},
        "fields": {"type": "array", "items": STRING, "description": "指定显示的字段或自定义参数名称，仅在明确点名字段时使用"},
        "group_by": enum(*FIELD_NAMES), "sort_by": enum(*FIELD_NAMES), "direction": enum("asc", "desc"),
        "page": INTEGER, "pick_first": {"type": "boolean", "description": "明确要求最新一条记录时设 true，并按 event_date 降序"},
    }, ["dataset", "mode"]),
    tool("prepare_plan_change", "准备新增、停用或改期维保计划，返回需用户确认的预览。", {
        "action": enum("create", "pause", "reschedule"), "equipment": STRING, "location": STRING,
        "title": STRING, "due": {"type": "string", "description": "新增到期日，或用于查找旧计划的原到期日"},
        "new_due": {"type": "string", "description": "改期后的到期日"}, "cycle": INTEGER, "reminder": INTEGER,
    }, ["action", "equipment"]),
    tool("ask_user", "缺少必要信息、用户问能力范围或需要澄清时回应。", {"question": STRING}, ["question"]),
]


TOOL_DEFINITIONS = {item["function"]["name"]: item["function"] for item in TOOLS}


def object_schema(properties, required):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def build_action_schema():
    query = TOOL_DEFINITIONS["query_registry"]["parameters"]["properties"]
    common = {key: value for key, value in query.items() if key != "group_by"}
    common.update(filters={"$ref": "#/$defs/filters"}, fields={"$ref": "#/$defs/fields"},
                  sort_by={"$ref": "#/$defs/field"}, mode=enum("list", "count", "detail"))
    grouped = {key: common[key] for key in ("dataset", "filters", "page")}
    grouped.update(mode=enum("group"), group_by={"$ref": "#/$defs/field"})
    plan = TOOL_DEFINITIONS["prepare_plan_change"]["parameters"]["properties"]
    changes = []
    for action, keys, required in (
        ("create", ("equipment", "location", "title", "due", "cycle", "reminder"), ("equipment", "title", "due")),
        ("pause", ("equipment", "location", "title", "due"), ("equipment", "title")),
        ("reschedule", ("equipment", "location", "title", "due", "new_due"), ("equipment", "title", "new_due")),
    ):
        properties = {"action": enum(action), **{key: plan[key] for key in keys}}
        for key in required:
            properties[key] = {**properties[key], "minLength": 1, "maxLength": 120}
        if action == "create":
            properties.update(cycle={"type": "integer", "minimum": 1, "maximum": 3650},
                              reminder={"type": "integer", "minimum": 0, "maximum": 365})
        changes.append(object_schema(properties, ["action", *required]))
    operations = {
        "query_catalog": TOOL_DEFINITIONS["query_catalog"]["parameters"],
        "query_registry": {"anyOf": [object_schema(common, ["dataset", "mode"]),
                                      object_schema(grouped, ["dataset", "mode", "group_by"])]},
        "prepare_plan_change": {"anyOf": changes},
        "ask_user": object_schema({"question": {"type": "string", "minLength": 1, "maxLength": 80}}, ["question"]),
    }
    return {"$defs": {"filters": query["filters"], "fields": query["fields"], "field": enum(*FIELD_NAMES)},
            "anyOf": [object_schema({"tool": enum(name), "args": args}, ["tool", "args"])
                      for name, args in operations.items()]}


ACTION_SCHEMA = build_action_schema()


class ModelResponseError(ValueError):
    """An incomplete or unsupported model action must never reach the executor."""


def parse_model_action(result):
    if not isinstance(result, dict) or result.get("done") is not True:
        raise ModelResponseError("incomplete_response")
    if result.get("done_reason") == "length":
        raise ModelResponseError("output_token_limit")
    message = result.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ModelResponseError("missing_json_content")
    try:
        action = json.loads(content)
    except ValueError:
        raise ModelResponseError("invalid_json") from None
    if not isinstance(action, dict) or set(action) != {"tool", "args"}:
        raise ModelResponseError("invalid_action_envelope")
    name, args = action["tool"], action["args"]
    if not isinstance(name, str) or name not in TOOL_DEFINITIONS or not isinstance(args, dict):
        raise ModelResponseError("unknown_action")
    parameters = TOOL_DEFINITIONS[name]["parameters"]
    if set(args) - set(parameters["properties"]) or not set(parameters["required"]) <= set(args):
        raise ModelResponseError("invalid_action_arguments")
    validate_action(name, args)
    return name, args


def validate_action(name, args):
    if name == "query_catalog":
        if args.get("scope") not in ("all", "standalone", "collections") or args.get("mode") not in ("list", "count"):
            raise ModelResponseError("invalid_catalog_scope")
        if "page" in args and (type(args["page"]) is not int or not 1 <= args["page"] <= 10000):
            raise ModelResponseError("invalid_catalog_page")
        return
    if name == "query_registry":
        dataset, mode = args.get("dataset"), args.get("mode")
        if not isinstance(dataset, str) or dataset not in DATASETS or mode not in ("list", "count", "detail", "group"):
            raise ModelResponseError("invalid_query_operation")
        if mode == "group":
            group = args.get("group_by")
            if not isinstance(group, str) or group not in DATASETS[dataset].fields or group in ("equipment_id", "content", "notes"):
                raise ModelResponseError("invalid_group_field")
        elif "group_by" in args:
            raise ModelResponseError("group_field_requires_group_mode")
    elif name == "prepare_plan_change":
        action = args.get("action")
        if action not in ("create", "pause", "reschedule"):
            raise ModelResponseError("invalid_plan_action")
        required = ["equipment", "title"]
        if action == "create":
            required.append("due")
        if action == "reschedule":
            required.append("new_due")
        if any(not isinstance(args.get(key), str) or not args[key].strip() for key in required):
            raise ModelResponseError("missing_plan_fields")
        if action != "create" and ("cycle" in args or "reminder" in args):
            raise ModelResponseError("unrelated_plan_fields")
        if action != "reschedule" and "new_due" in args:
            raise ModelResponseError("unexpected_new_due")
        for key in ("due", "new_due"):
            if key in args:
                try:
                    iso_day(args[key])
                except (TypeError, ValueError):
                    raise ModelResponseError("invalid_plan_date") from None
        for key, low, high in (("cycle", 1, 3650), ("reminder", 0, 365)):
            if key in args and (type(args[key]) is not int or not low <= args[key] <= high):
                raise ModelResponseError("invalid_plan_number")
    elif name == "ask_user":
        question = args.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > 80:
            raise ModelResponseError("invalid_clarification")


def simple_number(value):
    if re.fullmatch(r"[0-9]{1,5}", value):
        return int(value)
    digits = dict(zip("一二两三四五六七八九", (1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
    if value in digits:
        return digits[value]
    if re.fullmatch(r"[一二两三四五六七八九]?十[一二两三四五六七八九]?", value):
        left, right = value.split("十")
        return digits.get(left, 1) * 10 + digits.get(right, 0)
    return None


def quick_query(message, previous, today):
    phrase = re.sub(r"\s+", "", message).rstrip("。！？?!")
    page_match = re.fullmatch(r"(/设备|/维保)?(?:第)?([0-9一二两三四五六七八九十]+)(页)?", phrase)
    if phrase in ("下一页", "上一页") or (page_match and (page_match[1] or page_match[3])):
        command = page_match[1] if page_match else None
        if command:
            base = shortcut(command, today)
            query = previous if previous and previous["dataset"] == base["dataset"] else base
        else:
            if not previous:
                raise ValueError("请先发 /设备 或 /维保，再翻页。")
            query = previous
        if page_match:
            page = simple_number(page_match[2])
            if not page:
                raise ValueError("请输入有效页码，例如「第 2 页」。")
        else:
            page = max(1, query.get("page", 1) + (1 if phrase == "下一页" else -1))
        return {**query, "page": page, "mode": "group" if query.get("mode") == "group" else "list"}
    return shortcut(phrase, today)


def shortcut(command, today):
    if command == "/设备":
        return {"dataset": "equipment", "mode": "list"}
    if command in ("/计划", "保养计划", "维保计划", "全部保养计划", "全部维保计划"):
        return {"dataset": "plans", "mode": "list"}
    if command in ("/未来计划", "未来保养计划", "未来维保计划"):
        return {"dataset": "plans", "mode": "list", "filters": [
            {"field": "active", "op": "eq", "value": "true"},
            {"field": "due_date", "op": "gte", "value": today.isoformat()},
        ]}
    if command == "/维保":
        return {"dataset": "plans", "mode": "list", "filters": [
            {"field": "active", "op": "eq", "value": "true"},
            {"field": "due_date", "op": "gte", "value": today.isoformat()},
            {"field": "due_date", "op": "lte", "value": (today + timedelta(days=13)).isoformat()},
        ]}
    if command in ("/今日", "/逾期"):
        return {"dataset": "plans", "mode": "list", "filters": [
            {"field": "active", "op": "eq", "value": "true"},
            {"field": "due_date", "op": "eq" if command == "/今日" else "lt", "value": today.isoformat()},
        ]}
    return None


def ollama_chat(model_url, payload, timeout):
    if os.getenv("MODEL_PROVIDER", "ollama") == "deepseek":
        from wecom_deepseek import chat
        return chat(payload, timeout)
    request = Request(model_url.rstrip("/") + "/api/chat", data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def model_request(model):
    return {"model": model, "stream": False, "keep_alive": -1, "options": {"num_ctx": MODEL_CONTEXT}}


def preload_model(model_url, model):
    started = time.monotonic()
    response = ollama_chat(model_url, model_request(model), MODEL_LOAD_TIMEOUT)
    if response.get("done") is not True:
        raise ValueError("Ollama did not finish loading the model")
    LOG.info("Ollama %s preloaded in %.1fs", model, time.monotonic() - started)


def interpret(model_url, model, history, today, previous=None, focus=None, current=None):
    if current:
        return interpret_draft(model_url, model, history, today, previous, focus, current)
    instructions = (
        f"你是企业设备台账请求解析器。北京时间今天是 {today}。"
        "只输出一个符合 schema 的精简 JSON 对象，包含 tool 和 args。不要解释、推理、Markdown 或输出实际查询结果。"
        "tool 必须选 query_catalog、query_registry、prepare_plan_change 或 ask_user。args 只填本次需要的参数，省略无关可选字段。"
        "独立设备、设备集合是网页目录组织方式，不是category设备分类。"
        "独立设备列表或数量用query_catalog，scope=standalone；集合用scope=collections；总目录用scope=all，mode为list或count。"
        "禁止将独立设备或设备集合填入category过滤。目录工具不支持地点等附加筛选，需要此类组合条件时先澄清，不得忽略条件。"
        "查询选择对象和操作，清单=list、多少=count、分别/按项汇总=group、参数或指定字段=detail。"
        "一个总数才是count；按房间/位置/分类分别统计必须group，并设置group_by，不可用count。"
        "设备编号、名称、序列号或后台设备ID都可填equipment；优先用完整序列号/编号定位，不能只用同名设备名称。不要要求用户抄写后台ID。"
        "地点用location。筛选数组各项是AND关系。"
        "保留用户给出的全部具体条件：规格和设备类别同时出现时拆成两个equipment contains条件，不得只留规格。"
        "位置条件只能是用户提供的具体值，如301或2楼；房间、位置、各处等泛称是分组维度，不是筛选值。"
        "记录类型 type：说明书=manual、故障=fault、解决方案=solution、保养/维保=maintenance、反馈=feedback、其他=other。"
        "查询某类记录必须给出type eq对应值，不得只按设备名称查询所有记录。标题含保养不等于保养类型。"
        "记录状态status与type是独立维度：归档=archived、已解决=resolved、待处理=open、跟踪中=tracking。"
        "已归档的保养记录应同时type=maintenance和status=archived；其他记录用type=other，不是全部记录。"
        "查询保养记录不自动排除归档；仅用户指定状态时筛选status。查全部记录才可不筛选type。"
        "设备状态 running、standby、repair、retired；记录状态 open、tracking、resolved、archived。"
        "维保计划用 plans，日期字段 due_date，历史记录日期用 event_date。最新一条故障详情用 records/detail、按 event_date 降序、pick_first=true。"
        "plans没有type或status字段，不要给保养计划添加type=maintenance；那只适用于历史保养记录。"
        "没有指定时间的保养计划清单不限制日期；未来计划只设置due_date>=今天，不擅自限制两周。"
        "日期用 YYYY-MM-DD，范围用 gte 和 lte；‘逾期’是 active=true 且 due_date<今天。"
        "未来到期/待办/逾期计划必须过滤active=true；只查停用计划时用active=false，明确要求全部状态才省略。"
        "只在用户明确追问时沿用上一次筛选；提及那台且有当前设备时可用 equipment_id 精确过滤。"
        "新增/改期/停用选择 prepare_plan_change，必须提取equipment、title和必要日期；缺任何必填信息选择ask_user追问，不编造。"
        "计划变更可用设备名称加location地点定位，没有序列号也可以；用户提到101室等地点时必须单独填location，不拼入equipment。"
        "设备重名或没有序列号时优先请用户补充台账地点，不强制要求序列号。补充地点属于对上次未执行操作的澄清，保留原计划标题和日期，不能猜测地点。"
        "新增必填due；改期必填new_due。未提及原到期日不要输出due。未指定周期/提醒天数不要输出cycle/reminder，绝不填0占位。"
        "台账仅支持日期，不支持小时分钟。用户要求具体时刻时用ask_user说明限制并询问是否接受仅按日期，不得悄悄忽略时间。"
        "上轮操作若因多台匹配未执行，用户补充序列号/编号或点击设备参数后沿用原计划内容重新准备操作，但仍需确认后执行。"
        "问候或能力说明用 ask_user，question 简短回答且不超过80字，不要求用户记固定命令。"
        "读取结果由系统直接回复，禁止自行推测数据。"
        '\n例：显示设备列表 -> {"tool":"query_registry","args":{"dataset":"equipment","mode":"list"}}'
        '\n例：统计空压机数量 -> {"tool":"query_registry","args":{"dataset":"equipment","mode":"count",'
        '"filters":[{"field":"equipment","op":"contains","value":"空压机"}]}}'
        '\n例：各位置分别有几台风机 -> {"tool":"query_registry","args":{"dataset":"equipment","mode":"group",'
        '"group_by":"location","filters":[{"field":"equipment","op":"contains","value":"风机"}]}}'
        '\n例：你好 -> {"tool":"ask_user","args":{"question":"你好，可以帮你查设备、参数和维保计划，也可以准备计划变更。"}}'
        "\nJSON schema：" + json.dumps(ACTION_SCHEMA, ensure_ascii=False, separators=(",", ":"))
    )
    instructions += "\n各数据集允许的字段（equipment为通用设备匹配筛选）：" + json.dumps(
        {key: ["equipment", *dataset.fields] for key, dataset in DATASETS.items()}, ensure_ascii=False)
    if previous:
        instructions += "\n上次查询条件（仅供上下文）：" + json.dumps(previous, ensure_ascii=False)
    if focus:
        instructions += "\n上次唯一定位的设备标识：" + json.dumps(focus)
    payload = model_request(model)
    payload.update(think=False, format=ACTION_SCHEMA,
                   messages=[{"role": "system", "content": instructions + "\n/no_think"}, *history])
    payload["options"].update(temperature=0, num_predict=MODEL_OUTPUT_TOKENS)
    result = ollama_chat(model_url, payload, MODEL_TIMEOUT)
    if not isinstance(result, dict):
        raise ModelResponseError("invalid_response_type")
    LOG.info("Model %s [%s]: load %.2fs, prompt %.2fs, generation %.2fs, %s output tokens, done=%s", model, ROUTER_VERSION,
             *(result.get(field, 0) / 1e9 for field in ("load_duration", "prompt_eval_duration", "eval_duration")),
             result.get("eval_count", 0), result.get("done_reason"))
    name, args = parse_model_action(result)
    if name == "query_registry":
        args = record_scope(args, history[-1]["content"])
    return name, args


def record_scope(args, message):
    """Protect explicit record categories without treating title keywords as types."""
    if args.get("dataset") != "records" or not message:
        return args
    types = {"保养": "maintenance", "维保": "maintenance", "维护": "maintenance", "故障": "fault",
             "说明书": "manual", "解决方案": "solution", "反馈": "feedback", "其他": "other"}
    states = {"归档": "archived", "已解决": "resolved", "待处理": "open", "跟踪中": "tracking"}
    # Leave quoted/title searches to the model; their words describe content, not categories.
    if re.search(r"标题|名称|关键词|包含|含有|叫做|[「『“\"']", message):
        return args
    required = {}
    for field, labels in (("type", types), ("status", states)):
        values = set()
        for label, value in labels.items():
            pattern = (re.escape(label) + r"(?:的)?记录|(?:类型|分类)\s*(?:是|为|[:：])?\s*" + re.escape(label)
                       if field == "type" else re.escape(label))
            if re.search(pattern, message):
                values.add(value)
        if len(values) > 1 or (values and re.search(r"不要|不含|排除|除了|非|未归档|未解决", message)):
            raise ModelResponseError("record_scope_requires_clarification")
        if values:
            required[field] = values.pop()
    filters = [dict(item) for item in args.get("filters", [])]
    for field, value in required.items():
        existing = [item for item in filters if item.get("field") == field]
        if existing and any(item.get("op") != "eq" or item.get("value") != value for item in existing):
            raise ModelResponseError("record_scope_mismatch")
        if not existing:
            filters.append({"field": field, "op": "eq", "value": value})
    if len(filters) > 10:
        raise ModelResponseError("too_many_record_filters")
    return {**args, "filters": filters}


def bounded(value, low, high, default):
    if value is None:
        return default
    if type(value) is not int or not low <= value <= high:
        raise ValueError("数字超出允许范围，请核对页码、周期或提前提醒天数。")
    return value


def text_field(value, limit=120):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError("字段格式或长度不正确，请简化后重试。")
    return " ".join(value.split())


def iso_day(value):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("请提供明确日期，格式为 YYYY-MM-DD。")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError("日期无效，请核对后重试。") from None


def display(value):
    return str(value if value is not None else "").translate(str.maketrans("<>@[]`*_", "＜＞＠［］｀＊＿")).replace("\n", " ")[:100]


def initialize(conn):
    conn.execute("SELECT id FROM maintenance_plans LIMIT 1")
    conn.execute("""CREATE TABLE IF NOT EXISTS wecom_agent_pending (
        code TEXT PRIMARY KEY, sender TEXT NOT NULL, expires REAL NOT NULL,
        draft TEXT NOT NULL, result TEXT
    )""")


def device_label(row):
    item = dict(row)
    parts = [display(item["name"])]
    for key, label in (("serial_number", "序列号"),):
        if item.get(key):
            parts.append(label + "：" + display(item[key]))
    if not item.get("serial_number"):
        parts.append("序列号：未登记")
    return " | ".join(parts)


def location_key(value):
    key = equipment_key(value)
    return re.sub(r"^(\d+)(?:室|房间|房)$", r"\1", key)


class DeviceClarification(ValueError):
    def __init__(self, message, action=None):
        super().__init__(message)
        self.action = action


def explicit_room(message):
    rooms = set(re.findall(r"(?<![0-9a-z])([0-9]+(?:室|房间|房))(?![0-9])", equipment_key(message)))
    keys = {location_key(room) for room in rooms}
    if len(keys) > 1:
        raise ValueError("请求中有多个房间，请一次指定一台设备的地点。")
    return next(iter(rooms), "")


def location_reply(message):
    phrase = equipment_key(message).rstrip("。！!，,")
    match = re.fullmatch(r"(?:地点是|地点[:：]|在|是)?([0-9]+(?:室|房间|房|楼))", phrase)
    return match[1] if match else None


def get_device(conn, term, location):
    if not term:
        raise ValueError("请提供设备名称、编号或序列号。")
    enable_equipment_matching(conn)
    conn.create_function("registry_location_key", 1, location_key, deterministic=True)
    matches = []
    for op in ("eq", "contains"):
        clause, params = equipment_predicate(term, op)
        matches = conn.execute(f"SELECT {DEVICE_SNAPSHOT_SELECT} FROM equipment e WHERE {clause} "
                               "AND (? = '' OR registry_location_key(e.location) = registry_location_key(?)) "
                               "ORDER BY e.name COLLATE NOCASE, e.code, e.asset_number, e.serial_number, e.id LIMIT 11",
                               (*params, location, location)).fetchall()
        if matches:
            break
    if not matches:
        raise DeviceClarification("没有找到对应设备，请核对设备名称及台账中的完整地点，也可以提供序列号。")
    if len(matches) > 1:
        candidates = "\n\n".join(equipment_summary(row, index) for index, row in enumerate(matches[:5], 1))
        count = "超过10" if len(matches) == 11 else str(len(matches))
        raise DeviceClarification(f"匹配到{count}台设备，本次尚未提交计划。没有序列号可以补充完整地点；同一地点仍有同名设备时，请从设备目录打开目标设备参数后继续，或提供序列号。\n"
                         + candidates + ("\n这里只显示前5台，可先查询设备列表继续翻页。" if len(matches) > 5 else ""))
    return matches[0]


def stage_change(conn, sender, task, action, term):
    device = get_device(conn, term, action.get("location", ""))
    if not str(device["serial_number"] or "").strip() and not action.get("location", "").strip():
        raise DeviceClarification("这台设备未登记序列号，请补充确认台账中的地点后再准备计划。台账地点："
                         + display(device["location"] or "未登记，请先在网页补充地点"))
    target = device_label(device)
    target += f" | 地点：{display(device['location'] or '未登记')}"
    title, due = action.get("title", ""), action.get("due", "")
    if due:
        iso_day(due)
    if task == "create":
        if not title or not due:
            raise ValueError("新增维保需要计划名称和到期日期，请补充后重试。")
        cycle = bounded(action.get("cycle"), 1, 3650, 90)
        reminder = bounded(action.get("reminder"), 0, 365, 7)
        draft = {"task": task, "device": dict(device), "payload": {
            "title": title, "next_due_date": due, "cycle_days": cycle, "reminder_days": reminder}}
        summary = f"新增：{target} | {display(title)} | {due} | 周期 {cycle} 天 | 提前 {reminder} 天"
    else:
        matches = conn.execute("""SELECT id, title, next_due_date, updated_at FROM maintenance_plans
            WHERE equipment_id = ? AND active = 1 AND (? = '' OR title = ?)
              AND (? = '' OR next_due_date = ?) ORDER BY next_due_date, id LIMIT 11""",
            (device["id"], title, title, due, due)).fetchall()
        if not matches:
            raise ValueError("找不到符合条件的启用计划。")
        if len(matches) != 1:
            options = "\n".join(f"{row['next_due_date']} | {display(row['title'])}" for row in matches[:10])
            raise ValueError("匹配了多条计划，请补充准确的计划名称和到期日。\n" + options)
        plan = matches[0]
        draft = {"task": task, "device": dict(device), "plan": dict(plan)}
        if task == "reschedule":
            new_due = action.get("new_due", "")
            if not new_due:
                raise ValueError("请提供改期后的日期。")
            iso_day(new_due)
            draft["new_due"] = new_due
            summary = f"改期：{target} | {display(plan['title'])} | {plan['next_due_date']} → {new_due}"
        else:
            summary = f"停用：{target} | {display(plan['title'])} | {plan['next_due_date']}"
    code = secrets.token_hex(5)
    draft["action"] = {key: value for key, value in {**action, "action": task, "equipment": term}.items()
                       if value is not None and value != ""}
    conn.execute("DELETE FROM wecom_agent_pending WHERE expires < ?", (time.time(),))
    conn.execute("INSERT INTO wecom_agent_pending VALUES (?, ?, ?, ?, NULL)",
                 (code, sender, time.time() + 600, json.dumps(draft)))
    precision = "\n日期精度：按天，不包含小时/分钟的定时提醒。" if task in ("create", "reschedule") else ""
    return f"请核对操作\n{summary}{precision}\n十分钟内回复「确认」执行，或回复「放弃」。也可继续修改这份草稿。\n操作编号：{code}（有多条待确认时使用）"


def confirm(conn, sender, code, abandon, begin=True):
    if begin:
        conn.execute("BEGIN IMMEDIATE")
    pending = conn.execute("SELECT * FROM wecom_agent_pending WHERE code = ? AND sender = ? AND expires >= ?",
                           (code, sender, time.time())).fetchone()
    if not pending:
        return "找不到有效的确认请求，请重新提交。"
    if pending["result"]:
        return pending["result"]
    if abandon:
        result = "已放弃操作。"
    else:
        draft = json.loads(pending["draft"])
        device = draft["device"]
        current_device = conn.execute(f"SELECT {DEVICE_SNAPSHOT_SELECT} FROM equipment e WHERE e.id = ?", (device["id"],)).fetchone()
        if not current_device or any(current_device[key] != value for key, value in device.items()):
            raise ValueError("设备已变化，请重新发起操作。")
        actor = f"wecom:{sender}"
        if draft["task"] == "create":
            item = insert_maintenance_plan(conn, device["id"], draft["payload"], actor)
            verb, label = "create", "已新增"
        else:
            previous = draft["plan"]
            current = conn.execute("""SELECT id, title, next_due_date, updated_at FROM maintenance_plans
                WHERE id = ? AND active = 1""", (previous["id"],)).fetchone()
            if not current or dict(current) != previous:
                raise ValueError("计划已变化，请重新查询后操作。")
            if draft["task"] == "reschedule":
                item = update_maintenance_plan(conn, previous["id"], {"next_due_date": draft["new_due"]}, actor)
                verb, label = "update", "已改期"
            else:
                item = update_maintenance_plan(conn, previous["id"], {"active": False}, actor)
                verb, label = "pause", "已停用"
        audit(conn, verb, "maintenance_plan", item["id"], actor)
        result = f"{label}：{device_label(device)} | {display(item['title'])} | {item['next_due_date']}。网页刷新后可查看。"
    conn.execute("UPDATE wecom_agent_pending SET result = ? WHERE code = ?", (result, code))
    return result


def has_time_of_day(message):
    return bool(re.search(r"(?<!\d)(?:[01]?\d|2[0-3])[:：][0-5]\d(?!\d)|"
                          r"(?:\d{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*(?:点|时)(?!间)|"
                          r"凌晨|早上|上午|中午|下午|傍晚|晚上|夜里", message))


def execute_tool(name, args, sender, request_text="", page_info=None):
    if name == "revise_plan_draft":
        return revise_draft(sender, args, request_text), None
    validate_action(name, args)
    if name == "ask_user":
        return display(text_field(args.get("question", ""), 250)) or "请补充要查询的内容。", None
    if name == "prepare_plan_change" and args.get("action") in ("create", "reschedule") and has_time_of_day(request_text):
        raise ValueError("当前台账仅支持按日期的维保计划，不能保存或按具体时刻提醒。本次未创建或修改计划。是否改为只按日期安排？")
    with closing(db()) as conn, conn:
        if name == "query_catalog":
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")
            scope = args["scope"]
            if args["mode"] == "count":
                blocks = load_catalog(conn)
                selected = [block for block in blocks if scope == "all" or
                            (block["relation"] == "standalone") == (scope == "standalone")]
                total = sum(len(block["members"]) for block in selected)
                label = {"all": "设备目录", "standalone": "独立设备", "collections": "设备集合"}[scope]
                return f"{label}：共 {len(selected)} {'台' if scope == 'standalone' else '项'}，包含实际设备 {total} 台。", None
            answer, focus, view = catalog_view(conn, {"view": "overview", "scope": scope, "page": args.get("page", 1)})
            if page_info is not None:
                page_info.clear()
                page_info["catalog"] = view
            return answer, focus
        if name == "query_registry":
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")
            if (args.get("dataset") == "equipment" and args.get("mode") == "list"
                    and not any(args.get(key) for key in ("filters", "fields", "sort_by"))):
                answer, focus, view = catalog_view(conn, {"view": "overview", "page": args.get("page", 1)})
                if page_info is not None:
                    page_info.clear()
                    page_info["catalog"] = view
                return answer, focus
            return query_registry(conn, args, page_info=page_info)
        if name != "prepare_plan_change" or args.get("action") not in ("create", "pause", "reschedule"):
            raise ValueError("暂不支持这个操作。")
        change = {key: text_field(args.get(key, "")) for key in ("equipment", "location", "title", "due", "new_due")}
        change.update(cycle=args.get("cycle"), reminder=args.get("reminder"))
        room = explicit_room(request_text)
        if room:
            # Preserve a more specific model location only when it contains the explicit room.
            if not change["location"] or location_key(change["location"]) != location_key(room):
                if not change["location"] or equipment_key(room) not in equipment_key(change["location"]):
                    change["location"] = room
        try:
            return stage_change(conn, sender, args["action"], change, change["equipment"]), None
        except DeviceClarification as exc:
            exc.action = {**args, "location": change["location"]}
            raise


def execute_confirmation(sender, code, abandon):
    with closing(db()) as conn, conn:
        if not code:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("""SELECT code FROM wecom_agent_pending
                WHERE sender=? AND expires>=? AND result IS NULL LIMIT 2""",
                (sender, time.time())).fetchall()
            if not rows:
                return "没有有效的待确认操作，可能已处理或已超过十分钟。请重新发起并核对预览。"
            if len(rows) != 1:
                return "你有多条待确认操作。请在目标预览中找到确认码，回复「确认 确认码」或「放弃 确认码」，本次未执行。"
            return confirm(conn, sender, rows[0]["code"], abandon, begin=False)
        return confirm(conn, sender, code, abandon)


def current_draft(sender):
    with closing(db()) as conn:
        rows = conn.execute("""SELECT code,draft FROM wecom_agent_pending
            WHERE sender=? AND expires>=? AND result IS NULL LIMIT 2""", (sender, time.time())).fetchall()
        if len(rows) != 1:
            return None
        draft = json.loads(rows[0]["draft"])
        if not draft.get("action"):
            return None
        return {"code": rows[0]["code"], "action": draft["action"], "device": device_label(draft["device"]),
                "location": draft["device"].get("location", "")}


def interpret_draft(model_url, model, history, today, previous, focus, current):
    properties = {key: {"type": "string"} for key in ("equipment", "location", "title", "due", "new_due")}
    properties.update({key: {"type": "integer"} for key in ("cycle", "reminder")})
    schema = {"type": "object", "additionalProperties": False, "required": ["intent", "patch"],
              "properties": {"intent": {"enum": ["edit", "other"]}, "patch": {
                  "type": "object", "additionalProperties": False, "properties": properties}}}
    prompt = (f"今天{today}。用户有一份尚未提交的计划草稿：{json.dumps(current, ensure_ascii=False)}。"
              "判断最新消息是否修改这份草稿。修改用edit，patch只填写用户本次明确要求修改的字段。"
              "提前几天=reminder；每几天一次=cycle；日期用YYYY-MM-DD。未提及字段不得输出，不得填默认值。"
              "仅补充地点也是edit。查询、闲聊、明确新增另一份计划用other，patch为空。"
              "确认或放弃不通过此工具执行，用other。只输出JSON，不解释。")
    payload = model_request(model)
    payload.update(think=False, format=schema, messages=[{"role": "system", "content": prompt}, history[-1]])
    payload["options"].update(temperature=0, num_predict=MODEL_OUTPUT_TOKENS)
    response = ollama_chat(model_url, payload, MODEL_TIMEOUT)
    if not response.get("done") or response.get("done_reason") == "length":
        raise ModelResponseError("incomplete_draft_patch")
    try:
        result = json.loads(response["message"]["content"])
    except (KeyError, TypeError, ValueError):
        raise ModelResponseError("invalid_draft_patch") from None
    if not isinstance(result, dict):
        raise ModelResponseError("invalid_draft_patch")
    if result.get("intent") == "other":
        return interpret(model_url, model, history, today, previous, focus)
    patch = result.get("patch")
    if result.get("intent") != "edit" or not isinstance(patch, dict) or not patch or set(patch) - set(properties):
        raise ModelResponseError("invalid_draft_patch")
    return "revise_plan_draft", {"code": current["code"], "patch": patch}


def revise_draft(sender, args, request_text):
    patch = args.get("patch", {})
    if not isinstance(patch, dict) or not patch or set(patch) - {"equipment", "location", "title", "due", "new_due", "cycle", "reminder"}:
        raise ValueError("修改内容无效，原草稿未改变。")
    if has_time_of_day(request_text):
        raise ValueError("当前计划仅支持日期，原草稿未改变。")
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""SELECT draft FROM wecom_agent_pending
            WHERE code=? AND sender=? AND result IS NULL AND expires>=?""",
            (args.get("code"), sender, time.time())).fetchone()
        if not row:
            raise ValueError("草稿已过期、已提交或已更新，请查看最新预览或重新发起。")
        original = json.loads(row["draft"])
        action = {**original["action"], **patch}
        validate_action("prepare_plan_change", action)
        # Bind parameter-only edits to the previously selected device, not a fresh name search.
        term = action["equipment"] if set(patch) & {"equipment", "location"} else original["device"]["id"]
        if not set(patch) & {"equipment", "location"}:
            current_device = conn.execute(f"SELECT {DEVICE_SNAPSHOT_SELECT} FROM equipment e WHERE e.id=?", (term,)).fetchone()
            if not current_device or dict(current_device) != original["device"]:
                raise ValueError("设备已变化，请重新选择设备。")
        action.setdefault("location", original["device"].get("location", ""))
        answer = stage_change(conn, sender, action["action"], action, term)
        conn.execute("UPDATE wecom_agent_pending SET result=? WHERE code=? AND sender=?",
                     ("此预览已被更新，不能再执行，请核对最新预览。", args["code"], sender))
        return "草稿已更新，尚未写入计划。\n" + answer


def execute_catalog(action):
    with closing(db()) as conn, conn:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        return catalog_view(conn, action)


class ConnectionWatch:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.since = clock()
        self.lock = Lock()

    def offline(self, *_):
        with self.lock:
            if self.since is None:
                self.since = self.clock()
                LOG.warning("WeCom offline; waiting for SDK reconnect")

    def authenticated(self):
        with self.lock:
            if self.since is not None:
                LOG.info("WeCom online; authentication completed after %.1fs", self.clock() - self.since)
            self.since = None

    def expired(self, connected):
        if not connected:
            self.offline()
        with self.lock:
            return self.since is not None and self.clock() - self.since >= 180

    def run(self, client, stop, terminate=os._exit):
        while not stop.wait(5):
            if self.expired(client.is_connected):
                LOG.error("WeCom offline for 180s; exiting for Docker restart (75)")
                terminate(75)
                return


def main():
    from aibot import WSClient, WSClientOptions, generate_req_id

    if not DB_PATH.is_file():
        raise SystemExit("Registry database is missing. Check the shared data volume.")
    logging.basicConfig(level=logging.INFO)
    client = WSClient(WSClientOptions(bot_id=os.environ["WECOM_AGENT_BOT_ID"],
                                      secret=os.environ["WECOM_AGENT_SECRET"], max_reconnect_attempts=-1))
    allowed = {part.strip() for part in os.getenv("WECOM_AGENT_USERS", "").split(",") if part.strip()}
    reminders = ReminderWorker(DB_PATH, client, allowed)
    model_url = os.getenv("OLLAMA_URL", "http://host.docker.internal:11434")
    provider = os.getenv("MODEL_PROVIDER", "ollama")
    if provider not in ("ollama", "deepseek"):
        raise SystemExit("MODEL_PROVIDER must be ollama or deepseek")
    if provider == "deepseek" and not os.getenv("DEEPSEEK_API_KEY", "").strip():
        raise SystemExit("DEEPSEEK_API_KEY is missing")
    model = os.getenv("DEEPSEEK_MODEL", "deepseek-flash") if provider == "deepseek" else os.getenv("OLLAMA_MODEL", "qwen3:4b")
    LOG.info("Model provider=%s", provider)
    LOG.info("Agent release=%s router=%s model=%s timeout=%ss", AGENT_RELEASE, ROUTER_VERSION, model, MODEL_TIMEOUT)
    history = {}
    queries = {}
    focused = {}
    pending_locations = {}
    busy = set()
    cards = QueryCards()
    catalog_cards = CatalogCards()
    welcome_events = {}
    preload_done = Event()
    with closing(db()) as conn, conn:
        initialize(conn)

    def start_preload():
        if provider == "deepseek":
            preload_done.set()
            return
        preload_done.clear()

        def load():
            try:
                LOG.info("Preloading Ollama %s", model)
                preload_model(model_url, model)
            except (OSError, ValueError, HTTPException) as exc:
                LOG.warning("Ollama preload failed (%s)", type(exc).__name__)
            finally:
                preload_done.set()

        Thread(target=load, name="ollama-preload", daemon=True).start()

    watch = ConnectionWatch()
    watch_stop = Event()
    client.on("disconnected")(watch.offline)
    client.on("reconnecting")(watch.offline)

    @client.on("error")
    def sdk_error(error):
        # pyee re-raises an unhandled error event, interrupting the SDK reconnect path.
        LOG.warning("WeCom SDK error: %s", type(error).__name__)

    @client.on("authenticated")
    def authenticated():
        watch.authenticated()
        LOG.info("WeCom agent connected; %s users authorized", len(allowed))
        reminders.start()

    def navigation_for(sender, action, page_info):
        if "catalog" in page_info:
            return catalog_cards.for_result(sender, page_info["catalog"])
        catalog_cards.clear_latest(sender)
        return cards.for_result(sender, action, page_info)

    async def browse(sender, action):
        answer, focus, view = await asyncio.to_thread(execute_catalog, action)
        focused[sender] = focus
        queries.pop(sender, None)
        return answer, catalog_cards.for_result(sender, view)

    @client.on("event.enter_chat")
    async def on_enter_chat(frame):
        body = frame.get("body", {})
        sender = body.get("from", {}).get("userid", "")
        if not sender or body.get("chattype", "single") != "single" or body.get("chatid"):
            return
        event_id = (sender, body.get("msgid") or frame.get("headers", {}).get("req_id", ""))
        if event_id in welcome_events:
            return
        welcome_events[event_id] = True
        while len(welcome_events) > 512:
            del welcome_events[next(iter(welcome_events))]
        if not await welcome(client, frame, sender in allowed, sender):
            welcome_events.pop(event_id, None)
        else:
            LOG.info("Quick welcome sent; authorized=%s", sender in allowed)

    @client.on("event.template_card_event")
    async def on_catalog_click(frame):
        body = frame.get("body", {})
        sender = body.get("from", {}).get("userid", "")
        if not sender or body.get("chattype", "single") != "single" or body.get("chatid"):
            return
        if not catalog_cards.claim_event(frame, sender):
            return
        try:
            if sender not in allowed:
                await send_result(client, sender, "此账号尚未获得台账访问权限。", None)
                return
            try:
                action, task_id = catalog_cards.resolve_click(frame, sender)
            except ValueError as exc:
                await send_result(client, sender, str(exc), menu_card())
                return
            await acknowledge_click(client, frame, sender, task_id)
            if action["view"] == "menu":
                await send_result(client, sender, "", menu_card())
                return
            try:
                answer, navigation = await browse(sender, action)
            except ValueError as exc:
                answer, navigation = str(exc), menu_card()
            except sqlite3.Error:
                LOG.exception("Catalog query failed")
                answer, navigation = "台账暂时不可用，请稍后重试。", menu_card()
            await send_result(client, sender, answer, navigation)
        except Exception as exc:
            LOG.warning("Catalog click reply failed (%s)", type(exc).__name__)

    @client.on("message.text")
    async def on_text(frame):
        body = frame.get("body", {})
        sender = body.get("from", {}).get("userid", "")
        if body.get("chattype") != "single" or not sender:
            return
        message = body.get("text", {}).get("content", "").strip()
        stream = generate_req_id("stream")
        if message == "/id":
            await client.reply_stream(frame, stream, f"你的企业微信 User ID：`{sender}`", True)
            return
        if sender not in allowed:
            await client.reply_stream(frame, stream, "此账号尚未获得台账访问权限。请发送 /id 查看账号标识。", True)
            return
        if not message or len(message) > 1200:
            await client.reply_stream(frame, stream, "请输入 1200 字以内的请求。", True)
            return
        guide = usage_guide(message)
        if guide:
            await reply_result(client, frame, stream, *guide)
            return
        pending = pending_locations.pop(sender, None)
        confirmation = re.fullmatch(r"(确认|放弃)(?:\s*([0-9a-f]{10}))?[。！!]?", message.lower())
        if confirmation:
            try:
                answer = await asyncio.to_thread(execute_confirmation, sender, confirmation[2], confirmation[1] == "放弃")
            except ValueError as exc:
                answer = str(exc)
            except sqlite3.Error:
                LOG.exception("Confirmation database failure")
                answer = "确认结果暂时无法读取，请核对网页并使用原确认码重试，不要重新创建相同计划。"
            await reply_result(client, frame, stream, answer, None)
            return
        supplied_location = location_reply(message)
        if pending and pending[0] > time.monotonic() and supplied_location:
            action = {**pending[1], "location": supplied_location}
            try:
                answer, _ = await asyncio.to_thread(execute_tool, "prepare_plan_change", action, sender, message)
            except DeviceClarification as exc:
                pending_locations[sender] = (pending[0], exc.action or action)
                answer = str(exc)
            except ValueError as exc:
                answer = str(exc)
            except sqlite3.Error:
                LOG.exception("Location clarification failed")
                answer = "台账暂时不可用，本次未完成操作，请重新发起。"
            await reply_result(client, frame, stream, answer, None)
            return
        if message in {"/提醒状态", "/提醒预览", "/提醒测试", "/提醒立即发送"}:
            try:
                if message in {"/提醒状态", "/提醒预览"}:
                    await reply_result(client, frame, stream, await reminders.preview(), None)
                elif message == "/提醒测试":
                    await client.reply_stream(frame, stream, "将单独向你发送测试消息，不影响真实计划和提醒去重。", True)
                    await send_result(client, sender, "保养提醒通道测试成功。这是测试消息，不代表有计划到期。", None)
                else:
                    await client.reply_stream(frame, stream, "开始向全部授权账号发送今天尚未发送的到期/提前提醒。", True)
                    result = await reminders.deliver(force=True)
                    answer = ("提醒任务正在执行，请稍后查看。" if result is None else
                              f"提醒扫描完成：成功 {result[0]} 条，失败 {result[1]} 条。已发送的今天不会重复发送；失败稍后重试。")
                    await send_result(client, sender, answer, None)
            except Exception:
                LOG.exception("Reminder command failed")
                await send_result(client, sender, "提醒操作失败，请查看 Agent 日志。", None)
            return
        if message in MENU_COMMANDS or message == "/更多":
            await reply_menu(client, frame, stream, more=message == "/更多")
            return

        try:
            catalog_action = catalog_cards.resolve_text(message, sender, simple_number)
            if catalog_action is not None:
                answer, navigation = await browse(sender, catalog_action)
                await reply_result(client, frame, stream, answer, navigation)
                return
        except ValueError as exc:
            await reply_result(client, frame, stream, str(exc), menu_card())
            return
        except sqlite3.Error:
            LOG.exception("Catalog query failed")
            await reply_result(client, frame, stream, "台账暂时不可用，请稍后重试。", menu_card())
            return

        navigation = None
        try:
            command = re.fullmatch(r"(确认|放弃)\s+([0-9a-f]{10})", message.lower())
            today = datetime.now(CHINA).date()
            if command:
                answer = await asyncio.to_thread(execute_confirmation, sender, command[2], command[1] == "放弃")
            else:
                previous = queries.get(sender)
                action = cards.resolve(message, sender)
                if action is None:
                    action = quick_query(message, previous, today)
                if action is not None:
                    page_info = {}
                    answer, focused[sender] = await asyncio.to_thread(execute_tool, "query_registry", action, sender,
                                                                    page_info=page_info)
                    queries[sender] = action
                    navigation = navigation_for(sender, action, page_info)
                    if message.strip().rstrip("。！？?!") in PLAN_LIST_COMMANDS:
                        answer += plan_hint()
                elif message.startswith("/"):
                    answer = "未识别的快捷命令。"
                    navigation = menu_card()
                elif not preload_done.is_set():
                    answer = "模型正在加载，请稍后重发。加载期间仍可用 /设备、/维保 和翻页。"
                elif sender in busy:
                    answer = "模型还在处理上一条请求。/设备、/维保 和翻页仍可使用。"
                else:
                    busy.add(sender)
                    try:
                        await client.reply_stream(frame, stream, f"正在理解请求，最多等待约 {MODEL_TIMEOUT} 秒…", False)
                        messages = [*history.get(sender, []), {"role": "user", "content": message}]
                        started = time.monotonic()
                        try:
                            async with asyncio.timeout(MODEL_TIMEOUT):
                                current = await asyncio.to_thread(current_draft, sender)
                                name, action = await asyncio.to_thread(interpret, model_url, model, messages, today,
                                                                       previous, focused.get(sender), current)
                        except TimeoutError:
                            LOG.warning("Ollama request timed out after %.1fs", time.monotonic() - started)
                            answer = "模型处理超时，本次未执行操作。可重试，或用 /设备、/维保 直接查询。"
                        except ModelResponseError as exc:
                            LOG.warning("Ollama action rejected after %.1fs (%s)", time.monotonic() - started, exc)
                            answer = ("记录类型或状态没有正确匹配，本次未查询。请明确要保养、其他还是全部记录，以及是否只看归档；也可在设备参数卡片中直接选择。"
                                      if str(exc).startswith("record_scope") else
                                      "模型没有生成完整有效的操作请求，本次未执行查询或修改。请稍后重试。")
                        except (OSError, ValueError, KeyError, TypeError, HTTPException) as exc:
                            reason = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
                            LOG.warning("Ollama request failed after %.1fs (%s)", time.monotonic() - started, reason)
                            answer = "模型调用失败。/设备 和 /维保 仍可使用，请检查模型服务、API配置或余额。"
                        else:
                            context_reply = json.dumps({"tool": name, "args": action}, ensure_ascii=False)
                            try:
                                page_info = {}
                                answer, row_id = await asyncio.to_thread(execute_tool, name, action, sender, message,
                                                                        page_info=page_info)
                            except ValueError as exc:
                                if isinstance(exc, DeviceClarification) and exc.action:
                                    pending_locations[sender] = (time.monotonic() + 600, exc.action)
                                answer = str(exc)
                                context_reply = json.dumps({"attempted_tool": name, "args": action, "executed": False,
                                                            "needs_clarification": answer.split("\n", 1)[0]}, ensure_ascii=False)
                            else:
                                if name == "query_registry" and queries.get(sender) is previous:
                                    queries[sender] = action
                                    focused[sender] = row_id
                                if name == "query_registry":
                                    navigation = navigation_for(sender, action, page_info)
                                elif name == "query_catalog":
                                    queries.pop(sender, None)
                                    focused[sender] = row_id
                                    navigation = navigation_for(sender, action, page_info) if page_info else None
                            history[sender] = [*messages, {"role": "assistant", "content": context_reply}][-4:]
                    finally:
                        busy.discard(sender)
        except ValueError as exc:
            answer = str(exc)
            navigation = menu_card()
        except sqlite3.Error:
            LOG.exception("Registry operation failed")
            answer = "台账暂时不可用，请稍后重试。"
        encoded = answer.encode("utf-8")
        if len(encoded) > 9000:
            answer = encoded[:8800].decode("utf-8", errors="ignore") + "\n内容较长，请指定字段或缩小查询范围。"
        await reply_result(client, frame, stream, answer, navigation)

    start_preload()
    Thread(target=watch.run, args=(client, watch_stop), name="wecom-watch", daemon=True).start()
    try:
        client.run()
    finally:
        watch_stop.set()


def model_cases(today):
    tomorrow = (today + timedelta(days=1)).isoformat()
    year_end = { (today + timedelta(days=days)).isoformat() for days in (364, 365, 366) }
    return (
        ("显示当前设备列表", {"dataset": "equipment", "mode": "list"}, []),
        ("能帮我找一下204室有哪些冷水机吗", {"dataset": "equipment", "mode": "list"},
         [("location", "contains", {"204", "204室"}), ("equipment", "contains", {"冷水机"})]),
        ("一共有多少台DEMO-A的下位机", {"dataset": "equipment", "mode": "count"},
         [("equipment", "contains", {"demo-a"}), ("equipment", "contains", {"下位机"})]),
        ("冷等静压机参数", {"dataset": "equipment", "mode": "detail"},
         [("equipment", "contains", {"冷等静压机"})]),
        ("按房间汇总一下所有冷水机各有几台", {"dataset": "equipment", "mode": "group", "group_by": "location"},
         [("equipment", "contains", {"冷水机"})]),
        ("想看看未来一年有什么设备保养要做", {"dataset": "plans", "mode": "list"},
         [("active", "eq", {"true", "1"}), ("due_date", "gte", {today.isoformat()}), ("due_date", "lte", year_end)]),
        ("查一下空压机最近一次故障的详细记录", {"dataset": "records", "mode": "detail", "sort_by": "event_date", "direction": "desc", "pick_first": True},
         [("type", "eq", {"fault"}), ("equipment", "contains", {"空压机"})]),
        ("给编号 TEST-001 的设备加一条明天的滤芯更换计划",
         {"action": "create", "equipment": "TEST-001", "title": "滤芯更换", "due": tomorrow}, None),
        ("把 TEST-001 的滤芯更换计划改到明天",
         {"action": "reschedule", "equipment": "TEST-001", "title": "滤芯更换", "new_due": tomorrow}, None),
        ("统计一下220V风机总共有几台", {"dataset": "equipment", "mode": "count"},
         [("equipment", "contains", {"220v"}), ("equipment", "contains", {"风机"})]),
        ("把空压机按位置分开，告诉我每个位置的数量", {"dataset": "equipment", "mode": "group", "group_by": "location"},
         [("equipment", "contains", {"空压机"})]),
        ("给 TEST-002 加一个维保计划，具体做什么和日期我还没确定", {"clarify": True}, None),
        ("你好，你能做什么", {"clarify": True}, None),
    )


def acceptance_errors(name, args, expected, filters):
    expected_tool = "ask_user" if expected.get("clarify") else "query_registry" if "dataset" in expected else "prepare_plan_change"
    errors = []
    if name != expected_tool:
        errors.append("wrong tool")
    try:
        validate_action(name, args)
    except (ValueError, TypeError) as exc:
        errors.append(str(exc))
    for key, value in expected.items():
        if key != "clarify" and args.get(key) != value:
            errors.append("wrong or missing " + key)
    if filters is not None:
        actual = args.get("filters", [])
        if not isinstance(actual, list) or any(not isinstance(item, dict) for item in actual):
            return [*errors, "invalid filters"]
        remaining = list(actual)
        for field, op, values in filters:
            match = next((i for i, item in enumerate(remaining)
                          if item.get("field") == field and item.get("op") == op
                          and isinstance(item.get("value"), str) and item["value"].casefold().strip() in values), None)
            if match is None:
                errors.append("missing filter: " + field + " " + op + " " + "/".join(sorted(values)))
            else:
                remaining.pop(match)
        if remaining:
            errors.append("unexpected filters")
        if "page" in args and args["page"] != 1:
            errors.append("unexpected page")
        if args.get("fields"):
            errors.append("unexpected field restriction")
    if expected_tool == "prepare_plan_change":
        extra = set(args) - set(expected)
        if extra:
            errors.append("unrequested plan fields: " + ",".join(sorted(extra)))
    return errors


def check_model(model):
    logging.basicConfig(level=logging.INFO)
    url = os.getenv("OLLAMA_URL", "http://host.docker.internal:11434")
    today = datetime.now(CHINA).date()
    examples = model_cases(today)
    print(f"Router: {ROUTER_VERSION}; request timeout: {MODEL_TIMEOUT}s", flush=True)
    print(f"Preloading {model} (up to {MODEL_LOAD_TIMEOUT}s)...", flush=True)
    try:
        preload_model(url, model)
    except (OSError, ValueError, HTTPException) as exc:
        reason = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
        raise SystemExit(f"{model}: preload failed ({reason})") from None
    failed = 0
    for prompt, expected, filters in examples:
        started = time.monotonic()
        try:
            name, args = interpret(url, model, [{"role": "user", "content": prompt}], today)
        except ModelResponseError as exc:
            failed += 1
            print(f"FAIL {time.monotonic() - started:.1f}s {prompt}\n  invalid action: {exc}", flush=True)
            continue
        except (OSError, ValueError, KeyError, TypeError, HTTPException) as exc:
            reason = (f"HTTP {exc.code}" if isinstance(exc, HTTPError) else
                      f"ModelResponseError: {exc}" if isinstance(exc, ModelResponseError) else type(exc).__name__)
            raise SystemExit(f"{model}: {reason} after {time.monotonic() - started:.1f}s") from None
        serialized = json.dumps(args, ensure_ascii=False)
        errors = acceptance_errors(name, args, expected, filters)
        ok = not errors
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'} {time.monotonic() - started:.1f}s {prompt}\n  {name} {serialized}", flush=True)
        if errors:
            print("  reasons: " + "; ".join(errors), flush=True)
    print(f"{len(examples) - failed}/{len(examples)} passed", flush=True)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Registry WeCom agent")
    parser.add_argument("--check-model", metavar="MODEL", help="Test language parsing without opening the registry")
    args = parser.parse_args()
    if args.check_model:
        check_model(args.check_model)
    else:
        main()
