// A citation can appear twice. Remember the occurrence in this history entry,
// never the text of a briefing, reply or upload.
(() => {
  const panel = document.getElementById("briefing");
  const brief = panel.querySelector(".saved-brief");
  const links = Array.from(panel.querySelectorAll(".saved-brief .answer a[href]"));
  const priorityLinks = Array.from(panel.querySelectorAll(".priority-text a[href]"));
  const briefId = brief?.dataset.briefId;

  panel.addEventListener("click", event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey) return;
    const link = event.target.closest("a[href]");
    const priority = priorityLinks.includes(link);
    const citation = (priority ? priorityLinks : links).indexOf(link) + 1;
    if (!citation || !briefId || link.target || link.hasAttribute("download")) return;
    const url = new URL(link.href);
    if (url.origin !== location.origin) return;

    const reading = {briefId, citation, priority, top: link.getBoundingClientRect().top};
    history.replaceState({...history.state, reading}, "");
    // Preserve the canonical citation in the saved answer and when copying a link.
    if (/^\/commitments\/\d+$/.test(url.pathname) && /^#revision-\d+$/.test(url.hash)) {
      url.searchParams.set("from", "today");
      url.searchParams.set("brief", briefId);
      url.searchParams.set("citation", citation);
      if (priority) url.searchParams.set("priority", "1");
      event.preventDefault();
      location.assign(url);
    }
  });

  function restoreCitation() {
    // Back to Today creates a new local visit. Browser Back restores an old one.
    const anchor = location.hash.match(/^#(priority|briefing)-([a-f0-9]{32})-([1-9]\d{0,5})$/);
    const {reading, ...rest} = history.state || {};
    if (reading) history.replaceState(rest, "");
    const target = reading || (anchor && {
      priority: anchor[1] === "priority", briefId: anchor[2], citation: Number(anchor[3]),
    });
    if (!target) return;
    const link = (target.priority ? priorityLinks : links)[target.citation - 1];
    if (!link || briefId !== target.briefId) {
      panel.scrollIntoView();
      return;
    }
    if (!target.priority) brief.open = true;
    // Let native history scrolling and font layout settle before restoring the
    // exact line. A changed viewport may need to center the link instead.
    document.fonts.ready.then(() => requestAnimationFrame(() => {
      link.focus({preventScroll: true});
      const bounds = link.getBoundingClientRect();
      const bar = document.querySelector(".mobile-nav")?.getBoundingClientRect();
      const bottom = bar?.height && bar.bottom >= innerHeight ? bar.top : innerHeight;
      if (target.top >= 0 && target.top + bounds.height <= bottom) {
        scrollBy(0, bounds.top - target.top);
      } else {
        link.scrollIntoView({block: "center"});
      }
    }));
  }

  // A cached page bypasses server-side freshness checks. Never resubmit a POST
  // or discard a draft to get a newer copy. Keep the form and guard its turn.
  async function revalidate() {
    let version;
    try {
      const response = await fetch("/today/version", {cache: "no-store"});
      if (response.ok) version = (await response.json()).version;
    } catch {
      // Without a version we cannot show a cached recommendation as current.
    }
    const current = Boolean(version && version === panel.dataset.version);
    panel.querySelector(".return-warning")?.remove();
    panel.querySelectorAll(".saved-brief, [data-current-brief]").forEach(el => el.hidden = !current);
    if (current) return true;
    const draft = Array.from(document.querySelectorAll("textarea, input[type=file], input[name=quantity]"))
      .some(input => input.value);
    if (version && !draft && location.pathname === "/") {
      location.reload();
      return false;
    }
    const warning = document.createElement("p");
    warning.className = "notice return-warning";
    warning.setAttribute("role", "alert");
    const refresh = document.createElement("a");
    // A fragment-only link would just scroll the stale document.
    refresh.href = location.search ? "/#briefing" : "/?refresh#briefing";
    refresh.textContent = "Reload Today";
    warning.append(version ? "Today has changed. " : "Couldn’t verify this briefing. ",
      draft ? "Copy any unsent text and keep your files before reloading. " : "", refresh);
    panel.prepend(warning);
    warning.scrollIntoView({block: "center"});
    return false;
  }

  window.addEventListener("pageshow", async event => {
    // Some browsers deliver pageshow before restoring history.state.
    if (!event.persisted || await revalidate()) setTimeout(restoreCitation, 0);
  });
})();
