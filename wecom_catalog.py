"""Read-only views of the website's virtual collections and physical devices."""

from collections import Counter, defaultdict

from wecom_query import DEVICE_FIELDS, equipment_summary, query_registry, render


PAGE_SIZE = 3


def load_catalog(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(equipment)")}
    wanted = {"id", "parent_equipment_id", "sort_order", *DEVICE_FIELDS}
    wanted.discard("equipment_id")
    selected = sorted(wanted & columns)
    rows = [dict(row) for row in conn.execute("SELECT " + ",".join(selected) + " FROM equipment")]
    rows.sort(key=lambda item: (int(item.get("sort_order") or 0), item.get("name") or "", item["id"]))
    by_id = {row["id"]: row for row in rows}
    settings = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='equipment_group_settings'").fetchone():
        settings = {row["group_key"]: dict(row) for row in conn.execute(
            "SELECT group_key,display_name,display_note FROM equipment_group_settings")}
    children = defaultdict(list)
    eligible = set()
    for row in rows:
        parent = by_id.get(row.get("parent_equipment_id"))
        if parent and parent["id"] != row["id"] and not parent.get("parent_equipment_id"):
            children[parent["id"]].append(row)
            eligible.add(row["id"])
    same_name = defaultdict(list)
    for row in rows:
        if not row.get("parent_equipment_id") and not children[row["id"]]:
            same_name[(row.get("name") or "未命名设备").strip().lower()].append(row)
    blocks, rendered = [], set()
    for row in rows:
        identity = row["id"]
        if identity in rendered or identity in eligible:
            continue
        if children[identity]:
            key, relation, members = "parent:" + identity, "parent", [row, *children[identity]]
        else:
            name = (row.get("name") or "未命名设备").strip().lower()
            members = same_name[name] if not row.get("parent_equipment_id") else []
            if len(members) > 1:
                key, relation = "name:" + name, "name"
            else:
                key, relation, members = "equipment:" + identity, "standalone", [row]
        setting = settings.get(key, {})
        blocks.append({"key": key, "relation": relation, "members": members,
                       "title": setting.get("display_name") or row.get("name") or "未命名设备",
                       "note": setting.get("display_note") or ""})
        rendered.update(member["id"] for member in members)
    return blocks


def group_identity(block):
    main = block["members"][0]
    for key, label in (("serial_number", "主机序列号"),):
        if main.get(key):
            return label + "：" + render(main[key], 80)
    locations = list(dict.fromkeys(row.get("location") for row in block["members"] if row.get("location")))
    return "位置：" + render("、".join(locations), 60) if locations else "标识未登记"


def identity_line(row):
    for key, label in (("serial_number", "序列号"),):
        if row.get(key):
            return label + "：" + render(row[key], 80)
    return "序列号未登记"


def catalog_view(conn, action):
    view = action.get("view")
    blocks = load_catalog(conn)
    collections = [block for block in blocks if block["relation"] != "standalone"]
    standalone = [block for block in blocks if block["relation"] == "standalone"]
    page = action.get("page", 1)
    if type(page) is not int or not 1 <= page <= 10000:
        raise ValueError("页码无效。")
    controls, choices = [], {}
    focus = None
    if view == "overview":
        scope = action.get("scope", "all")
        if scope not in ("all", "collections", "standalone"):
            raise ValueError("设备目录范围无效。")
        items = collections + standalone if scope == "all" else collections if scope == "collections" else standalone
        title = {"all": "设备目录", "collections": "设备集合", "standalone": "独立设备"}[scope]
        header = f"设备集合 {len(collections)} 组 | 独立设备 {len(standalone)} 台"
        header += f"\n实际设备共 {sum(len(block['members']) for block in blocks)} 台（集合本身不另计一台）"
        duplicates = Counter(block["title"] for block in items)
        lines = []
        for index, block in enumerate(items[(page - 1) * PAGE_SIZE:page * PAGE_SIZE], (page - 1) * PAGE_SIZE + 1):
            group = block["relation"] != "standalone"
            line = f"{index}. ［{'集合' if group else '独立'}］{render(block['title'], 80)}"
            if group and duplicates[block["title"]] > 1:
                line += "\n   " + group_identity(block)
            lines.append(line)
            target = {"view": "collection", "key": block["key"]} if group else {
                "view": "device", "id": block["members"][0]["id"], "back": dict(action)}
            choices[str(index)] = target
            controls.append((f"展开 {index}", target))
        page_size, count = PAGE_SIZE, len(items)
        answer = header + f"\n\n{title} · 第 {page} 页\n" + ("\n".join(lines) or "本页没有项目。")
    elif view == "collection":
        block = next((item for item in collections if item["key"] == action.get("key")), None)
        if block is None:
            raise ValueError("这个集合已变化或不存在，请重新打开设备目录。")
        title = render(block["title"], 80)
        parent = block["relation"] == "parent"
        members = block["members"][1:] if parent else block["members"]
        page_size = 2 if parent else PAGE_SIZE
        count = len(members)
        if parent:
            main = block["members"][0]
            answer = f"集合：{title}\n实际设备 {len(block['members'])} 台：1 台主设备 + {count} 台子设备"
            answer += "\n\n主设备\n" + equipment_summary(main)
            primary = {"view": "device", "id": main["id"], "back": dict(action)}
            choices["main"] = primary
            controls.append(("主设备参数", primary))
        else:
            answer = f"集合：{title}\n同名称设备 {count} 台，成员之间没有主从关系。"
        if block["note"]:
            answer += "\n集合说明：" + render(block["note"], 160)
        answer += f"\n\n{'子设备' if parent else '集合成员'} · 第 {page} 页\n"
        lines = []
        for index, row in enumerate(members[(page - 1) * page_size:page * page_size], (page - 1) * page_size + 1):
            lines.append(equipment_summary(row, index))
            target = {"view": "device", "id": row["id"], "back": dict(action)}
            choices[str(index)] = target
            controls.append((f"{'子设备' if parent else '成员'} {index} 参数", target))
        answer += "\n\n".join(lines) or "本页没有成员。"
    elif view == "device":
        block = next((item for item in blocks if any(row["id"] == action.get("id") for row in item["members"])), None)
        if block is None:
            raise ValueError("这台设备已变化或不存在，请重新查询。")
        row = next(row for row in block["members"] if row["id"] == action["id"])
        role = "独立设备" if block["relation"] == "standalone" else (
            "主设备" if block["relation"] == "parent" and block["members"][0]["id"] == row["id"]
            else "子设备" if block["relation"] == "parent" else "集合成员")
        details, focus = query_registry(conn, {"dataset": "equipment", "mode": "detail", "filters": [
            {"field": "equipment_id", "op": "eq", "value": row["id"]}]})
        title = render(row["name"], 80)
        answer = f"{role}：{title}\n"
        if block["relation"] != "standalone":
            answer += "所属集合：" + render(block["title"], 80) + "\n"
        answer += details
        back = action.get("back") or {"view": "overview"}
        choices["back"] = back
        controls.append(("返回集合" if back.get("view") == "collection" else "返回目录", back))
        for label, category in (("保养记录", "maintenance"), ("其他记录", "other"),
                                ("归档记录", "archived"), ("全部记录", "all")):
            controls.append((label, {"view": "records", "id": row["id"], "category": category, "back": dict(action)}))
        count, page_size = 0, PAGE_SIZE
    elif view == "records":
        category = action.get("category")
        if category not in ("maintenance", "other", "archived", "all"):
            raise ValueError("记录分类无效。")
        row = next((row for block in blocks for row in block["members"] if row["id"] == action.get("id")), None)
        if row is None:
            raise ValueError("设备已变化，请重新打开设备目录。")
        filters = [{"field": "equipment_id", "op": "eq", "value": row["id"]}]
        if category != "all":
            filters.append({"field": "status" if category == "archived" else "type", "op": "eq", "value": category})
        info = {}
        answer, _ = query_registry(conn, {"dataset": "records", "mode": "list", "page": page, "filters": filters}, info)
        title = {"maintenance": "保养记录", "other": "其他记录", "archived": "归档记录", "all": "全部记录"}[category]
        answer = render(row["name"], 80) + " · " + title + "\n" + answer
        focus = row["id"]
        if info.get("has_previous"):
            choices["previous"] = {**action, "page": page - 1}
            controls.append(("上一页", choices["previous"]))
        if info.get("has_next"):
            choices["next"] = {**action, "page": page + 1}
            controls.append(("下一页", choices["next"]))
        choices["back"] = action.get("back") or {"view": "device", "id": row["id"]}
        controls.append(("返回设备", choices["back"]))
        count, page_size = 0, PAGE_SIZE
    else:
        raise ValueError("不支持这个目录操作。")
    if view not in ("device", "records"):
        if page > 1:
            choices["previous"] = {**action, "page": page - 1}
            controls.append(("上一页", choices["previous"]))
        if page * page_size < count:
            choices["next"] = {**action, "page": page + 1}
            controls.append(("下一页", choices["next"]))
        choices["back"] = {"view": "overview"} if view == "collection" else {"view": "menu"}
        controls.append(("返回目录" if view == "collection" else "快捷菜单", choices["back"]))
    answer += "\n\n" + ("可点击下方入口，或回复「展开 序号」。" if any(key.isdecimal() for key in choices) else "")
    return answer.rstrip(), focus, {"title": title, "controls": controls, "choices": choices, "action": action}
