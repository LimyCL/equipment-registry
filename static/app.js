const labels = {
  equipmentStatus: {
    running: "运行",
    standby: "备用",
    repair: "维修",
    retired: "停用",
  },
  entryStatus: {
    open: "待处理",
    tracking: "跟踪中",
    resolved: "已解决",
    archived: "归档",
  },
  severity: {
    none: "无",
    low: "低",
    medium: "中",
    high: "高",
    critical: "紧急",
  },
  type: {
    all: "全部",
    manual: "说明书",
    fault: "故障",
    solution: "解决方案",
    maintenance: "保养",
    feedback: "反馈",
    other: "其他",
  },
};

const state = {
  equipment: [],
  selectedId: "",
  selected: null,
  entryFilter: "all",
  editingEquipmentId: "",
  editingEntryId: "",
  editingMaintenancePlanId: "",
  copyingEquipment: false,
  copyingEntry: false,
  copyingMaintenancePlan: false,
  entryCopySourcePlanId: "",
  expandedEquipmentGroups: new Set(),
  sortMode: false,
  equipmentSectionScroll: {},
  equipmentGroupSettings: {},
  equipmentGroupDefinitions: {},
  parentEquipmentCandidates: [],
  equipmentAttachments: [],
  entryAttachments: [],
  auth: { authenticated: false, csrfToken: "", username: "", role: "" },
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
const APP_BASE_PATH = (() => {
  const scriptUrl = document.currentScript?.src || "";
  if (!scriptUrl) return "";
  const { pathname } = new URL(scriptUrl);
  const marker = "/static/app.js";
  return pathname.endsWith(marker) ? pathname.slice(0, -marker.length) : "";
})();

function withAppBase(path) {
  if (!path || /^(https?:|blob:|data:)/i.test(path)) return path;
  if (!APP_BASE_PATH || path.startsWith(APP_BASE_PATH)) return path;
  return path.startsWith("/") ? `${APP_BASE_PATH}${path}` : path;
}

function canWrite() {
  return state.auth.authenticated;
}

function isAdmin() {
  return state.auth.role === "admin";
}

function writeDisabledAttr() {
  return canWrite() ? "" : "disabled";
}

function adminDisabledAttr() {
  return isAdmin() ? "" : "disabled";
}

function closeEditingDialogs() {
  $("#equipmentDialog")?.close();
  $("#equipmentGroupDialog")?.close();
  $("#parentEquipmentDialog")?.close();
  $("#entryDialog")?.close();
  $("#maintenancePlanDialog")?.close();
}

function permissionHint() {
  return "请先登录后操作。";
}

function requireWritePermission() {
  if (canWrite()) return true;
  alert(permissionHint());
  return false;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function formatDate(value) {
  if (!value) return "未填写";
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleDateString("zh-CN");
}

function localToday() {
  const now = new Date();
  const local = new Date(now.getTime() - now.getTimezoneOffset() * 60000);
  return local.toISOString().slice(0, 10);
}

function addDaysToIsoDate(value, days) {
  const parts = String(value || "").split("-").map(Number);
  if (parts.length !== 3 || parts.some((part) => !Number.isFinite(part))) return "";
  const result = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
  result.setUTCDate(result.getUTCDate() + days);
  return result.toISOString().slice(0, 10);
}

function addMonthsToIsoDate(value, months) {
  const parts = String(value || "").split("-").map(Number);
  if (parts.length !== 3 || parts.some((part) => !Number.isFinite(part))) return "";
  if (!Number.isInteger(months) || months < 1) return "";
  const firstOfTargetMonth = new Date(Date.UTC(parts[0], parts[1] - 1 + months, 1));
  const lastDayOfTargetMonth = new Date(
    Date.UTC(firstOfTargetMonth.getUTCFullYear(), firstOfTargetMonth.getUTCMonth() + 1, 0),
  ).getUTCDate();
  const result = new Date(
    Date.UTC(
      firstOfTargetMonth.getUTCFullYear(),
      firstOfTargetMonth.getUTCMonth(),
      Math.min(parts[2], lastDayOfTargetMonth),
    ),
  );
  return result.toISOString().slice(0, 10);
}

function suggestWarrantyUntil() {
  const form = $("#equipmentForm");
  const purchaseDate = form.elements.purchase_date.value;
  const warrantyMonths = Number(form.elements.warranty_months.value);
  const suggestion = addMonthsToIsoDate(purchaseDate, warrantyMonths);
  if (!suggestion) return;
  form.elements.warranty_until.value = suggestion;
  form.elements.warranty_until.classList.add("auto-calculated");
}

function suggestNextMaintenanceDate() {
  const form = $("#maintenancePlanForm");
  const lastCompletedDate = form.elements.last_completed_date.value;
  const cycleDays = Number(form.elements.cycle_days.value);
  if (!lastCompletedDate || !Number.isInteger(cycleDays) || cycleDays < 1) return;
  const suggestion = addDaysToIsoDate(lastCompletedDate, cycleDays);
  if (!suggestion) return;
  form.elements.next_due_date.value = suggestion;
  form.elements.next_due_date.classList.add("auto-calculated");
}

function maintenanceReminderText(summary) {
  if (!summary) return "";
  if (summary.status === "overdue") return `已逾期 ${Math.abs(summary.days_remaining)} 天`;
  if (summary.status === "due_soon") {
    return summary.days_remaining === 0 ? "今天保养" : `${summary.days_remaining} 天后保养`;
  }
  return `计划 ${formatDate(summary.next_due_date)}`;
}

function toTags(value) {
  if (Array.isArray(value)) return value.map((item) => String(item).trim()).filter(Boolean);
  return String(value || "")
    .split(/[,，\n]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function statusLabel(value, group = "equipmentStatus") {
  return labels[group][value] || value || "未填写";
}

function className(value, prefix) {
  return `${prefix}-${String(value || "none").replace(/[^a-z0-9_-]/gi, "")}`;
}

async function api(path, options = {}) {
  const headers = {
    "Content-Type": "application/json",
    ...(options.headers || {}),
  };
  if (state.auth.csrfToken && ["POST", "PUT", "DELETE"].includes((options.method || "GET").toUpperCase())) {
    headers["X-CSRF-Token"] = state.auth.csrfToken;
  }
  const response = await fetch(withAppBase(path), {
    ...options,
    headers,
    credentials: "same-origin",
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (response.status === 401 && state.auth.authenticated && path !== "/api/session") {
      window.location.reload();
    }
    const error = new Error(data.message || data.detail || data.error || "请求失败");
    error.status = response.status;
    error.code = data.error;
    error.payload = data;
    throw error;
  }
  return data;
}

function renderPermissionPanel() {
  const authenticated = state.auth.authenticated;
  $("#permissionLight").className = `permission-light ${authenticated ? "granted" : ""}`;
  $("#permissionStatus").textContent = authenticated ? state.auth.username : "未登录";
  $("#roleBadge").hidden = !authenticated;
  $("#roleBadge").textContent = state.auth.role === "admin" ? "管理员" : "操作员";
  $("#roleBadge").className = `role-badge ${state.auth.role}`;
  document.querySelector(".workspace").style.display = authenticated ? "" : "none";
  $("#refreshBtn").disabled = !authenticated;
  $("#exportBtn").disabled = !authenticated;
  $("#loginBtn").hidden = authenticated;
  $("#logoutBtn").hidden = !authenticated;
  document.body.classList.toggle("readonly-mode", !authenticated);
  $("#newEquipmentBtn")?.toggleAttribute("disabled", !isAdmin());
  $("#sortModeBtn")?.toggleAttribute("disabled", !canWrite());
}

function openLoginDialog() {
  $("#loginError").textContent = "";
  $("#loginForm").reset();
  $("#loginDialog").showModal();
  $("#loginUsername").focus();
}

async function login(username, password) {
  try {
    const payload = await api("/api/session", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    applySession(payload);
    $("#loginDialog").close();
    renderPermissionPanel();
    await loadAll(false);
  } catch (error) {
    $("#loginError").textContent = error.message || "登录失败";
  }
}

function applySession(payload = {}) {
  state.auth = {
    authenticated: Boolean(payload.authenticated),
    csrfToken: payload.csrf_token || "",
    username: payload.user?.username || "",
    role: payload.user?.role || "",
  };
}

async function logout() {
  try {
    await api("/api/session", { method: "DELETE", body: "{}" });
  } catch (error) {
    if (error.status !== 401) {
      alert("退出失败，请重试。");
      return;
    }
  }
  window.location.reload();
}

async function handleWriteError(error) {
  if (error?.status === 401) await logout();
  alert(error?.message || "操作失败");
}

async function loadAll(keepSelection = true) {
  const params = new URLSearchParams();
  const query = $("#searchInput").value.trim();
  const category = $("#categoryFilter").value;
  const status = $("#statusFilter").value;
  if (query) params.set("query", query);
  if (category) params.set("category", category);
  if (status) params.set("status", status);

  const [list, stats] = await Promise.all([api(`/api/equipment?${params}`), api("/api/stats")]);
  state.equipment = list.items || [];
  state.equipmentGroupSettings = list.group_settings || {};
  renderStats(stats);
  renderCategoryFilter(stats.categories || []);
  renderEquipmentList();

  const stillExists = keepSelection && state.equipment.some((item) => item.id === state.selectedId);
  const nextId = stillExists ? state.selectedId : state.equipment[0]?.id || "";
  if (nextId) {
    await selectEquipment(nextId);
  } else {
    state.selectedId = "";
    state.selected = null;
    renderDetail();
  }
}

function renderStats(stats) {
  $("#statsStrip").innerHTML = `
    <div class="stat-cell"><strong>${stats.equipment_count || 0}</strong><span>设备 · ${stats.equipment_set_count || 0} 套</span></div>
    <div class="stat-cell"><strong>${stats.entry_count || 0}</strong><span>记录</span></div>
    <div class="stat-cell"><strong>${stats.open_fault_count || 0}</strong><span>待跟踪</span></div>
  `;
}

function renderCategoryFilter(categories) {
  const select = $("#categoryFilter");
  const current = select.value;
  const options = [`<option value="">全部分类</option>`]
    .concat(
      categories.map(
        (item) => `<option value="${escapeHtml(item.value || "")}">${escapeHtml(item.name)} (${item.total})</option>`,
      ),
    )
    .join("");
  select.innerHTML = options;
  select.value = categories.some((item) => (item.value || "") === current) ? current : "";

  $("#categoryOptions").innerHTML = categories
    .map((item) => `<option value="${escapeHtml(item.name)}"></option>`)
    .join("");
}

function isAutomaticPinned(item) {
  return Boolean(
    item.automatic_pinned
      || ["overdue", "due_soon"].includes(item.maintenance_summary?.status),
  );
}

function equipmentPinBadgesHtml(item) {
  return [
    isAutomaticPinned(item) ? `<span class="pin-badge automatic">保养置顶</span>` : "",
    item.manual_pinned ? `<span class="pin-badge manual">已置顶</span>` : "",
  ].join("");
}

function equipmentIdentifier(item) {
  if (item.code) return { label: "编号", value: item.code };
  if (item.serial_number) return { label: "序列号", value: item.serial_number };
  if (item.model) return { label: "型号", value: item.model };
  return null;
}

function equipmentGroupLocationText(members = []) {
  const locations = [...new Set(members.map((item) => String(item.location || "").trim()).filter(Boolean))];
  if (!locations.length) return "";
  if (locations.length <= 2) return `位置：${locations.join("、")}`;
  return `位置：${locations.slice(0, 2).join("、")} 等 ${locations.length} 处`;
}

function equipmentRowHtml(item, relation = "") {
  const status = item.status || "";
  const identifier = equipmentIdentifier(item);
  const rowMeta = [
    item.location ? { label: "位置", value: item.location } : null,
    item.category ? { label: "分类", value: item.category } : null,
  ]
    .filter(Boolean)
    .map((meta) => `<span><b>${escapeHtml(meta.label)}</b>${escapeHtml(meta.value)}</span>`)
    .join("");
  const relationLabel = relation === "main" ? "主" : relation === "child" ? "子" : "";
  const nextPinned = !item.manual_pinned;
  const pinButton = canWrite()
    ? `<button class="manual-pin-button ${item.manual_pinned ? "active" : ""}" type="button"
        data-manual-pin-id="${item.id}" data-manual-pin-next="${nextPinned ? "1" : "0"}"
        aria-label="${item.manual_pinned ? "取消手动置顶" : "手动置顶"}"
        title="${item.manual_pinned ? "取消手动置顶" : "手动置顶（最多3台）"}">${item.manual_pinned ? "★" : "☆"}</button>`
    : "";
  return `
    <article class="equipment-row ${relation ? `equipment-row-${relation}` : ""} ${item.id === state.selectedId ? "active" : ""} ${isAutomaticPinned(item) ? "auto-pinned" : ""} ${item.manual_pinned ? "manual-pinned" : ""}"
      role="button" tabindex="0" data-equipment-id="${item.id}">
      <div class="row-main">
        <div class="row-title">
          <strong>${relationLabel ? `<span class="equipment-relation">${relationLabel}</span>` : ""}${escapeHtml(item.name)}</strong>
          ${identifier ? `<span class="row-identifier"><b>${escapeHtml(identifier.label)}</b>${escapeHtml(identifier.value)}</span>` : ""}
        </div>
        <div class="row-side">
          <span class="status-pill ${className(status, "status")}">${escapeHtml(statusLabel(status))}</span>
          <div class="pin-controls">${equipmentPinBadgesHtml(item)}${pinButton}</div>
        </div>
      </div>
      ${rowMeta ? `<div class="row-meta">${rowMeta}</div>` : ""}
      ${item.maintenance_summary ? `
        <div class="maintenance-reminder ${className(item.maintenance_summary.status, "maintenance")}">
          <span class="maintenance-dot" aria-hidden="true"></span>
          <strong>${escapeHtml(maintenanceReminderText(item.maintenance_summary))}</strong>
          <span>${escapeHtml(item.maintenance_summary.title)}</span>
        </div>
      ` : ""}
    </article>
  `;
}

function equipmentGroupHtml(key, title, subtitle, members, relations = []) {
  const expanded = state.expandedEquipmentGroups.has(key);
  const selected = members.some((item) => item.id === state.selectedId);
  const reminders = members.filter((item) => ["overdue", "due_soon"].includes(item.maintenance_summary?.status));
  const reminderStatus = reminders.some((item) => item.maintenance_summary?.status === "overdue") ? "overdue" : "due_soon";
  const manualPinnedCount = members.filter((item) => item.manual_pinned).length;
  const locationText = equipmentGroupLocationText(members);
  return `
    <section class="equipment-group ${selected ? "active" : ""} ${reminders.length ? "auto-pinned" : ""} ${manualPinnedCount ? "manual-pinned" : ""}">
      <div class="equipment-group-head">
        <button class="equipment-group-toggle" type="button" data-equipment-group="${escapeHtml(key)}" aria-expanded="${expanded}">
          <span class="group-chevron" aria-hidden="true">${expanded ? "⌄" : "›"}</span>
          <span class="group-label">
            <strong>${escapeHtml(title)}</strong>
            <span>${escapeHtml(subtitle)}</span>
            ${locationText ? `<span class="group-location">${escapeHtml(locationText)}</span>` : ""}
          </span>
          <span class="group-indicators">
            ${reminders.length ? `<span class="group-reminder ${className(reminderStatus, "maintenance")}">${reminders.length} 项保养置顶</span>` : ""}
            ${manualPinnedCount ? `<span class="pin-badge manual">${manualPinnedCount > 1 ? `${manualPinnedCount} 台置顶` : "已置顶"}</span>` : ""}
          </span>
        </button>
        ${canWrite() ? `<button class="equipment-group-edit" type="button" data-edit-equipment-group="${escapeHtml(key)}" title="修改集合显示信息">编辑</button>` : ""}
      </div>
      ${expanded ? `<div class="equipment-group-items">${members.map((item, index) => equipmentRowHtml(item, relations[index] || "member")).join("")}</div>` : ""}
    </section>
  `;
}

function equipmentGroupDisplay(key, defaultTitle, defaultNote) {
  const setting = state.equipmentGroupSettings[key] || {};
  state.equipmentGroupDefinitions[key] = { key, defaultTitle, defaultNote };
  return {
    title: setting.display_name || defaultTitle,
    note: setting.display_note || defaultNote,
  };
}

function buildEquipmentBlocks() {
  state.equipmentGroupDefinitions = {};
  const byId = new Map(state.equipment.map((item) => [item.id, item]));
  const childrenByParent = new Map();
  state.equipment.forEach((item) => {
    if (item.parent_equipment_id && byId.has(item.parent_equipment_id)) {
      const children = childrenByParent.get(item.parent_equipment_id) || [];
      children.push(item);
      childrenByParent.set(item.parent_equipment_id, children);
    }
  });
  const standaloneByName = new Map();
  state.equipment.forEach((item) => {
    if (item.parent_equipment_id || (childrenByParent.get(item.id) || []).length) return;
    const key = String(item.name || "未命名设备").trim().toLocaleLowerCase("zh-CN");
    const members = standaloneByName.get(key) || [];
    members.push(item);
    standaloneByName.set(key, members);
  });

  const rendered = new Set();
  const blocks = [];
  state.equipment.forEach((item) => {
    const root = item.parent_equipment_id && byId.has(item.parent_equipment_id)
      ? byId.get(item.parent_equipment_id)
      : item;
    if (rendered.has(root.id)) return;
    const children = childrenByParent.get(root.id) || [];
    if (children.length) {
      const members = [root, ...children];
      members.forEach((member) => rendered.add(member.id));
      const key = `parent:${root.id}`;
      const defaultNote = `设备集合 · 1 台主设备 + ${root.child_count || children.length} 台子设备`;
      const display = equipmentGroupDisplay(key, root.name, defaultNote);
      blocks.push({
        key,
        kind: "collection",
        members,
        html: equipmentGroupHtml(
          key,
          display.title,
          display.note,
          members,
          ["main", ...children.map(() => "child")],
        ),
      });
      return;
    }
    const sameNameKey = String(root.name || "未命名设备").trim().toLocaleLowerCase("zh-CN");
    const sameNameMembers = standaloneByName.get(sameNameKey) || [];
    if (sameNameMembers.length > 1) {
      sameNameMembers.forEach((member) => rendered.add(member.id));
      const key = `name:${sameNameKey}`;
      const defaultNote = `同名称设备 · ${sameNameMembers.length} 台`;
      const display = equipmentGroupDisplay(key, root.name, defaultNote);
      blocks.push({
        key,
        kind: "collection",
        members: sameNameMembers,
        html: equipmentGroupHtml(key, display.title, display.note, sameNameMembers),
      });
      return;
    }
    rendered.add(root.id);
    blocks.push({ key: `equipment:${root.id}`, kind: "standalone", members: [root], html: equipmentRowHtml(root) });
  });
  state.equipment.forEach((item) => {
    if (!rendered.has(item.id)) {
      blocks.push({
        key: `equipment:${item.id}`,
        kind: "standalone",
        members: [item],
        html: equipmentRowHtml(item, item.parent_equipment_id ? "child" : ""),
      });
    }
  });
  return blocks;
}

function equipmentBlockPinned(block) {
  return block.members.some((item) => isAutomaticPinned(item) || item.manual_pinned);
}

function equipmentSectionHtml(key, title, note, pinnedBlocks, blocks, sortable = false) {
  const total = pinnedBlocks.length + blocks.length;
  if (!total) return "";
  const sectionNote = pinnedBlocks.length ? `${note} · ${pinnedBlocks.length} 项置顶` : note;
  const blockHtml = (block, index = -1) => `
    <div class="equipment-block ${state.sortMode && sortable && index >= 0 ? "sorting" : ""}">
      <div class="equipment-block-card">${block.html}</div>
      ${state.sortMode && sortable && index >= 0 ? `
        <div class="equipment-order-controls" aria-label="调整顺序">
          <button type="button" data-sort-section="${key}" data-sort-index="${index}" data-sort-direction="-1"
            title="上移" aria-label="上移" ${index === 0 ? "disabled" : ""}>↑</button>
          <button type="button" data-sort-section="${key}" data-sort-index="${index}" data-sort-direction="1"
            title="下移" aria-label="下移" ${index === blocks.length - 1 ? "disabled" : ""}>↓</button>
        </div>
      ` : ""}
    </div>
  `;
  return `
    <section class="equipment-list-section section-${key}" data-equipment-section="${key}">
      <header class="equipment-section-head">
        <span><strong>${escapeHtml(title)}</strong><small>${total}</small></span>
        <em>${escapeHtml(sectionNote)}</em>
      </header>
      <div class="equipment-section-items">
        ${pinnedBlocks.map((block) => blockHtml(block)).join("")}
        ${blocks.map((block, index) => blockHtml(block, index)).join("")}
      </div>
    </section>
  `;
}

function equipmentFiltersActive() {
  return Boolean($("#searchInput").value.trim() || $("#categoryFilter").value || $("#statusFilter").value);
}

function openEquipmentGroupDialog(groupKey) {
  if (!requireWritePermission()) return;
  const definition = state.equipmentGroupDefinitions[groupKey];
  if (!definition) return;
  const setting = state.equipmentGroupSettings[groupKey] || {};
  const form = $("#equipmentGroupForm");
  form.reset();
  form.elements.group_key.value = groupKey;
  form.elements.display_name.value = setting.display_name || "";
  form.elements.display_note.value = setting.display_note || "";
  form.elements.display_name.placeholder = definition.defaultTitle;
  form.elements.display_note.placeholder = definition.defaultNote;
  $("#equipmentGroupDefaultPreview").textContent = `默认显示：${definition.defaultTitle} · ${definition.defaultNote}`;
  $("#equipmentGroupDialog").showModal();
  requestAnimationFrame(() => form.elements.display_name.focus());
}

function renderEquipmentList() {
  const list = $("#equipmentList");
  const sortButton = $("#sortModeBtn");
  $$("[data-equipment-section]", list).forEach((section) => {
    const items = $(".equipment-section-items", section);
    if (items) state.equipmentSectionScroll[section.dataset.equipmentSection] = items.scrollTop;
  });
  const filterActive = equipmentFiltersActive();
  if (filterActive) state.sortMode = false;
  sortButton.textContent = state.sortMode ? "完成" : "排序";
  sortButton.classList.toggle("active", state.sortMode);
  sortButton.toggleAttribute("disabled", !canWrite() || filterActive);
  sortButton.title = filterActive ? "请先清空搜索和筛选条件" : "调整设备显示顺序";

  if (!state.equipment.length) {
    list.classList.remove("split-regions");
    list.innerHTML = `<div class="mini-empty">暂无设备</div>`;
    return;
  }

  const blocks = buildEquipmentBlocks();
  const sections = {
    pinnedCollections: blocks.filter((block) => equipmentBlockPinned(block) && block.kind === "collection"),
    pinnedStandalone: blocks.filter((block) => equipmentBlockPinned(block) && block.kind === "standalone"),
    collections: blocks.filter((block) => !equipmentBlockPinned(block) && block.kind === "collection"),
    standalone: blocks.filter((block) => !equipmentBlockPinned(block) && block.kind === "standalone"),
  };
  const sectionMarkup = [
    equipmentSectionHtml("collections", "设备集合", "主子设备与同名称设备", sections.pinnedCollections, sections.collections, true),
    equipmentSectionHtml("standalone", "独立设备", "未归入集合的设备", sections.pinnedStandalone, sections.standalone, true),
  ].filter(Boolean);
  list.classList.toggle("split-regions", sectionMarkup.length === 2);
  list.innerHTML = sectionMarkup.join("");
  requestAnimationFrame(() => {
    $$("[data-equipment-section]", list).forEach((section) => {
      const items = $(".equipment-section-items", section);
      if (items) items.scrollTop = state.equipmentSectionScroll[section.dataset.equipmentSection] || 0;
    });
  });

  $$("[data-equipment-group]", list).forEach((button) => {
    button.addEventListener("click", () => {
      const key = button.dataset.equipmentGroup;
      if (state.expandedEquipmentGroups.has(key)) state.expandedEquipmentGroups.delete(key);
      else state.expandedEquipmentGroups.add(key);
      renderEquipmentList();
    });
  });

  $$('[data-edit-equipment-group]', list).forEach((button) => {
    button.addEventListener("click", () => openEquipmentGroupDialog(button.dataset.editEquipmentGroup));
  });

  $$(".equipment-row", list).forEach((row) => {
    row.addEventListener("click", () => selectEquipment(row.dataset.equipmentId));
    row.addEventListener("keydown", (event) => {
      if (event.target !== row || !["Enter", " "].includes(event.key)) return;
      event.preventDefault();
      selectEquipment(row.dataset.equipmentId);
    });
  });

  $$('[data-manual-pin-id]', list).forEach((button) => {
    button.addEventListener("click", async (event) => {
      event.stopPropagation();
      if (!requireWritePermission()) return;
      button.disabled = true;
      try {
        await api(`/api/equipment/${button.dataset.manualPinId}/pin`, {
          method: "PUT",
          body: JSON.stringify({ pinned: button.dataset.manualPinNext === "1" }),
        });
        await loadAll(true);
      } catch (error) {
        button.disabled = false;
        await handleWriteError(error);
      }
    });
  });

  $$('[data-sort-section]', list).forEach((button) => {
    button.addEventListener("click", async () => {
      const sectionKey = button.dataset.sortSection;
      const sourceIndex = Number(button.dataset.sortIndex);
      const targetIndex = sourceIndex + Number(button.dataset.sortDirection);
      const sectionBlocks = sections[sectionKey];
      if (!sectionBlocks || targetIndex < 0 || targetIndex >= sectionBlocks.length) return;
      const reordered = [...sectionBlocks];
      [reordered[sourceIndex], reordered[targetIndex]] = [reordered[targetIndex], reordered[sourceIndex]];
      const equipmentIds = reordered.flatMap((block) => block.members.map((item) => item.id));
      $$("[data-sort-section]", list).forEach((control) => { control.disabled = true; });
      try {
        await api("/api/equipment-order", {
          method: "PUT",
          body: JSON.stringify({ equipment_ids: equipmentIds }),
        });
        await loadAll(true);
      } catch (error) {
        await handleWriteError(error);
        renderEquipmentList();
      }
    });
  });
}

async function selectEquipment(id) {
  state.selectedId = id;
  state.selected = await api(`/api/equipment/${id}`);
  renderEquipmentList();
  renderDetail();
}

function renderDetail() {
  const pane = $("#detailPane");
  const item = state.selected;
  if (!item) {
    pane.innerHTML = `
      <div class="empty-state">
        <div>
          <h2>暂无设备</h2>
          <button class="solid-button" type="button" id="emptyNewBtn" ${adminDisabledAttr()}>新建设备</button>
        </div>
      </div>
    `;
    $("#emptyNewBtn")?.addEventListener("click", () => {
      if (isAdmin()) openEquipmentDialog();
    });
    return;
  }

  const entries = (item.entries || []).filter((entry) => state.entryFilter === "all" || entry.type === state.entryFilter);
  const maintenancePlans = item.maintenance_plans || [];
  const detailMeta = [item.code, item.category, item.location].filter(Boolean).join(" · ");
  const overviewCells = [
    infoCell("状态", `<span class="status-pill ${className(item.status, "status")}">${escapeHtml(statusLabel(item.status))}</span>`),
    item.owner ? infoCell("责任部门/人", escapeHtml(item.owner)) : "",
    item.manufacturer || item.model ? infoCell("设备供应商/型号", escapeHtml([item.manufacturer, item.model].filter(Boolean).join(" / "))) : "",
    item.warranty_until ? infoCell("质保截止", escapeHtml(formatDate(item.warranty_until))) : "",
  ].filter(Boolean).join("");
  pane.innerHTML = `
    <div class="detail-head">
      <div class="detail-title">
        <h2>${escapeHtml(item.name)}</h2>
        ${detailMeta ? `<p>${escapeHtml(detailMeta)}</p>` : ""}
      </div>
      <div class="detail-actions">
        <button class="text-button" type="button" id="editEquipmentBtn" ${writeDisabledAttr()}>编辑设备</button>
        <button class="text-button" type="button" id="copyEquipmentBtn" ${adminDisabledAttr()}>复制设备</button>
        <button class="solid-button" type="button" id="newEntryBtn" ${adminDisabledAttr()}>新增记录</button>
      </div>
    </div>

    ${overviewCells ? `<div class="overview-grid">${overviewCells}</div>` : ""}

    <div class="content-band">
      <div class="band-head"><h3>设备主档</h3></div>
      <div class="band-body">
        ${renderFieldTable(item)}
        ${renderTags(item.tags)}
        ${renderAttachments(item.attachments)}
      </div>
    </div>

    <div class="content-band maintenance-band">
      <div class="band-head">
        <div>
          <h3>保养计划</h3>
          ${item.maintenance_summary ? `<span class="band-subtitle">${escapeHtml(maintenanceReminderText(item.maintenance_summary))}</span>` : ""}
        </div>
        <button class="text-button" type="button" id="newMaintenancePlanBtn" ${adminDisabledAttr()}>+ 新增计划</button>
      </div>
      <div class="band-body">
        ${renderMaintenancePlans(maintenancePlans)}
      </div>
    </div>

    <div class="content-band records-band">
      <div class="band-head">
        <h3>记录</h3>
        <div class="tabs">
          ${Object.keys(labels.type)
            .map(
              (type) =>
                `<button class="tab-button ${state.entryFilter === type ? "active" : ""}" type="button" data-entry-filter="${type}">${labels.type[type]}</button>`,
            )
            .join("")}
        </div>
      </div>
      <div class="band-body">
        <div class="entry-list">
          ${
            entries.length
              ? entries.map((entry) => renderEntry(entry)).join("")
              : `<div class="mini-empty">暂无记录</div>`
          }
        </div>
      </div>
    </div>
  `;

  $("#editEquipmentBtn").addEventListener("click", () => {
    if (requireWritePermission()) openEquipmentDialog(item);
  });
  $("#copyEquipmentBtn").addEventListener("click", () => {
    if (isAdmin()) openEquipmentDialog(item, true);
  });
  $("#newEntryBtn").addEventListener("click", () => {
    if (isAdmin()) openEntryDialog();
  });
  $("#newMaintenancePlanBtn").addEventListener("click", () => {
    if (isAdmin()) openMaintenancePlanDialog();
  });
  $$("[data-edit-maintenance-plan]", pane).forEach((button) => {
    button.addEventListener("click", () => {
      const plan = maintenancePlans.find((candidate) => candidate.id === button.dataset.editMaintenancePlan);
      if (requireWritePermission()) openMaintenancePlanDialog(plan);
    });
  });
  $$("[data-copy-maintenance-plan]", pane).forEach((button) => {
    button.addEventListener("click", () => {
      const plan = maintenancePlans.find((candidate) => candidate.id === button.dataset.copyMaintenancePlan);
      if (isAdmin() && plan) openMaintenancePlanDialog(plan, true);
    });
  });
  $$("[data-record-maintenance-plan]", pane).forEach((button) => {
    button.addEventListener("click", () => {
      const plan = maintenancePlans.find((candidate) => candidate.id === button.dataset.recordMaintenancePlan);
      if (isAdmin() && plan) openEntryDialog(null, plan);
    });
  });
  $$("[data-entry-filter]", pane).forEach((button) => {
    button.addEventListener("click", () => {
      state.entryFilter = button.dataset.entryFilter;
      renderDetail();
    });
  });
  $$("[data-edit-entry]", pane).forEach((button) => {
    button.addEventListener("click", () => {
      const entry = (state.selected.entries || []).find((candidate) => candidate.id === button.dataset.editEntry);
      if (requireWritePermission()) openEntryDialog(entry);
    });
  });
  $$("[data-copy-entry]", pane).forEach((button) => {
    button.addEventListener("click", () => {
      const entry = (state.selected.entries || []).find((candidate) => candidate.id === button.dataset.copyEntry);
      if (isAdmin() && entry) openEntryDialog(entry, null, true);
    });
  });
  $$("[data-preview-attachment]", pane).forEach((button) => {
    button.addEventListener("click", () => {
      previewAttachment(
        button.dataset.previewUrl,
        button.dataset.previewName,
        button.dataset.previewType,
      );
    });
  });
}

function maintenancePlanVisual(plan) {
  if (!plan.active) return { status: "paused", label: "已暂停" };
  const today = Date.parse(`${localToday()}T00:00:00`);
  const due = Date.parse(`${plan.next_due_date}T00:00:00`);
  const days = Math.round((due - today) / 86400000);
  if (days < 0) return { status: "overdue", label: `逾期 ${Math.abs(days)} 天` };
  if (days <= Number(plan.reminder_days || 0)) {
    return { status: "due_soon", label: days === 0 ? "今天到期" : `${days} 天后到期` };
  }
  return { status: "scheduled", label: "进行中" };
}

function renderMaintenancePlans(plans = []) {
  if (!plans.length) {
    return `<div class="mini-empty maintenance-empty">尚未设置保养计划</div>`;
  }
  return `
    <div class="maintenance-plan-grid">
      ${plans
        .map((plan) => {
          const visual = maintenancePlanVisual(plan);
          return `
            <article class="maintenance-plan-card ${className(visual.status, "maintenance")}">
              <div class="maintenance-plan-head">
                <div>
                  <div class="maintenance-plan-title">${escapeHtml(plan.title)}</div>
                  <span class="maintenance-state">${escapeHtml(visual.label)}</span>
                </div>
                <div class="maintenance-plan-actions">
                  <button class="text-button compact" type="button" data-record-maintenance-plan="${plan.id}" ${adminDisabledAttr()}>登记保养</button>
                  <button class="text-button compact" type="button" data-copy-maintenance-plan="${plan.id}" ${adminDisabledAttr()}>复制</button>
                  <button class="text-button compact" type="button" data-edit-maintenance-plan="${plan.id}" ${writeDisabledAttr()}>编辑</button>
                </div>
              </div>
              <div class="maintenance-plan-meta">
                <div><span>下次保养</span><strong>${escapeHtml(formatDate(plan.next_due_date))}</strong></div>
                <div><span>周期</span><strong>每 ${escapeHtml(plan.cycle_days)} 天</strong></div>
                ${plan.owner ? `<div><span>负责人</span><strong>${escapeHtml(plan.owner)}</strong></div>` : ""}
                <div><span>提前提醒</span><strong>${escapeHtml(plan.reminder_days)} 天</strong></div>
                ${plan.last_completed_date ? `<div><span>上次完成</span><strong>${escapeHtml(formatDate(plan.last_completed_date))}</strong></div>` : ""}
                <div><span>关联记录</span><strong>${escapeHtml(plan.linked_entry_count || 0)} 条</strong></div>
                ${plan.updated_by ? `<div><span>最后编辑人</span><strong>${escapeHtml(plan.updated_by)}</strong></div>` : ""}
              </div>
              ${plan.content ? `<p class="maintenance-plan-content">${escapeHtml(plan.content)}</p>` : ""}
            </article>
          `;
        })
        .join("")}
    </div>
  `;
}

function infoCell(label, value) {
  return `<div class="info-cell"><span>${escapeHtml(label)}</span><strong>${value}</strong></div>`;
}

function renderFieldTable(item, type = "equipment") {
  const rows =
    type === "entry"
        ? Object.entries(item.custom_fields || {})
        : [
          ["设备编号", item.code],
          ["设备关系", item.parent_equipment_id ? `子设备 · 所属 ${item.parent_name || "主设备"}` : item.child_count ? `主设备 · ${item.child_count} 台子设备` : ""],
          ["固定资产编号", item.asset_number],
          ["分类", item.category],
          ["状态", statusLabel(item.status, "equipmentStatus")],
          ["位置", item.location],
          ["责任部门/人", item.owner],
          ["设备供应商", item.manufacturer],
          ["供应商联系方式", item.supplier_contact],
          ["型号", item.model],
          ["序列号", item.serial_number],
          ["设备电压", item.voltage],
          ["设备电流", item.current],
          ["设备功率", item.power],
          ["购置日期", item.purchase_date ? formatDate(item.purchase_date) : ""],
          ["质保时间", item.warranty_months ? `${item.warranty_months} 个月` : ""],
          ["质保截止", item.warranty_until ? formatDate(item.warranty_until) : ""],
          ["购买渠道", item.purchase_channel],
          ["最后编辑人", item.updated_by],
          ["备注", item.notes],
          ...Object.entries(item.custom_fields || {}),
        ];

  const visibleRows = rows.filter(([, value]) => value !== undefined && value !== null && String(value).trim() !== "");
  if (!visibleRows.length) return "";

  return `<div class="field-grid">${visibleRows
    .map(([key, value]) => `<div class="field-item${key === "备注" ? " wide" : ""}"><span>${escapeHtml(key)}</span><strong>${escapeHtml(value)}</strong></div>`)
    .join("")}</div>`;
}

function renderEntry(entry) {
  return `
    <article class="entry-item">
      <div class="entry-top">
        <div class="entry-heading">
          <div class="entry-title">${escapeHtml(entry.title)}</div>
          <div class="entry-meta">
            <span class="type-pill">${escapeHtml(labels.type[entry.type] || entry.type)}</span>
            <span class="status-pill ${className(entry.status, "status")}">${escapeHtml(statusLabel(entry.status, "entryStatus"))}</span>
            <span class="severity-pill ${className(entry.severity, "severity")}">${escapeHtml(statusLabel(entry.severity, "severity"))}</span>
            ${entry.event_date ? `<span>${escapeHtml(formatDate(entry.event_date))}</span>` : ""}
            ${entry.updated_by ? `<span>最后编辑：${escapeHtml(entry.updated_by)}</span>` : ""}
          </div>
          ${entry.maintenance_plan_title ? `<div class="entry-plan-link">关联计划 · ${escapeHtml(entry.maintenance_plan_title)}</div>` : ""}
        </div>
        <div class="maintenance-plan-actions">
          <button class="text-button compact" type="button" data-copy-entry="${entry.id}" ${adminDisabledAttr()}>复制</button>
          <button class="text-button compact" type="button" data-edit-entry="${entry.id}" ${writeDisabledAttr()}>编辑</button>
        </div>
      </div>
      ${entry.content ? `<p class="entry-content">${escapeHtml(entry.content)}</p>` : ""}
      ${renderFieldTable(entry, "entry")}
      ${renderTags(entry.tags)}
      ${renderAttachments(entry.attachments)}
    </article>
  `;
}

function renderTags(tags = []) {
  if (!tags.length) return "";
  return `<div class="tag-row">${tags.map((tag) => `<span class="tag">${escapeHtml(tag)}</span>`).join("")}</div>`;
}

function renderAttachments(attachments = []) {
  if (!attachments.length) return "";
  return `
    <div class="attachment-list">
      ${attachments
        .map(
          (file) => `
            <div class="attachment-item">
              <button
                class="attachment-link"
                type="button"
                data-preview-attachment
                data-preview-url="${escapeHtml(withAppBase(file.url))}"
                data-preview-name="${escapeHtml(file.filename)}"
                data-preview-type="${escapeHtml(file.content_type || "")}">
                ◫ 预览 ${escapeHtml(file.filename)}
              </button>
              <a class="attachment-download" href="${escapeHtml(withAppBase(file.url))}" download title="下载 ${escapeHtml(file.filename)}">↓</a>
            </div>`,
        )
        .join("")}
    </div>
  `;
}

function previewAttachment(url, filename, contentType = "") {
  const dialog = $("#attachmentPreviewDialog");
  const body = $("#attachmentPreviewBody");
  const extension = String(filename || "").split(".").pop().toLowerCase();
  const isImage = contentType.startsWith("image/") || ["png", "jpg", "jpeg", "webp", "gif"].includes(extension);
  const isPdf = contentType === "application/pdf" || extension === "pdf";
  const isText = contentType.startsWith("text/") || ["txt", "csv"].includes(extension);

  $("#attachmentPreviewTitle").textContent = filename || "附件";
  $("#attachmentOpenBtn").href = url;
  $("#attachmentDownloadBtn").href = url;
  $("#attachmentDownloadBtn").download = filename || "attachment";
  body.replaceChildren();

  if (isImage) {
    const image = document.createElement("img");
    image.className = "preview-image";
    image.src = url;
    image.alt = filename || "附件图片";
    body.appendChild(image);
  } else if (isPdf || isText) {
    const frame = document.createElement("iframe");
    frame.className = "preview-frame";
    frame.src = url;
    frame.title = filename || "附件预览";
    body.appendChild(frame);
  } else {
    const message = document.createElement("div");
    message.className = "preview-unavailable";
    message.innerHTML = `<strong>此格式无法在浏览器中可靠预览</strong><span>请下载后使用本地软件打开。</span>`;
    body.appendChild(message);
  }

  dialog.showModal();
}

function equipmentOptionLabel(item) {
  const identifier = equipmentIdentifier(item);
  return [
    item.name || "未命名设备",
    identifier ? `${identifier.label}：${identifier.value}` : "",
    item.location ? `位置：${item.location}` : "",
  ].filter(Boolean).join(" · ");
}

function parentEquipmentSearchText(item) {
  return [
    item.name,
    item.code,
    item.asset_number,
    item.serial_number,
    item.model,
    item.location,
    item.category,
    item.owner,
    statusLabel(item.status),
  ].filter(Boolean).join(" ").toLocaleLowerCase("zh-CN");
}

function parentEquipmentMetaHtml(item) {
  return [
    ["设备编号", item.code],
    ["序列号", item.serial_number],
    ["型号", item.model],
    ["位置", item.location],
    ["分类", item.category],
    ["责任部门/人", item.owner],
  ]
    .filter(([, value]) => value)
    .map(([label, value]) => `<span><b>${escapeHtml(label)}</b>${escapeHtml(value)}</span>`)
    .join("");
}

function renderParentEquipmentSelection() {
  const input = $("#equipmentForm").elements.parent_equipment_id;
  const selected = state.parentEquipmentCandidates.find((item) => item.id === input.value);
  const current = $("#parentEquipmentCurrent");
  if (!selected) {
    current.innerHTML = `<strong>未关联主设备</strong><small>当前设备将作为独立设备或主设备</small>`;
    return;
  }
  const identifier = equipmentIdentifier(selected);
  current.innerHTML = `
    <strong>${escapeHtml(selected.name || "未命名设备")}</strong>
    <small>${escapeHtml([
      identifier ? `${identifier.label}：${identifier.value}` : "暂无编号/序列号",
      selected.location ? `位置：${selected.location}` : "",
    ].filter(Boolean).join(" · "))}</small>
  `;
}

function renderParentEquipmentOptions(query = "") {
  const input = $("#equipmentForm").elements.parent_equipment_id;
  const normalized = String(query || "").trim().toLocaleLowerCase("zh-CN");
  const candidates = state.parentEquipmentCandidates.filter((item) => !normalized || parentEquipmentSearchText(item).includes(normalized));
  const container = $("#parentEquipmentOptions");
  if (!candidates.length) {
    container.innerHTML = `<div class="parent-equipment-empty">没有找到符合条件的主设备</div>`;
    return;
  }
  container.innerHTML = candidates.map((item) => {
    const selected = item.id === input.value;
    const details = parentEquipmentMetaHtml(item);
    return `
      <button class="parent-equipment-option ${selected ? "selected" : ""}" type="button" data-parent-equipment-id="${escapeHtml(item.id)}">
        <span class="parent-equipment-option-head">
          <strong>${escapeHtml(item.name || "未命名设备")}</strong>
          ${item.status ? `<span class="status-pill ${className(item.status, "status")}">${escapeHtml(statusLabel(item.status))}</span>` : ""}
        </span>
        <span class="parent-equipment-option-meta">${details || `<span class="muted">暂无编号、型号或位置信息</span>`}</span>
        ${selected ? `<span class="parent-equipment-selected-mark">✓ 当前选择</span>` : ""}
      </button>
    `;
  }).join("");
}

function openParentEquipmentDialog() {
  const trigger = $("#chooseParentEquipmentBtn");
  if (trigger.disabled) return;
  const search = $("#parentEquipmentSearchInput");
  search.value = "";
  renderParentEquipmentOptions();
  $("#parentEquipmentDialog").showModal();
  requestAnimationFrame(() => search.focus());
}

function setEquipmentParentOptions(input, items, selectedId, currentId = "", currentHasChildren = false, selectedLabel = "") {
  const candidates = currentHasChildren
    ? []
    : items.filter((item) => !item.parent_equipment_id && item.id !== currentId);
  if (selectedId && !candidates.some((item) => item.id === selectedId)) {
    candidates.push({ id: selectedId, name: selectedLabel || "当前主设备" });
  }
  state.parentEquipmentCandidates = candidates;
  input.value = candidates.some((item) => item.id === selectedId) ? selectedId : "";
  $("#chooseParentEquipmentBtn").disabled = currentHasChildren;
  $("#parentEquipmentHint").textContent = currentHasChildren
    ? "当前设备已有子设备，不能再归入其他主设备。"
    : "选择后作为该主设备的子设备；目前支持一层主从关系。";
  renderParentEquipmentSelection();
}

async function populateEquipmentParentOptions(select, selectedId, currentId = "", currentHasChildren = false, selectedLabel = "") {
  const result = await api("/api/equipment");
  setEquipmentParentOptions(select, result.items || [], selectedId, currentId, currentHasChildren, selectedLabel);
}

function setCopyTargetOptions(select, items, selectedId) {
  select.innerHTML = items
    .filter(Boolean)
    .map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(equipmentOptionLabel(item))}</option>`)
    .join("");
  if (items.some((item) => item?.id === selectedId)) select.value = selectedId;
}

async function populateCopyTargetOptions(select, selectedId) {
  const result = await api("/api/equipment");
  setCopyTargetOptions(select, result.items || [], selectedId);
}

async function loadEntryTargetPlans(equipmentId) {
  const form = $("#entryForm");
  const detail = equipmentId === state.selected?.id ? state.selected : await api(`/api/equipment/${equipmentId}`);
  if (!state.copyingEntry || form.elements.copy_target_equipment_id.value !== equipmentId) return;
  const selectedPlanId = equipmentId === state.selected?.id ? state.entryCopySourcePlanId : "";
  renderEntryMaintenancePlanOptions(selectedPlanId, detail?.maintenance_plans || []);
  toggleEntryMaintenancePlanField();
}

function openEquipmentDialog(item = null, copy = false) {
  if (!canWrite()) {
    requireWritePermission();
    return;
  }
  if (copy && !isAdmin()) return;
  if (!item && !isAdmin()) return;
  const form = $("#equipmentForm");
  form.reset();
  state.copyingEquipment = Boolean(copy && item);
  state.editingEquipmentId = state.copyingEquipment ? "" : item?.id || "";
  state.equipmentAttachments = item?.attachments ? [...item.attachments] : [];
  $("#equipmentDialogTitle").textContent = state.copyingEquipment ? "复制设备（修改后保存）" : item ? "编辑设备" : "新建设备";
  $("#deleteEquipmentBtn").style.display = item && !state.copyingEquipment && isAdmin() ? "inline-flex" : "none";

  const parentSelect = form.elements.parent_equipment_id;
  const selectedParentId = item?.parent_equipment_id || "";
  const currentId = state.copyingEquipment ? "" : item?.id || "";
  const currentHasChildren = !state.copyingEquipment && Number(item?.child_count || 0) > 0;
  setEquipmentParentOptions(parentSelect, state.equipment, selectedParentId, currentId, currentHasChildren, item?.parent_name || "");
  populateEquipmentParentOptions(parentSelect, selectedParentId, currentId, currentHasChildren, item?.parent_name || "").catch(handleWriteError);

  for (const field of ["name", "code", "asset_number", "category", "status", "location", "owner", "manufacturer", "supplier_contact", "model", "serial_number", "voltage", "current", "power", "purchase_date", "warranty_months", "warranty_until", "purchase_channel", "notes"]) {
    if (form.elements[field]) form.elements[field].value = item?.[field] || "";
  }
  form.elements.tags.value = (item?.tags || []).join(", ");
  form.elements.warranty_until.classList.remove("auto-calculated");

  renderKvList($("#equipmentFields"), item?.custom_fields || {});
  renderAttachmentEditor("equipmentAttachments", state.equipmentAttachments, removeEquipmentAttachment);
  $("#equipmentFileInput").disabled = !isAdmin();
  $("#equipmentDialog").showModal();
}

function openMaintenancePlanDialog(plan = null, copy = false) {
  if (!canWrite()) {
    requireWritePermission();
    return;
  }
  if (copy && !isAdmin()) return;
  if (!plan && !isAdmin()) return;
  const form = $("#maintenancePlanForm");
  form.reset();
  state.copyingMaintenancePlan = Boolean(copy && plan);
  state.editingMaintenancePlanId = state.copyingMaintenancePlan ? "" : plan?.id || "";
  $("#maintenancePlanDialogTitle").textContent = state.copyingMaintenancePlan ? "复制保养计划（修改后保存）" : plan ? "编辑保养计划" : "新增保养计划";
  $("#deleteMaintenancePlanBtn").style.display = plan && !state.copyingMaintenancePlan && isAdmin() ? "inline-flex" : "none";
  for (const field of ["title", "owner", "cycle_days", "next_due_date", "reminder_days", "last_completed_date", "content"]) {
    if (form.elements[field]) form.elements[field].value = plan?.[field] ?? "";
  }
  form.elements.active.value = plan?.active === false ? "0" : "1";
  if (!plan) {
    const due = new Date();
    due.setDate(due.getDate() + 90);
    const localDue = new Date(due.getTime() - due.getTimezoneOffset() * 60000);
    form.elements.cycle_days.value = "90";
    form.elements.reminder_days.value = "7";
    form.elements.next_due_date.value = localDue.toISOString().slice(0, 10);
  }
  const targetField = $("#maintenancePlanCopyTargetField");
  targetField.hidden = !state.copyingMaintenancePlan;
  if (state.copyingMaintenancePlan) {
    const select = form.elements.copy_target_equipment_id;
    setCopyTargetOptions(select, [state.selected], state.selectedId);
    populateCopyTargetOptions(select, state.selectedId).catch(handleWriteError);
  }
  form.elements.next_due_date.classList.remove("auto-calculated");
  $("#maintenancePlanDialog").showModal();
}

function renderEntryMaintenancePlanOptions(selectedId = "", plans = state.selected?.maintenance_plans || []) {
  const select = $("#entryForm").elements.maintenance_plan_id;
  select.innerHTML = [
    `<option value="">不关联计划</option>`,
    ...plans.map(
      (plan) => `<option value="${escapeHtml(plan.id)}">${escapeHtml(plan.title)}${plan.active ? "" : "（已暂停）"}</option>`,
    ),
  ].join("");
  select.value = plans.some((plan) => plan.id === selectedId) ? selectedId : "";
}

function toggleEntryMaintenancePlanField() {
  const form = $("#entryForm");
  const isMaintenance = form.elements.type.value === "maintenance";
  $("#entryMaintenancePlanField").hidden = !isMaintenance;
  if (!isMaintenance) form.elements.maintenance_plan_id.value = "";
}

function openEntryDialog(entry = null, plan = null, copy = false) {
  if (!canWrite()) {
    requireWritePermission();
    return;
  }
  if (copy && !isAdmin()) return;
  if (!entry && !isAdmin()) return;
  const form = $("#entryForm");
  form.reset();
  state.copyingEntry = Boolean(copy && entry);
  state.entryCopySourcePlanId = state.copyingEntry ? entry?.maintenance_plan_id || "" : "";
  state.editingEntryId = state.copyingEntry ? "" : entry?.id || "";
  state.entryAttachments = entry?.attachments ? [...entry.attachments] : [];
  $("#entryDialogTitle").textContent = state.copyingEntry ? "复制记录（修改后保存）" : entry ? "编辑记录" : "新增记录";
  $("#deleteEntryBtn").style.display = entry && !state.copyingEntry && isAdmin() ? "inline-flex" : "none";
  renderEntryMaintenancePlanOptions(entry?.maintenance_plan_id || plan?.id || "");
  const targetField = $("#entryCopyTargetField");
  targetField.hidden = !state.copyingEntry;
  if (state.copyingEntry) {
    const select = form.elements.copy_target_equipment_id;
    setCopyTargetOptions(select, [state.selected], state.selectedId);
    populateCopyTargetOptions(select, state.selectedId).catch(handleWriteError);
  }

  for (const field of ["type", "title", "event_date", "status", "severity", "content"]) {
    if (form.elements[field]) form.elements[field].value = entry?.[field] || "";
  }
  if (!entry) {
    form.elements.type.value = plan ? "maintenance" : state.entryFilter !== "all" ? state.entryFilter : "fault";
    form.elements.title.value = plan ? `${plan.title}保养记录` : "";
    form.elements.event_date.value = plan ? localToday() : "";
    form.elements.status.value = plan ? "resolved" : "open";
    form.elements.severity.value = "none";
    form.elements.maintenance_plan_id.value = plan?.id || "";
  }
  toggleEntryMaintenancePlanField();
  form.elements.tags.value = (entry?.tags || []).join(", ");
  renderKvList($("#entryFields"), entry?.custom_fields || {});
  renderAttachmentEditor("entryAttachments", state.entryAttachments, removeEntryAttachment);
  $("#entryFileInput").disabled = !isAdmin();
  $("#entryDialog").showModal();
}

function renderKvList(container, values = {}) {
  container.innerHTML = "";
  const entries = Object.entries(values);
  if (!entries.length) addKvRow(container);
  entries.forEach(([key, value]) => addKvRow(container, key, value));
}

function addKvRow(container, key = "", value = "") {
  const row = document.createElement("div");
  row.className = "kv-row";
  row.innerHTML = `
    <input class="kv-key" placeholder="字段名" value="${escapeHtml(key)}" />
    <input class="kv-value" placeholder="内容" value="${escapeHtml(value)}" />
    <button class="icon-button ghost" type="button" title="删除">×</button>
  `;
  $("button", row).addEventListener("click", () => row.remove());
  container.appendChild(row);
}

function collectKv(container) {
  const result = {};
  $$(".kv-row", container).forEach((row) => {
    const key = $(".kv-key", row).value.trim();
    const value = $(".kv-value", row).value.trim();
    if (key) result[key] = value;
  });
  return result;
}

function renderAttachmentEditor(containerId, attachments, removeHandler) {
  const container = $(`#${containerId}`);
  if (!attachments.length) {
    container.innerHTML = `<span class="mini-empty">暂无附件</span>`;
    return;
  }
  container.innerHTML = attachments
    .map(
      (file) => `
        <span class="attachment-link">
          ⇱ ${escapeHtml(file.filename)}
          ${isAdmin() ? `<button class="icon-button ghost" type="button" title="移除" data-remove-attachment="${file.id}">×</button>` : ""}
        </span>
      `,
    )
    .join("");
  $$("[data-remove-attachment]", container).forEach((button) => {
    button.addEventListener("click", () => removeHandler(button.dataset.removeAttachment));
  });
}

function removeEquipmentAttachment(id) {
  state.equipmentAttachments = state.equipmentAttachments.filter((file) => file.id !== id);
  renderAttachmentEditor("equipmentAttachments", state.equipmentAttachments, removeEquipmentAttachment);
}

function removeEntryAttachment(id) {
  state.entryAttachments = state.entryAttachments.filter((file) => file.id !== id);
  renderAttachmentEditor("entryAttachments", state.entryAttachments, removeEntryAttachment);
}

async function uploadFiles(files, target) {
  if (!isAdmin()) {
    alert("仅管理员可以上传或移除附件。");
    return;
  }
  const uploaded = [];
  for (const file of files) {
    const dataUrl = await readFileAsDataUrl(file);
    const dataBase64 = dataUrl.split(",")[1] || "";
    uploaded.push(
      await api("/api/attachments", {
        method: "POST",
        body: JSON.stringify({
          filename: file.name,
          content_type: file.type || "application/octet-stream",
          data_base64: dataBase64,
        }),
      }),
    );
  }
  if (target === "equipment") {
    state.equipmentAttachments.push(...uploaded);
    renderAttachmentEditor("equipmentAttachments", state.equipmentAttachments, removeEquipmentAttachment);
  } else {
    state.entryAttachments.push(...uploaded);
    renderAttachmentEditor("entryAttachments", state.entryAttachments, removeEntryAttachment);
  }
}

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

function equipmentPayload() {
  const form = $("#equipmentForm");
  return {
    name: form.elements.name.value,
    parent_equipment_id: form.elements.parent_equipment_id.value,
    code: form.elements.code.value,
    asset_number: form.elements.asset_number.value,
    category: form.elements.category.value,
    status: form.elements.status.value,
    location: form.elements.location.value,
    owner: form.elements.owner.value,
    manufacturer: form.elements.manufacturer.value,
    supplier_contact: form.elements.supplier_contact.value,
    model: form.elements.model.value,
    serial_number: form.elements.serial_number.value,
    voltage: form.elements.voltage.value,
    current: form.elements.current.value,
    power: form.elements.power.value,
    purchase_date: form.elements.purchase_date.value,
    warranty_months: form.elements.warranty_months.value,
    warranty_until: form.elements.warranty_until.value,
    purchase_channel: form.elements.purchase_channel.value,
    notes: form.elements.notes.value,
    tags: toTags(form.elements.tags.value),
    custom_fields: collectKv($("#equipmentFields")),
    attachments: state.equipmentAttachments,
  };
}

function entryPayload() {
  const form = $("#entryForm");
  return {
    maintenance_plan_id: form.elements.maintenance_plan_id.value,
    type: form.elements.type.value,
    title: form.elements.title.value,
    event_date: form.elements.event_date.value,
    status: form.elements.status.value,
    severity: form.elements.severity.value,
    content: form.elements.content.value,
    tags: toTags(form.elements.tags.value),
    custom_fields: collectKv($("#entryFields")),
    attachments: state.entryAttachments,
  };
}

function maintenancePlanPayload() {
  const form = $("#maintenancePlanForm");
  return {
    title: form.elements.title.value,
    owner: form.elements.owner.value,
    cycle_days: Number(form.elements.cycle_days.value),
    next_due_date: form.elements.next_due_date.value,
    reminder_days: Number(form.elements.reminder_days.value),
    active: form.elements.active.value === "1",
    last_completed_date: form.elements.last_completed_date.value,
    content: form.elements.content.value,
  };
}

function debounce(fn, wait = 220) {
  let timer = 0;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), wait);
  };
}

function bindEvents() {
  $("#loginBtn").addEventListener("click", openLoginDialog);
  $("#logoutBtn").addEventListener("click", logout);
  $("#refreshBtn").addEventListener("click", () => loadAll(true));
  $("#newEquipmentBtn").addEventListener("click", () => {
    if (isAdmin()) openEquipmentDialog();
  });
  $("#sortModeBtn").addEventListener("click", () => {
    if (!requireWritePermission()) return;
    if (equipmentFiltersActive()) {
      alert("请先清空搜索内容，并恢复为全部分类、全部状态后再调整顺序。");
      return;
    }
    state.sortMode = !state.sortMode;
    renderEquipmentList();
  });
  $("#loginForm").addEventListener("submit", (event) => {
    event.preventDefault();
    login($("#loginUsername").value, $("#loginPassword").value);
  });
  $("#searchInput").addEventListener("input", debounce(() => {
    state.sortMode = false;
    loadAll(false);
  }));
  $("#categoryFilter").addEventListener("change", () => {
    state.sortMode = false;
    loadAll(false);
  });
  $("#statusFilter").addEventListener("change", () => {
    state.sortMode = false;
    loadAll(false);
  });
  $("#maintenancePlanForm").elements.last_completed_date.addEventListener("change", suggestNextMaintenanceDate);
  $("#maintenancePlanForm").elements.next_due_date.addEventListener("input", (event) => {
    event.target.classList.remove("auto-calculated");
  });
  $("#equipmentForm").elements.purchase_date.addEventListener("change", suggestWarrantyUntil);
  $("#equipmentForm").elements.warranty_months.addEventListener("change", suggestWarrantyUntil);
  $("#equipmentForm").elements.warranty_until.addEventListener("input", (event) => {
    event.target.classList.remove("auto-calculated");
  });
  $("#chooseParentEquipmentBtn").addEventListener("click", openParentEquipmentDialog);
  $("#parentEquipmentSearchInput").addEventListener("input", (event) => {
    renderParentEquipmentOptions(event.target.value);
  });
  $("#parentEquipmentOptions").addEventListener("click", (event) => {
    const option = event.target.closest("[data-parent-equipment-id]");
    if (!option) return;
    $("#equipmentForm").elements.parent_equipment_id.value = option.dataset.parentEquipmentId;
    renderParentEquipmentSelection();
    $("#parentEquipmentDialog").close();
  });
  $("#clearParentEquipmentBtn").addEventListener("click", () => {
    $("#equipmentForm").elements.parent_equipment_id.value = "";
    renderParentEquipmentSelection();
    $("#parentEquipmentDialog").close();
  });
  $("#entryForm").elements.type.addEventListener("change", toggleEntryMaintenancePlanField);
  $("#entryForm").elements.copy_target_equipment_id.addEventListener("change", (event) => {
    if (state.copyingEntry && event.target.value) loadEntryTargetPlans(event.target.value).catch(handleWriteError);
  });
  $("#addEquipmentFieldBtn").addEventListener("click", () => addKvRow($("#equipmentFields")));
  $("#addEntryFieldBtn").addEventListener("click", () => addKvRow($("#entryFields")));

  $$("[data-close-dialog]").forEach((button) => {
    button.addEventListener("click", () => $(`#${button.dataset.closeDialog}`).close());
  });
  $("#attachmentPreviewDialog").addEventListener("close", () => {
    $("#attachmentPreviewBody").replaceChildren();
  });

  $("#equipmentFileInput").addEventListener("change", async (event) => {
    try {
      await uploadFiles(Array.from(event.target.files || []), "equipment");
      event.target.value = "";
    } catch (error) {
      await handleWriteError(error);
    }
  });

  $("#entryFileInput").addEventListener("change", async (event) => {
    try {
      await uploadFiles(Array.from(event.target.files || []), "entry");
      event.target.value = "";
    } catch (error) {
      await handleWriteError(error);
    }
  });

  $("#equipmentForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!requireWritePermission()) return;
    if (!state.editingEquipmentId && !isAdmin()) return;
    try {
      const payload = equipmentPayload();
      if (state.editingEquipmentId) {
        await api(`/api/equipment/${state.editingEquipmentId}`, { method: "PUT", body: JSON.stringify(payload) });
        state.selectedId = state.editingEquipmentId;
      } else {
        const created = await api("/api/equipment", { method: "POST", body: JSON.stringify(payload) });
        state.selectedId = created.id;
      }
      $("#equipmentDialog").close();
      await loadAll(true);
    } catch (error) {
      await handleWriteError(error);
    }
  });

  $("#equipmentGroupForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!requireWritePermission()) return;
    const form = event.currentTarget;
    try {
      await api("/api/equipment-group-settings", {
        method: "PUT",
        body: JSON.stringify({
          group_key: form.elements.group_key.value,
          display_name: form.elements.display_name.value,
          display_note: form.elements.display_note.value,
        }),
      });
      $("#equipmentGroupDialog").close();
      await loadAll(true);
    } catch (error) {
      await handleWriteError(error);
    }
  });

  $("#maintenancePlanForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!requireWritePermission()) return;
    if (!state.editingMaintenancePlanId && !isAdmin()) return;
    try {
      const form = event.currentTarget;
      const payload = maintenancePlanPayload();
      if (state.editingMaintenancePlanId) {
        await api(`/api/maintenance-plans/${state.editingMaintenancePlanId}`, {
          method: "PUT",
          body: JSON.stringify(payload),
        });
      } else {
        const targetEquipmentId = state.copyingMaintenancePlan
          ? form.elements.copy_target_equipment_id.value
          : state.selectedId;
        await api(`/api/equipment/${targetEquipmentId}/maintenance-plans`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        state.selectedId = targetEquipmentId;
      }
      $("#maintenancePlanDialog").close();
      await loadAll(true);
    } catch (error) {
      await handleWriteError(error);
    }
  });

  $("#entryForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!requireWritePermission()) return;
    if (!state.editingEntryId && !isAdmin()) return;
    try {
      const form = event.currentTarget;
      const payload = entryPayload();
      if (state.editingEntryId) {
        await api(`/api/entries/${state.editingEntryId}`, { method: "PUT", body: JSON.stringify(payload) });
      } else {
        const targetEquipmentId = state.copyingEntry
          ? form.elements.copy_target_equipment_id.value
          : state.selectedId;
        await api(`/api/equipment/${targetEquipmentId}/entries`, { method: "POST", body: JSON.stringify(payload) });
        state.selectedId = targetEquipmentId;
      }
      $("#entryDialog").close();
      await loadAll(true);
    } catch (error) {
      await handleWriteError(error);
    }
  });

  $("#deleteEntryBtn").addEventListener("click", async () => {
    if (!state.editingEntryId) return;
    if (!isAdmin()) return;
    try {
      await api(`/api/entries/${state.editingEntryId}`, { method: "DELETE" });
      $("#entryDialog").close();
      await loadAll(true);
    } catch (error) {
      await handleWriteError(error);
    }
  });

  $("#deleteMaintenancePlanBtn").addEventListener("click", async () => {
    if (!state.editingMaintenancePlanId || !isAdmin()) return;
    if (!confirm("删除该保养计划？已关联的保养记录会保留。")) return;
    try {
      await api(`/api/maintenance-plans/${state.editingMaintenancePlanId}`, { method: "DELETE" });
      $("#maintenancePlanDialog").close();
      await loadAll(true);
    } catch (error) {
      await handleWriteError(error);
    }
  });

  $("#deleteEquipmentBtn").addEventListener("click", async () => {
    if (!state.editingEquipmentId || !isAdmin()) return;
    if (!confirm("删除该设备及其全部记录？此操作不可恢复。")) return;
    try {
      await api(`/api/equipment/${state.editingEquipmentId}`, { method: "DELETE" });
      $("#equipmentDialog").close();
      state.selectedId = "";
      await loadAll(false);
    } catch (error) {
      await handleWriteError(error);
    }
  });

  $("#exportBtn").addEventListener("click", async () => {
    const data = await api("/api/export");
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `equipment-registry-${new Date().toISOString().slice(0, 10)}.json`;
    link.click();
    URL.revokeObjectURL(url);
  });
}

async function initApp() {
  bindEvents();
  renderPermissionPanel();
  renderDetail();
  try {
    const payload = await api("/api/session");
    applySession(payload);
    renderPermissionPanel();
  } catch (error) {
    if (error.status !== 401) throw error;
    openLoginDialog();
    return;
  }
  await loadAll(false);
}

initApp().catch((error) => {
  $("#detailPane").innerHTML = `<div class="empty-state"><div><h2>加载失败</h2><p>${escapeHtml(error.message)}</p></div></div>`;
});
