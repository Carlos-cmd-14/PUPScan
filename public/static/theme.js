/* The theme, for the pages that do not load the app: the two legal documents.
   It is loaded in the head and runs before the first paint, so there is no
   flash of the wrong theme, and it reads and writes the same key the app uses,
   so the choice carries in both directions. */
(function () {
  var KEY = "pupscan-theme";
  function preferred() {
    try {
      var stored = localStorage.getItem(KEY);
      if (stored === "light" || stored === "dark") return stored;
    } catch (error) { /* storage can be denied; the system setting still works */ }
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  function apply(theme) {
    document.documentElement.dataset.theme = theme;
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", theme === "dark" ? "#120B0D" : "#8C1D40");
    document.querySelectorAll("[data-theme-toggle]").forEach(function (button) {
      var on = theme === "dark";
      button.setAttribute("aria-checked", on ? "true" : "false");
      button.dataset.state = on ? "on" : "off";
      var label = button.querySelector(".theme-toggle-label");
      if (label) label.textContent = on ? "Dark" : "Light";
    });
  }
  function toggle() {
    var next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    try { localStorage.setItem(KEY, next); } catch (error) { /* ignore */ }
    apply(next);
  }
  window.PUPScanTheme = { apply: apply, toggle: toggle, key: KEY };
  apply(preferred());
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-theme-toggle]").forEach(function (button) {
      button.addEventListener("click", toggle);
    });
    apply(document.documentElement.dataset.theme === "dark" ? "dark" : "light");
  });
})();
