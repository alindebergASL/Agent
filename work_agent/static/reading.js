// Close the menu before following a link, including one to the current fragment.
const menu = document.querySelector("details.menu");
if (menu) {
  const sections = [...document.querySelectorAll('.rail nav a[href^="#"]')];
  function markCurrent() {
    const target = sections.some(link => link.hash === location.hash) ? location.hash : "#today";
    for (const link of sections) {
      if (link.hash === target) link.setAttribute("aria-current", "location");
      else link.removeAttribute("aria-current");
    }
  }
  window.addEventListener("hashchange", markCurrent);
  window.addEventListener("pageshow", markCurrent);
  document.addEventListener("click", event => {
    if (menu.open && (!menu.contains(event.target) || event.target.closest("a"))) {
      menu.open = false;
    }
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && menu.open) {
      menu.open = false;
      menu.querySelector("summary").focus();
    }
  });
}

// Keep the selection visible even if the upload panel is folded up again.
const files = document.querySelector("#compose #files");
if (files) {
  const count = document.querySelector("#file-count");
  const showCount = () => {
    count.textContent = files.files.length ? " · " + files.files.length + " selected" : "";
  };
  files.addEventListener("change", showCount);
  window.addEventListener("pageshow", showCount);
}

// Keep the original headers, values and anchors. Narrow columns show a visual
// copy of each header alongside the value, without repeating it to screen readers.
for (const table of document.querySelectorAll(".artifact-markdown table")) {
  const headers = Array.from(table.tHead?.rows[0]?.cells ?? [], cell => cell.textContent.trim());
  if (headers.length < 3 || headers.some(label => !label)) continue;
  for (const row of table.tBodies[0]?.rows ?? []) {
    for (const cell of row.cells) {
      const label = document.createElement("span");
      label.className = "cell-label";
      label.setAttribute("aria-hidden", "true");
      label.textContent = headers[cell.cellIndex];
      const value = document.createElement("span");
      value.append(...cell.childNodes);
      // A padded touch link can strand its parentheses on separate lines.
      // Group only a single parenthesized local source. Keep the text and
      // original anchor intact, including punctuation in more complex prose.
      for (const link of value.querySelectorAll(':scope > a[href^="/tasks/"][href*="/uploads/"]')) {
        const before = link.previousSibling;
        const after = link.nextSibling;
        if (!/^#L\d+$/.test(link.hash) || !before?.data?.endsWith(" (") || !after?.data?.startsWith(")")) continue;
        const source = document.createElement("span");
        source.className = "cell-source";
        const open = before.splitText(before.length - 1);
        after.splitText(1);
        value.insertBefore(source, open);
        source.append(open, link, after);
      }
      cell.append(label, value);
    }
  }
  table.classList.add("labelled");
}

// Keep copied citations canonical. Only a normal click in an assignment adds
// the originating turn and link position used by the commitment reader.
const assignment = document.querySelector("[data-assignment-id]");
if (assignment) {
  for (const turn of assignment.querySelectorAll("[data-turn-id]")) {
    turn.querySelectorAll(".artifact-markdown a[href]").forEach((link, index) => {
      if (!/^\/commitments\/[1-9]\d*#revision-[1-9]\d*$/.test(link.getAttribute("href"))) return;
      link.id = `turn-${turn.dataset.turnId}-citation-${index + 1}`;
      link.addEventListener("click", event => {
        if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
            event.shiftKey || event.altKey || link.target || link.hasAttribute("download")) return;
        const url = new URL(link.href);
        url.search = new URLSearchParams({
          from: "assignment", task: assignment.dataset.assignmentId,
          turn: turn.dataset.turnId, citation: index + 1,
        });
        event.preventDefault();
        history.replaceState({...history.state, assignmentCitation: link.id}, "");
        location.assign(url);
      });
    });
  }
  function restoreAssignmentCitation() {
    const {assignmentCitation, ...rest} = history.state || {};
    if (assignmentCitation) history.replaceState(rest, "");
    const id = assignmentCitation || location.hash.slice(1);
    if (!/^turn-\d+-citation-\d+$/.test(id)) return;
    const link = document.getElementById(id);
    if (link) document.fonts.ready.then(() => requestAnimationFrame(() => {
      link.focus({preventScroll: true});
      link.scrollIntoView({block: "nearest"});
    }));
  }
  // History state may be restored just after pageshow.
  window.addEventListener("pageshow", () => setTimeout(restoreAssignmentCitation, 0));
}

// Show file and quantity continuity before submission. The server independently
// verifies the waiting turn, reply type and selection before allowing reuse.
for (const scope of document.querySelectorAll('select[name="personal_context"]')) {
  const {request, files, quantity} = scope.form.elements;
  const inherit = scope.querySelector('[value="inherit"]');
  const previous = scope.querySelector("[data-previous]");
  if (previous) scope.add(previous, scope.options[1]);
  const help = scope.closest(".context-picker").querySelector("div.help");
  const hint = help.textContent;
  let chosen = false;
  function update() {
    if (inherit && !chosen) {
      const reuse = !request.value.trim() && Boolean(files.files.length || quantity?.value);
      inherit.hidden = inherit.disabled = !reuse;
      scope.value = reuse ? "inherit" : "default";
    }
    const explanations = {
      default: hint,
      inherit: scope.selectedOptions[0].text + ". Adding a text reply pauses this access.",
      without_goals: "Keep preferences and omit goals and reminders until you change this setting.",
      none: "Exclude personal context until you change this setting. Public search is still available.",
      maintain: "Agent can read and update commitments for this request.",
      plan_all: "Include all goals, planning reminders and read access to commitments.",
      research: "Start without personal context. Agent can ask for it after public research.",
    };
    help.textContent = scope.value.startsWith("goal:") ? scope.selectedOptions[0].text : explanations[scope.value] || "";
  }
  scope.addEventListener("change", () => {
    if (scope.value === "inherit") return;
    chosen = true;
    if (inherit) inherit.hidden = inherit.disabled = true;
    update();
  });
  if (inherit) {
    request.addEventListener("input", update);
    quantity?.addEventListener("input", update);
    files.addEventListener("change", update);
  }
  window.addEventListener("pageshow", () => {
    // A restored draft must not silently opt a new reply into private access.
    chosen = false;
    if (scope.value !== "none" && scope.value !== "without_goals") {
      scope.value = scope.querySelector("[selected]").value;
    } else {
      chosen = true;
    }
    update();
  });
}
