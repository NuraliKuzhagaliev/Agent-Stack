// English date fields: a text input holding an ISO date (YYYY-MM-DD) plus a calendar popover.
// Replaces <input type="date">, whose picker is drawn in the browser's own language and date format.
// The input keeps an ISO value and fires "change" like a native date input, so page code reads `.value` unchanged.
import { h, icon } from "./dom.js";
import { isIsoDate, todayISO } from "./util.js";

const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const WEEKDAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"];
const WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const FIRST_YEAR = 1990;

const pad = (n) => String(n).padStart(2, "0");
const iso = (y, m, d) => `${y}-${pad(m + 1)}-${pad(d)}`;
const daysIn = (y, m) => new Date(Date.UTC(y, m + 1, 0)).getUTCDate();
/** Monday = 0. */
const weekday = (y, m, d) => (new Date(Date.UTC(y, m, d)).getUTCDay() + 6) % 7;

/** "2021-6-1", "2021/06/01", "2021.06.01" -> "2021-06-01"; anything else unchanged. */
export function normalizeIsoInput(raw) {
  const m = /^\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\s*$/.exec(raw ?? "");
  if (!m) return (raw ?? "").trim();
  const out = `${m[1]}-${pad(Number(m[2]))}-${pad(Number(m[3]))}`;
  return isIsoDate(out) ? out : (raw ?? "").trim();
}

function longLabel(y, m, d) {
  return `${WEEKDAY_NAMES[weekday(y, m, d)]}, ${d} ${MONTHS[m]} ${y}`;
}

let open = null; // { close() } of the popover that is open, if any

function enhance(input) {
  const wrap = h("div", { class: "datefield" });
  input.replaceWith(wrap);
  const button = h(
    "button",
    { type: "button", class: "datefield-btn", "aria-label": "Choose a date", "aria-haspopup": "dialog", "aria-expanded": "false" },
    icon("calendar"),
  );
  wrap.append(input, button);

  const setValidity = () => {
    const bad = input.value !== "" && !isIsoDate(input.value);
    input.toggleAttribute("aria-invalid", bad);
    input.title = bad ? "Use the format YYYY-MM-DD, for example 2021-06-01" : "";
  };
  const normalize = () => {
    const v = normalizeIsoInput(input.value);
    if (v !== input.value) input.value = v;
    setValidity();
  };
  // Registered before the page's own listeners, so they read the normalised value.
  input.addEventListener("change", normalize);
  input.addEventListener("input", () => input.removeAttribute("aria-invalid"));
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") normalize(); // before the form's implicit submit reads the value
    if (e.key === "ArrowDown" && e.altKey) {
      e.preventDefault();
      show();
    }
  });

  const commit = (value) => {
    input.value = value;
    setValidity();
    input.dispatchEvent(new Event("change", { bubbles: true }));
  };

  function show() {
    if (open) open.close(false);
    const start = isIsoDate(input.value) ? input.value : todayISO();
    let [y, m] = start.split("-").map(Number);
    m -= 1;
    let focusDay = Number(start.slice(8, 10));
    const today = todayISO();

    const monthSel = h("select", { class: "datefield-sel", "aria-label": "Month" }, MONTHS.map((name, i) => h("option", { value: i }, name)));
    const lastYear = Math.max(new Date().getFullYear() + 1, y);
    const yearSel = h(
      "select",
      { class: "datefield-sel", "aria-label": "Year" },
      Array.from({ length: lastYear - Math.min(FIRST_YEAR, y) + 1 }, (_, i) => lastYear - i).map((yr) => h("option", { value: yr }, String(yr))),
    );
    const prev = h("button", { type: "button", class: "datefield-nav", "aria-label": "Previous month" }, icon("chevron", "icon datefield-prev"));
    const next = h("button", { type: "button", class: "datefield-nav", "aria-label": "Next month" }, icon("chevron", "icon datefield-next"));
    const grid = h("div", { class: "datefield-grid", role: "grid" });
    const title = h("span", { class: "sr-only", "aria-live": "polite" });
    const pop = h(
      "div",
      { class: "datefield-pop", role: "dialog", "aria-modal": "false", "aria-label": "Choose a date" },
      h("div", { class: "datefield-head" }, prev, monthSel, yearSel, next, title),
      grid,
      h(
        "div",
        { class: "datefield-foot" },
        h("button", { type: "button", class: "datefield-link", onclick: () => pick(today) }, "Today"),
        h("button", { type: "button", class: "datefield-link", onclick: () => pick("") }, "Clear"),
      ),
    );

    const render = (focus) => {
      focusDay = Math.min(focusDay, daysIn(y, m));
      monthSel.value = String(m);
      yearSel.value = String(y);
      title.textContent = `${MONTHS[m]} ${y}`;
      const rows = [h("div", { class: "datefield-row", role: "row" }, WEEKDAYS.map((w, i) => h("span", { class: "datefield-wd", role: "columnheader", "aria-label": WEEKDAY_NAMES[i] }, w)))];
      let cells = Array.from({ length: weekday(y, m, 1) }, () => h("span", { class: "datefield-pad", role: "gridcell" }));
      for (let d = 1; d <= daysIn(y, m); d++) {
        const value = iso(y, m, d);
        const btn = h(
          "button",
          {
            type: "button",
            class: "datefield-day",
            "aria-label": longLabel(y, m, d),
            "aria-selected": value === input.value ? "true" : "false",
            "aria-current": value === today ? "date" : null,
            tabindex: d === focusDay ? "0" : "-1",
            "data-day": d,
            onclick: () => pick(value),
          },
          String(d),
        );
        cells.push(h("span", { role: "gridcell" }, btn));
        if (cells.length === 7) {
          rows.push(h("div", { class: "datefield-row", role: "row" }, cells));
          cells = [];
        }
      }
      if (cells.length) rows.push(h("div", { class: "datefield-row", role: "row" }, cells));
      grid.replaceChildren(...rows);
      if (focus) grid.querySelector(`[data-day="${focusDay}"]`)?.focus();
    };
    const shiftMonth = (delta, focus) => {
      const t = new Date(Date.UTC(y, m + delta, 1));
      y = t.getUTCFullYear();
      m = t.getUTCMonth();
      render(focus);
    };
    const moveDay = (delta) => {
      const t = new Date(Date.UTC(y, m, focusDay + delta));
      y = t.getUTCFullYear();
      m = t.getUTCMonth();
      focusDay = t.getUTCDate();
      render(true);
    };

    prev.addEventListener("click", () => shiftMonth(-1));
    next.addEventListener("click", () => shiftMonth(1));
    monthSel.addEventListener("change", () => {
      m = Number(monthSel.value);
      render();
    });
    yearSel.addEventListener("change", () => {
      y = Number(yearSel.value);
      render();
    });
    grid.addEventListener("keydown", (e) => {
      const keys = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 };
      if (e.key in keys) moveDay(keys[e.key]);
      else if (e.key === "Home") moveDay(-weekday(y, m, focusDay));
      else if (e.key === "End") moveDay(6 - weekday(y, m, focusDay));
      else if (e.key === "PageUp") shiftMonth(e.shiftKey ? -12 : -1, true);
      else if (e.key === "PageDown") shiftMonth(e.shiftKey ? 12 : 1, true);
      else return;
      e.preventDefault();
    });
    pop.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        close(true);
      } else if (e.key === "Tab") {
        // Keep focus inside the popover while it is open.
        const items = [...pop.querySelectorAll("button, select")].filter((el) => el.tabIndex !== -1);
        const i = items.indexOf(document.activeElement);
        if (e.shiftKey && i <= 0) {
          e.preventDefault();
          items.at(-1).focus();
        } else if (!e.shiftKey && i === items.length - 1) {
          e.preventDefault();
          items[0].focus();
        }
      }
    });
    const onOutside = (e) => {
      if (!wrap.contains(e.target)) close(false);
    };

    function pick(value) {
      close(false);
      if (value !== input.value) commit(value);
      input.focus();
    }
    function close(refocus) {
      if (open?.pop !== pop) return;
      open = null;
      pop.remove();
      button.setAttribute("aria-expanded", "false");
      document.removeEventListener("pointerdown", onOutside, true);
      if (refocus) button.focus();
    }

    wrap.append(pop);
    // Open to the right when there is room, otherwise align with the field's right edge.
    const room = document.documentElement.clientWidth - wrap.getBoundingClientRect().left;
    pop.classList.toggle("datefield-pop-end", room < pop.offsetWidth + 8);
    button.setAttribute("aria-expanded", "true");
    open = { pop, close };
    document.addEventListener("pointerdown", onOutside, true);
    render(true);
  }

  button.addEventListener("click", () => (open?.pop && wrap.contains(open.pop) ? open.close(true) : show()));
}

/** Turns every input[data-datefield] into an English date field. Call before other modules attach listeners. */
export function initDateFields() {
  document.querySelectorAll("input[data-datefield]").forEach(enhance);
}
