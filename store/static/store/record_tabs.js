document.addEventListener("DOMContentLoaded", function () {
  var tabContainers = document.querySelectorAll("[data-record-tabs]");
  tabContainers.forEach(function (container) {
    var buttons = container.querySelectorAll("[data-tab-target]");
    var panels = container.querySelectorAll("[data-tab-panel]");

    function activateTab(tabName) {
      buttons.forEach(function (btn) {
        var active = btn.dataset.tabTarget === tabName;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
      panels.forEach(function (panel) {
        var active = panel.dataset.tabPanel === tabName;
        if (active) {
          panel.removeAttribute("hidden");
        } else {
          panel.setAttribute("hidden", "");
        }
      });
    }

    buttons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        activateTab(btn.dataset.tabTarget);
      });
    });

    var initial = container.dataset.initialTab;
    if (initial) {
      activateTab(initial);
    }
  });
});
