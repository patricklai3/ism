// ISM Shop OS — Technician Capability & Shift Matrix Modal (Vanilla ES Module)
// Consumes ism.api.technician_matrix.* endpoints (binary Shop Capability model).

const WEEK_DAYS = [
  "Monday",
  "Tuesday",
  "Wednesday",
  "Thursday",
  "Friday",
  "Saturday",
  "Sunday",
];

function toTimeInput(val) {
  if (!val) return "";
  const parts = String(val).trim().split(":");
  if (parts.length >= 2) {
    return `${parts[0].padStart(2, "0")}:${parts[1].padStart(2, "0")}`;
  }
  return "";
}

function toServerTime(val) {
  const s = String(val || "").trim();
  if (!s) return null;
  return s.length === 5 ? `${s}:00` : s;
}

export function initMatrixModals({
  apiGet,
  apiPost,
  esc,
  showToast,
  showError,
  getSelectedDate,
  onDashboardRefreshNeeded,
}) {
  const matrixState = {
    data: null,
    expandedShiftTechs: new Set(),
    savingCells: new Set(),
  };

  function getModalEl(id) {
    return document.getElementById(id);
  }

  function openModal(id) {
    const el = getModalEl(id);
    if (!el) return;
    el.hidden = false;
    document.body.classList.add("cockpit-modal-open");
  }

  function closeModal(id) {
    const el = getModalEl(id);
    if (!el) return;
    el.hidden = true;
    if (!document.querySelector(".cockpit-modal:not([hidden])")) {
      document.body.classList.remove("cockpit-modal-open");
    }
  }

  function closeAllModals() {
    closeModal("matrixModal");
  }

  function renderCellBadgeHtml(enabled) {
    if (enabled) {
      return `<span class="cockpit-cell-badge cockpit-cell-badge--d3" aria-label="Enabled">✓</span>`;
    }
    return `<span class="cockpit-cell-badge cockpit-cell-badge--d0" aria-label="Not enabled">—</span>`;
  }

  function renderShiftEditorHtml(tech) {
    const byDay = new Map();
    const rawSched = tech.weekly_schedule;
    if (Array.isArray(rawSched)) {
      for (const row of rawSched) {
        if (row && row.day_of_week) byDay.set(row.day_of_week, row);
      }
    } else if (rawSched && typeof rawSched === "object") {
      for (const [day, row] of Object.entries(rawSched)) {
        if (row && typeof row === "object") byDay.set(day, { day_of_week: day, ...row });
      }
    }

    const dayRows = WEEK_DAYS.map((day) => {
      const row = byDay.get(day) || {
        day_of_week: day,
        is_working: day !== "Sunday",
        start_time: "08:00:00",
        end_time: "17:00:00",
      };
      const working = Boolean(
        row.is_working != null ? row.is_working : Number(row.is_working_day ?? 1)
      );
      const startVal = toTimeInput(row.start_time || row.shift_start || "08:00:00");
      const endVal = toTimeInput(row.end_time || row.shift_end || "17:00:00");
      return (
        `<div class="cockpit-shift-day" data-day="${esc(day)}">` +
        `<label class="cockpit-shift-check">` +
        `<input type="checkbox" class="js-shift-working" ${working ? "checked" : ""}>` +
        `<span>${esc(day.slice(0, 3))}</span>` +
        `</label>` +
        `<input type="time" class="cockpit-input cockpit-input--xs js-shift-start" value="${esc(startVal)}" ${working ? "" : "disabled"}>` +
        `<span class="cockpit-shift-sep">–</span>` +
        `<input type="time" class="cockpit-input cockpit-input--xs js-shift-end" value="${esc(endVal)}" ${working ? "" : "disabled"}>` +
        `</div>`
      );
    }).join("");

    return (
      `<div class="cockpit-shift-editor" data-employee="${esc(tech.employee)}">` +
      `<div class="cockpit-shift-editor__head">` +
      `<strong>Weekly Shift Schedule — ${esc(tech.employee_name || tech.employee)}</strong>` +
      `<button type="button" class="cockpit-btn cockpit-btn--sm cockpit-btn--primary js-save-shifts" data-employee="${esc(tech.employee)}">Save Shifts</button>` +
      `</div>` +
      `<div class="cockpit-shift-grid">${dayRows}</div>` +
      `</div>`
    );
  }

  function renderMatrixModalBody() {
    const body = getModalEl("matrixModalBody");
    const dateBadge = getModalEl("matrixModalDateBadge");
    if (!body) return;

    const data = matrixState.data;
    if (!data) {
      body.innerHTML = `<div class="cockpit-empty-state cockpit-empty-state--neutral">Loading technician capability matrix…</div>`;
      return;
    }

    if (dateBadge) {
      dateBadge.textContent = data.date || getSelectedDate() || "Today";
    }

    const capabilities = Array.isArray(data.capabilities) ? data.capabilities : [];
    const technicians = Array.isArray(data.technicians) ? data.technicians : [];

    const capHeadersHtml = capabilities
      .map(
        (c) =>
          `<th scope="col" title="${esc(c.name)} (${esc(c.applies_to || "Both")})">` +
          `<div class="cockpit-matrix-skill-hd">${esc(c.name)}</div>` +
          `</th>`
      )
      .join("");

    const rowsHtml = technicians.length
      ? technicians
          .map((tech) => {
            const isExpanded = matrixState.expandedShiftTechs.has(tech.employee);

            const cellsHtml = capabilities
              .map((c) => {
                const enabled = Boolean(tech.cells && tech.cells[c.name]);
                const cellKey = `${tech.employee}::${c.name}`;
                const isSaving = matrixState.savingCells.has(cellKey);
                return (
                  `<td class="cockpit-matrix-td">` +
                  `<button type="button" class="cockpit-matrix-cell-btn js-matrix-cell ${enabled ? "is-enabled" : ""}" ` +
                  `data-employee="${esc(tech.employee)}" data-capability="${esc(c.name)}" ` +
                  `aria-pressed="${enabled ? "true" : "false"}" ${isSaving ? "disabled" : ""} ` +
                  `title="Toggle ${esc(tech.employee_name || tech.employee)} — ${esc(c.name)}">` +
                  renderCellBadgeHtml(enabled) +
                  `</button>` +
                  `</td>`
                );
              })
              .join("");

            const shiftRowHtml = isExpanded
              ? `<tr class="cockpit-matrix-shift-row"><td colspan="${capabilities.length + 1}">${renderShiftEditorHtml(tech)}</td></tr>`
              : "";

            return (
              `<tr>` +
              `<th scope="row" class="cockpit-matrix-tech-cell">` +
              `<div class="cockpit-matrix-tech-top">` +
              `<span class="cockpit-matrix-tech-name">${esc(tech.employee_name || tech.employee)}</span>` +
              `</div>` +
              `<div class="cockpit-matrix-tech-controls">` +
              `<button type="button" class="cockpit-btn cockpit-btn--sm js-toggle-shifts ${isExpanded ? "cockpit-btn--primary" : ""}" data-employee="${esc(tech.employee)}">Shifts</button>` +
              `</div>` +
              `</th>` +
              cellsHtml +
              `</tr>` +
              shiftRowHtml
            );
          })
          .join("")
      : `<tr><td colspan="${Math.max(2, capabilities.length + 1)}"><div class="cockpit-empty-state cockpit-empty-state--neutral">No active shop technicians configured.</div></td></tr>`;

    body.innerHTML =
      `<div class="cockpit-matrix-wrap">` +
      `<table class="cockpit-matrix-table">` +
      `<thead><tr><th scope="col" class="cockpit-matrix-tech-hd">Technician</th>${capHeadersHtml}</tr></thead>` +
      `<tbody>${rowsHtml}</tbody>` +
      `</table>` +
      `</div>`;
  }

  async function openMatrixModal() {
    openModal("matrixModal");
    matrixState.data = null;
    renderMatrixModalBody();
    try {
      const targetDate = getSelectedDate();
      const res = await apiGet("ism.api.technician_matrix.get_assignment_matrix", {
        target_date: targetDate,
      });
      matrixState.data = res;
      renderMatrixModalBody();
    } catch (err) {
      const body = getModalEl("matrixModalBody");
      if (body) {
        body.innerHTML = `<div class="cockpit-banner cockpit-banner--error">${esc(err.message || "Failed to load matrix.")}</div>`;
      }
      showError(err.message || "Failed to load technician capability matrix.");
    }
  }

  async function toggleMatrixCell(employee, capability) {
    if (!matrixState.data) return;
    const tech = (matrixState.data.technicians || []).find((t) => t.employee === employee);
    if (!tech) return;

    const cellKey = `${employee}::${capability}`;
    if (matrixState.savingCells.has(cellKey)) return;

    const prevEnabled = Boolean(tech.cells && tech.cells[capability]);
    const nextEnabled = !prevEnabled;

    tech.cells = tech.cells || {};
    tech.cells[capability] = nextEnabled;
    matrixState.savingCells.add(cellKey);
    renderMatrixModalBody();

    try {
      const res = await apiPost("ism.api.technician_matrix.save_matrix_cell", {
        employee,
        capability,
        enabled: nextEnabled ? 1 : 0,
      });
      if (res && Array.isArray(res.capabilities)) {
        tech.capabilities = res.capabilities;
        tech.cells = Object.fromEntries(res.capabilities.map((c) => [c, true]));
      }
      showToast(
        `${nextEnabled ? "Enabled" : "Removed"} ${capability} for ${tech.employee_name || employee}`
      );
      onDashboardRefreshNeeded();
    } catch (err) {
      tech.cells[capability] = prevEnabled;
      showError(err.message || "Failed to update capability.");
    } finally {
      matrixState.savingCells.delete(cellKey);
      renderMatrixModalBody();
    }
  }

  // Event delegation for modals
  document.addEventListener("click", async (ev) => {
    const closeTrigger = ev.target.closest("[data-close-modal]");
    if (closeTrigger) {
      closeModal(closeTrigger.getAttribute("data-close-modal"));
      return;
    }

    const matrixBody = getModalEl("matrixModalBody");
    if (matrixBody && matrixBody.contains(ev.target)) {
      const cellBtn = ev.target.closest(".js-matrix-cell");
      if (cellBtn) {
        const employee = cellBtn.getAttribute("data-employee");
        const capability = cellBtn.getAttribute("data-capability");
        if (employee && capability) {
          await toggleMatrixCell(employee, capability);
        }
        return;
      }

      const shiftToggleBtn = ev.target.closest(".js-toggle-shifts");
      if (shiftToggleBtn) {
        const emp = shiftToggleBtn.getAttribute("data-employee");
        if (matrixState.expandedShiftTechs.has(emp)) {
          matrixState.expandedShiftTechs.delete(emp);
        } else {
          matrixState.expandedShiftTechs.add(emp);
        }
        renderMatrixModalBody();
        return;
      }

      const saveShiftsBtn = ev.target.closest(".js-save-shifts");
      if (saveShiftsBtn) {
        const emp = saveShiftsBtn.getAttribute("data-employee");
        const editor = matrixBody.querySelector(
          `.cockpit-shift-editor[data-employee="${CSS.escape(emp)}"]`
        );
        if (!editor) return;
        const weeklySchedule = Array.from(editor.querySelectorAll(".cockpit-shift-day")).map(
          (dayEl) => {
            const day = dayEl.getAttribute("data-day");
            const isWorking = Boolean(dayEl.querySelector(".js-shift-working")?.checked);
            const start = toServerTime(dayEl.querySelector(".js-shift-start")?.value) || "08:00:00";
            const end = toServerTime(dayEl.querySelector(".js-shift-end")?.value) || "17:00:00";
            return {
              day_of_week: day,
              is_working: isWorking,
              start_time: start,
              end_time: end,
            };
          }
        );
        saveShiftsBtn.disabled = true;
        try {
          await apiPost("ism.api.technician_matrix.update_technician_profile", {
            employee: emp,
            weekly_schedule: weeklySchedule,
          });
          const tech = (matrixState.data?.technicians || []).find((t) => t.employee === emp);
          if (tech) tech.weekly_schedule = weeklySchedule;
          showToast(`Saved weekly shifts for ${tech ? tech.employee_name || emp : emp}.`);
          onDashboardRefreshNeeded();
        } catch (err) {
          showError(err.message || "Failed to save weekly shifts.");
        } finally {
          saveShiftsBtn.disabled = false;
        }
        return;
      }
    }
  });

  document.addEventListener("change", (ev) => {
    const matrixBody = getModalEl("matrixModalBody");
    if (!matrixBody || !matrixBody.contains(ev.target)) return;

    if (ev.target.classList.contains("js-shift-working")) {
      const dayEl = ev.target.closest(".cockpit-shift-day");
      if (dayEl) {
        const disabled = !ev.target.checked;
        dayEl.querySelectorAll("input[type='time']").forEach((inp) => {
          inp.disabled = disabled;
        });
      }
    }
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      closeAllModals();
    }
  });

  return {
    openMatrixModal,
    closeAllModals,
  };
}
