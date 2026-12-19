/* The theme, for the pages that do not load the app: the two legal documents.
   It is loaded in the head and runs before the first paint, so there is no
   flash of the wrong theme, and it reads the same key the app uses, so a reader
   who chose dark in the app reads these documents dark too. There is no switch
   on these pages: the document is the only thing the page asks you to read. */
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
  }
  apply(preferred());
})();
