// Keep selections local to the corresponding waiting turn, including after Back.
for (const form of document.querySelectorAll(".today-reply form")) {
  const files = form.querySelector('input[type="file"]');
  const names = form.querySelector(".reply-selection");
  const clear = form.querySelector(".reply-clear");
  const text = form.querySelector("textarea");
  const send = form.querySelector('button[type="submit"]');
  const enabled = !send.disabled;
  const scopeOnly = form.querySelector("[data-context-request]");
  const quantity = form.elements.quantity;
  function updateSend() {
    send.disabled = !enabled || (!scopeOnly && !files.files.length && !quantity?.value && !text.value.trim());
  }
  function showFiles() {
    names.replaceChildren();
    for (const file of files.files) {
      const row = document.createElement("li");
      row.textContent = file.name;
      names.append(row);
    }
    clear.hidden = !files.files.length;
    updateSend();
  }
  clear.addEventListener("click", () => {
    files.value = "";
    files.dispatchEvent(new Event("change"));
    files.focus();
  });
  files.addEventListener("change", showFiles);
  text.addEventListener("input", updateSend);
  quantity?.addEventListener("input", updateSend);
  window.addEventListener("pageshow", showFiles);
  showFiles();
}
