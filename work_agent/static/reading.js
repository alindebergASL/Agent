// Close the menu before following a link, including one to the current fragment.
const menu = document.querySelector("details.menu");
if (menu) {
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
      cell.append(label, value);
    }
  }
  table.classList.add("labelled");
}
