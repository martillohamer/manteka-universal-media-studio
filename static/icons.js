(function () {
  const SVG_NS = "http://www.w3.org/2000/svg";

  const PATHS = {
    download: '<path d="M12 3v12m0 0-4-4m4 4 4-4M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>',
    audio: '<path d="M4 14v-4M8 17V7M12 20V4M16 17V7M20 14v-4"/>',
    video: '<rect x="3" y="5" width="14" height="14" rx="2"/><path d="m17 10 4-2.5v9L17 14"/>',
    doc: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h4"/>',
    lufs: '<path d="M4 19V9M10 19V5M16 19v-7M22 19v-4"/>',
    trim: '<circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><path d="M8.2 7.8 20 18M8.2 16.2 14 11M16.5 8.8 20 6"/>',
    folder: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    audit: '<circle cx="11" cy="11" r="7"/><path d="m21 21-4.35-4.35M11 8v6M8 11h6"/>',
    history: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/>',
    broom: '<path d="m19 3-8 8M9 11l4 4-5 6H3v-5z"/>',
    refresh: '<path d="M21 12a9 9 0 0 0-15.5-6.36L3 8"/><path d="M3 3v5h5M3 12a9 9 0 0 0 15.5 6.36L21 16"/><path d="M16 16h5v5"/>',
    search: '<circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/>',
    stop: '<rect x="5" y="5" width="14" height="14" rx="2"/>',
    trash: '<path d="M4 7h16M9 7V5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2M7 7l1 12a2 2 0 0 0 2 2h4a2 2 0 0 0 2-2l1-12"/>',
    save: '<path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><path d="M17 21v-7H7v7M7 3v5h8"/>',
    terminal: '<path d="m4 17 6-5-6-5M12 19h8"/>',
    scanner: '<path d="M4 7V4h3M17 4h3v3M20 17v3h-3M7 20H4v-3M3 12h18"/>'
  };

  function svg(name, size = 16, extraClass = "") {
    const d = PATHS[name] || PATHS.scanner;
    const cls = ["mk-icon", extraClass].filter(Boolean).join(" ");
    return `<svg xmlns="${SVG_NS}" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" class="${cls}" aria-hidden="true">${d}</svg>`;
  }

  function hydrateIcons(root = document) {
    root.querySelectorAll("[data-icon]").forEach((el) => {
      const name = el.getAttribute("data-icon");
      const size = Number(el.getAttribute("data-icon-size") || 15);
      el.innerHTML = svg(name, size);
    });
  }

  window.MK_ICONS = { svg, hydrateIcons };
})();
