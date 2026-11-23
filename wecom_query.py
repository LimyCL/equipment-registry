"""Read-only registry query tool. Model input never becomes SQL syntax."""

import json
import unicodedata
from dataclasses import dataclass
from datetime import date
from uuid import UUID


@dataclass(frozen=True)
class Dataset:
    title: str
    unit: str
    source: str
    fields: dict
    display: tuple
    order: str
    id_column: str


# Fields are (column expression, display label, input type).
DEVICE_FIELDS = {
    "equipment_id": ("e.id", "设备标识", "text"),
    "name": ("e.name", "设备名称", "text"), "code": ("e.code", "设备编号", "text"),
    "asset_number": ("e.asset_number", "资产编号", "text"), "location": ("e.location", "位置", "text"),
    "category": ("e.category", "分类", "text"), "status": ("e.status", "设备状态", "text"),
    "owner": ("e.owner", "责任部门/人", "text"), "manufacturer": ("e.manufacturer", "供应商", "text"),
    "model": ("e.model", "型号", "text"), "serial_number": ("e.serial_number", "序列号", "text"),
    "voltage": ("e.voltage", "电压", "text"), "current": ("e.current", "电流", "text"),
    "power": ("e.power", "功率", "text"), "purchase_date": ("e.purchase_date", "购置日期", "date"),
    "warranty_until": ("e.warranty_until", "质保截止", "date"), "notes": ("e.notes", "备注", "text"),
    "supplier_contact": ("e.supplier_contact", "供应商联系方式", "text"),
    "purchase_channel": ("e.purchase_channel", "购买渠道", "text"),
    "warranty_months": ("e.warranty_months", "质保月数", "number"),
}
RELATED_DEVICE = {key: DEVICE_FIELDS[key] for key in ("equipment_id", "name", "code", "asset_number", "location", "category")}
DATASETS = {
    "equipment": Dataset("设备", "台设备", "equipment e", DEVICE_FIELDS, ("name", "code", "location"),
                         "e.name COLLATE NOCASE, e.code, e.asset_number, e.serial_number, e.id", "e.id"),
    "plans": Dataset("维保计划", "条计划", "maintenance_plans p JOIN equipment e ON e.id = p.equipment_id", {
        **RELATED_DEVICE,
        "title": ("p.title", "计划名称", "text"), "due_date": ("p.next_due_date", "到期日期", "date"),
        "active": ("p.active", "启用状态", "boolean"), "cycle_days": ("p.cycle_days", "周期（天）", "number"),
        "reminder_days": ("p.reminder_days", "提前提醒（天）", "number"),
        "owner": ("p.owner", "负责人", "text"), "last_completed": ("p.last_completed_date", "上次完成", "date"),
        "content": ("p.content", "计划内容", "text"),
    }, ("due_date", "name", "title"), "p.next_due_date, e.name, p.id", "p.id"),
    "records": Dataset("设备记录", "条记录", "entries r JOIN equipment e ON e.id = r.equipment_id", {
        **RELATED_DEVICE,
        "title": ("r.title", "记录标题", "text"), "type": ("r.type", "记录类型", "text"),
        "status": ("r.status", "记录状态", "text"), "severity": ("r.severity", "严重度", "text"),
        "event_date": ("COALESCE(NULLIF(r.event_date, ''), substr(r.created_at, 1, 10))", "记录日期", "date"),
        "content": ("r.content", "内容", "text"),
    }, ("event_date", "name", "type", "status", "title"), "event_date DESC, e.name, r.id", "r.id"),
}
LABELS = {"manual": "说明书", "fault": "故障", "solution": "解决方案", "maintenance": "保养", "feedback": "反馈",
          "other": "其他", "running": "运行", "standby": "备用", "repair": "维修", "retired": "停用",
          "open": "待处理", "tracking": "跟踪中", "resolved": "已解决", "archived": "归档",
          "none": "无", "low": "低", "medium": "中", "high": "高", "critical": "紧急"}
PAGE_SIZE = 10
EQUIPMENT_PAGE_SIZE = 5
EQUIPMENT_SEARCH_COLUMNS = ("e.name", "e.code", "e.asset_number", "e.serial_number", "e.id")


def equipment_key(value):
    return "".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def enable_equipment_matching(conn):
    conn.create_function("registry_equipment_key", 1, equipment_key, deterministic=True)


def equipment_predicate(value, op):
    expressions = [f"registry_equipment_key({column})" for column in EQUIPMENT_SEARCH_COLUMNS]
    predicates = [f"{column} = ?" if op == "eq" else f"instr({column}, ?) > 0" for column in expressions]
    return "(" + " OR ".join(predicates) + ")", (equipment_key(value),) * len(expressions)


def compact_value(value, byte_limit):
    encoded = render(value, 1000).encode("utf-8")
    if len(encoded) <= byte_limit:
        return encoded.decode("utf-8")
    return encoded[:byte_limit - 3].decode("utf-8", errors="ignore") + "…"


def equipment_summary(row, index=None, fields=None):
    item = dict(row)
    prefix = f"{index}. " if index is not None else ""
    lines = [prefix + compact_value(item.get("name"), 90) + " | 位置：" +
             (compact_value(item.get("location"), 54) or "未登记")]
    lines.append("序列号：" + (compact_value(item.get("serial_number"), 80) or "未登记"))
    requested = set(fields or ())
    groups = (("model", "manufacturer"), ("supplier_contact",), ("current", "power"), ("status", "owner"))
    if requested:
        groups = tuple(tuple(field for field in group if field in requested) for group in groups)
        extra = [field for field in fields if field not in {key for group in groups for key in group}
                 and field not in ("name", "location", "serial_number", "code", "asset_number", "equipment_id", "voltage")]
        groups += tuple((field,) for field in extra[:3])
    limits = {"model": 80, "manufacturer": 50, "voltage": 20, "current": 20, "power": 20, "status": 18, "owner": 54}
    for group in groups:
        values = [DEVICE_FIELDS[key][1] + "：" + compact_value(shown(key, item[key]), limits.get(key, 72))
                  for key in group if key in DEVICE_FIELDS and item.get(key)]
        if values:
            lines.append(" | ".join(values))
    return "\n".join(lines)


def render(value, limit=120):
    text = str(value if value is not None else "").translate(str.maketrans("<>@[]`*_", "＜＞＠［］｀＊＿"))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def shown(field, value):
    if field == "active" and value is not None:
        return "启用" if value else "停用"
    return render(LABELS.get(value, value) if field in ("type", "status", "severity") else value,
                  1200 if field == "content" else 200)


def field_value(raw, kind):
    if kind == "boolean":
        if type(raw) is bool:
            return int(raw)
        if isinstance(raw, str) and raw.lower() in ("true", "false", "1", "0"):
            return int(raw.lower() in ("true", "1"))
        raise ValueError("启用状态应为 true 或 false。")
    if kind == "number":
        if type(raw) is int and 0 <= raw <= 1000000:
            return raw
        if isinstance(raw, str) and raw.isascii() and raw.isdecimal() and len(raw) <= 6:
            return int(raw)
        raise ValueError("筛选值应为有效的非负整数。")
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 200:
        raise ValueError("筛选值为空或超长。")
    value = raw.strip()
    if kind == "date":
        try:
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError
        except ValueError:
            raise ValueError("日期筛选请使用 YYYY-MM-DD。") from None
    return value


def compile_filter(spec, item):
    if not isinstance(item, dict):
        raise ValueError("筛选条件格式错误。")
    key, op = item.get("field"), item.get("op")
    if key == "equipment":
        if op not in ("eq", "contains"):
            raise ValueError("设备名称或编号仅支持精确和包含筛选。")
        value = field_value(item.get("value"), "text")
        clause, params = equipment_predicate(value, op)
        try:
            UUID(value)
        except ValueError:
            description = f"设备 {render(value)}"
        else:
            description = "指定设备"
        return clause, params, description
    if not isinstance(key, str) or key not in spec.fields:
        raise ValueError("该数据没有这个可筛选字段。")
    column, label, kind = spec.fields[key]
    value = field_value(item.get("value"), kind)
    sql_ops = {"eq": "=", "ne": "!=", "gte": ">=", "lte": "<=", "gt": ">", "lt": "<"}
    if op == "contains" and kind == "text":
        clause = f"instr(lower({column}), lower(?)) > 0"
    elif isinstance(op, str) and op in sql_ops and (kind in ("number", "date") or op in ("eq", "ne")):
        clause = f"lower({column}) {sql_ops[op]} lower(?)" if kind == "text" else f"{column} {sql_ops[op]} ?"
    else:
        raise ValueError(f"{label}不支持这个比较方式。")
    symbols = {"eq": "=", "ne": "≠", "contains": "含", "gte": "≥", "lte": "≤", "gt": ">", "lt": "<"}
    return clause, (value,), f"{label}{symbols[op]}{shown(key, value)}"


def detail_lines(spec, row, fields):
    hidden = {"equipment_id", "code", "asset_number", "voltage"} if spec is DATASETS["equipment"] else {"equipment_id"}
    standard = [(key, label, shown(key, row[key])) for key, (_, label, _) in spec.fields.items() if key not in hidden]
    if spec is DATASETS["equipment"]:
        standard = [(key, label, value or "未登记" if key == "serial_number" else value)
                    for key, label, value in standard]
    raw = row["custom"]
    try:
        custom_fields = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        custom_fields = {}
    custom = [(label, label, render(value, 350)) for label, value in custom_fields.items()] if isinstance(custom_fields, dict) else []
    values = standard + custom
    if fields:
        result = []
        for field in fields:
            key = field.casefold()
            match = [(label, value) for name, label, value in values if key in (name.casefold(), label.casefold(), ("设备" + label).casefold())]
            if not match:
                match = [(label, value) for _, label, value in values if key in label.casefold()]
            result.extend(match or [(field, "")])
    else:
        result = [(label, value) for _, label, value in values if value]
    lines = [f"{render(label)}：{value or '未登记'}" for label, value in result[:25]]
    if len(result) > 25:
        lines.append(f"另有 {len(result) - 25} 项，可指定字段继续查询。")
    return "\n".join(lines) or "这条档案暂未登记详情。"


def query_registry(conn, args, page_info=None):
    if page_info is not None:
        page_info.clear()
    enable_equipment_matching(conn)
    dataset, mode = args.get("dataset"), args.get("mode", "list")
    if not isinstance(dataset, str) or dataset not in DATASETS or mode not in ("list", "count", "group", "detail"):
        raise ValueError("请选择设备、维保计划或设备记录，以及要查询的方式。")
    spec = DATASETS[dataset]
    filters, fields = args.get("filters", []), args.get("fields", [])
    if not isinstance(filters, list) or len(filters) > 10:
        raise ValueError("最多可使用 10 个筛选条件。")
    if not isinstance(fields, list) or len(fields) > 12 or not all(isinstance(field, str) and 0 < len(field.strip()) <= 100 for field in fields):
        raise ValueError("请指定最多 12 个字段名。")
    page = args.get("page", 1)
    if type(page) is not int or not 1 <= page <= 10000:
        raise ValueError("页码无效。")
    params, clauses, descriptions = [], [], []
    for item in filters:
        clause, values, description = compile_filter(spec, item)
        clauses.append(clause)
        params.extend(values)
        if item["field"] != "equipment_id":
            descriptions.append(compact_value(description, 180))
    source = "FROM " + spec.source + (" WHERE " + " AND ".join(clauses) if clauses else "")
    total = conn.execute("SELECT COUNT(*) " + source, params).fetchone()[0]
    header = f"{spec.title}：共 {total} {spec.unit}"
    if descriptions:
        header += "\n筛选：" + " | ".join(descriptions)
    if not total or mode == "count":
        return header, None

    order = spec.order
    sort = args.get("sort_by")
    if sort is not None:
        direction = args.get("direction", "asc")
        if not isinstance(sort, str) or sort not in spec.fields or direction not in ("asc", "desc"):
            raise ValueError("排序字段或方向无效。")
        order = f"{spec.fields[sort][0]} {direction}, {spec.id_column}"

    if mode == "group":
        group = args.get("group_by")
        if not isinstance(group, str) or group not in spec.fields or group in ("equipment_id", "content", "notes"):
            raise ValueError("请指定可分组字段，例如位置、分类、状态或设备名称。")
        column, label, _ = spec.fields[group]
        rows = conn.execute(f"SELECT {column} AS key, COUNT(*) AS n {source} GROUP BY key "
                            "ORDER BY n DESC, key LIMIT ? OFFSET ?", (*params, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)).fetchall()
        lines = [f"{shown(group, row['key']) or '未登记'}：{row['n']}" for row in rows[:PAGE_SIZE]]
        body = f"按{label}统计 · 第 {page} 页\n" + ("\n".join(lines) or "本页没有分组。")
        if page_info is not None:
            page_info.update(paginated=True, page=page, has_previous=page > 1, has_next=len(rows) > PAGE_SIZE)
        return header + "\n" + body + next_hint(rows, page), None

    selected = ", ".join(f"{column} AS {key}" for key, (column, _, _) in spec.fields.items())
    custom = {"equipment": "e.custom_fields", "records": "r.custom_fields"}.get(dataset, "NULL")
    explicitly_ranked = args.get("pick_first") is True and dataset != "equipment" and sort is not None
    if mode == "detail" and (total == 1 or explicitly_ranked):
        row = conn.execute(f"SELECT {selected}, {custom} AS custom {source} ORDER BY {order} LIMIT 1", params).fetchone()
        note = "\n以下是排序后的第一条" if total > 1 else ""
        return header + note + "\n" + detail_lines(spec, row, [field.strip() for field in fields]), row["equipment_id"]

    page_size = EQUIPMENT_PAGE_SIZE if dataset == "equipment" else PAGE_SIZE
    rows = conn.execute(f"SELECT {selected} {source} ORDER BY {order} LIMIT ? OFFSET ?",
                        (*params, page_size + 1, (page - 1) * page_size)).fetchall()
    valid_fields = tuple(field for field in fields if field in spec.fields and field not in ("equipment_id", "content"))
    if dataset == "equipment":
        lines = [equipment_summary(row, (page - 1) * page_size + index, valid_fields)
                 for index, row in enumerate(rows[:page_size], 1)]
    else:
        shown_fields = valid_fields or spec.display
        lines = [" | ".join(filter(None, (shown(key, row[key]) for key in shown_fields))) for row in rows[:page_size]]
    lead = f"第 {page} 页"
    if mode == "detail":
        lead += " · 匹配多条，请补充序列号、设备编号或资产编号。" if dataset == "equipment" else " · 匹配多条，请补充编号、位置、标题或日期。"
    separator = "\n\n" if dataset == "equipment" else "\n"
    body = lead + "\n" + (separator.join(lines) or "本页没有记录。")
    if page_info is not None:
        page_info.update(paginated=True, page=page, has_previous=page > 1, has_next=len(rows) > page_size)
    return header + "\n" + body + next_hint(rows, page, page_size), rows[0]["equipment_id"] if total == 1 and rows else None


def next_hint(rows, page, page_size=PAGE_SIZE):
    return f"\n还可继续查看第 {page + 1} 页。" if len(rows) > page_size else ""
