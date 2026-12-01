import { el } from "./market-view.js";

const constraints = {
  fundamental_gate: "基本面门禁", thesis_status: "投资逻辑状态",
  strategy_whitelist: "策略白名单", invalidation_triggers: "证伪触发条件",
};

function label(name, control) {
  control.setAttribute("aria-label", name);
  return el("label", { class: "field" }, name, control);
}

function input(name, value, update) {
  return label(name, el("input", { value: value ?? "", oninput: e => update(e.target.value) }));
}

function choice(name, selected, options, update) {
  const choices = new Map(options);
  if (selected && !choices.has(selected)) choices.set(selected, selected);
  return label(name, el("select", { oninput: e => update(e.target.value) },
    [...choices].map(([value, title]) => el("option", { value, selected: value === selected }, title))));
}

const button = (title, onclick) => el("button", { type: "button", class: "btn btn-sm", onclick }, title);

function thresholdValue(value) {
  if (value === "true" || value === "false") return value === "true";
  if (value.trim() && Number.isFinite(Number(value))) return Number(value);
  return value;
}

export function dossierFields(controls, onChange = () => {}) {
  const titles = { strategies: "策略白名单", triggers: "证伪触发条件", basis: "约束依据", evidence: "引用材料" };
  const values = {};
  const sections = {};
  const advanced = el("details", { open: true }, el("summary", {}, "高级 JSON 编辑"));

  function write(key, redraw = false) {
    controls[key].value = JSON.stringify(values[key], null, 2);
    if (redraw) render(key);
    if (key === "evidence") render("basis");
    onChange();
  }

  function triggerFields(item) {
    function change(key, value) {
      if (value === "") delete item[key];
      else item[key] = value;
      write("triggers");
    }
    const operations = [["", "布尔标记"], ...["<", "<=", "==", "!=", ">=", ">"].map(op => [op, op])];
    const effects = [["", "选择处置"], ["block_new_risk", "阻止新增风险"], ["pause", "暂停"],
      ["pause_strategy", "暂停策略"], ["risk_exit", "风险退出"], ["exit", "退出"]];
    return [
      input("触发字段", item.feature ?? item.id, value => change("feature", value)),
      choice("触发比较方式", item.operator ?? "", operations, value => change("operator", value)),
      input("触发阈值", item.threshold, value => change("threshold", thresholdValue(value))),
      choice("触发处置", item.effect ?? "", effects, value => change("effect", value)),
    ];
  }

  function evidenceFields(item) {
    const labels = { id: "材料标识", title: "材料标题", source: "材料来源", locator: "材料定位",
      url: "原文链接", document_id: "文档标识", disclosed_at: "披露时间", received_at: "取得时间" };
    return Object.entries(labels).map(([key, name]) => input(name, item[key], value => {
      if (value) item[key] = value;
      else delete item[key];
      write("evidence");
    }));
  }

  function basisFields() {
    return Object.entries(constraints).map(([key, title]) => {
      const entry = values.basis[key] || {};
      const refs = entry.evidence_refs || [];
      const options = new Map(refs.map(id => [id, id]));
      for (const item of values.evidence || []) {
        if (item.id) options.set(item.id, [item.id, item.title].filter(Boolean).join(" · "));
      }
      function update(property, value) {
        values.basis[key] = { ...values.basis[key], [property]: value };
        write("basis");
      }
      const select = el("select", { multiple: true,
        oninput: e => update("evidence_refs", Array.from(e.target.selectedOptions, opt => opt.value)) },
      [...options].map(([id, name]) => el("option", { value: id, selected: refs.includes(id) }, name)));
      return el("div", { class: "form-grid" }, label(title + "引用", select),
        input(title + "理由", entry.rationale, value => update("rationale", value)));
    });
  }

  function listFields(key) {
    const names = { strategies: "策略", triggers: "触发条件", evidence: "材料" };
    const rows = values[key].map((item, i) => {
      let fields;
      if (key === "strategies") fields = [input("策略标识", item, value => {
        values.strategies[i] = value;
        write(key);
      })];
      if (key === "triggers") fields = triggerFields(item);
      if (key === "evidence") fields = evidenceFields(item);
      return el("div", { class: "form-grid" }, ...fields, button("删除" + names[key], () => {
        values[key].splice(i, 1);
        write(key, true);
      }));
    });
    return [...rows, button("添加" + names[key], () => {
      values[key].push(key === "strategies" ? "" : {});
      write(key, true);
    })];
  }

  function render(key) {
    const container = sections[key];
    if (values[key] == null) {
      container.replaceChildren(el("p", {}, "请在高级 JSON 编辑中检查" + titles[key] + "的格式。"));
      return;
    }
    container.replaceChildren(...(key === "basis" ? basisFields() : listFields(key)));
  }

  function read(key) {
    try {
      const parsed = JSON.parse(controls[key].value);
      if (key === "basis" ? !parsed || typeof parsed !== "object" || Array.isArray(parsed)
        : !Array.isArray(parsed)) throw new Error();
      values[key] = parsed;
      render(key);
    } catch {
      values[key] = null;
      render(key);
    }
  }

  const panels = Object.keys(titles).map(key => {
    sections[key] = el("div", { class: "stack" });
    const control = controls[key];
    advanced.append(label(titles[key], control));
    control.addEventListener("input", () => {
      read(key);
      if (key === "evidence") read("basis");
      onChange();
    });
    return el("fieldset", { class: "stack" }, el("legend", {}, titles[key]), sections[key]);
  });
  for (const key of ["strategies", "triggers", "evidence", "basis"]) read(key);
  return el("div", { class: "stack" }, ...panels, advanced);
}
