// Apply a saved theme before first paint (no flash). Loaded synchronously in <head>; kept out of index.html so the
// Content-Security-Policy can be script-src 'self' without hashes or 'unsafe-inline'.
try {
  const t = localStorage.getItem("tahrir-theme");
  if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
} catch (_) {}
