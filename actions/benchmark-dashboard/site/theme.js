// The colour theme before the first paint: a file of its own, as the page's CSP has no inline script.
try { document.documentElement.dataset.theme = localStorage.getItem('theme') || 'auto'; } catch (e) { document.documentElement.dataset.theme = 'auto'; }
