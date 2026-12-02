(function () {
  "use strict";

  function csrfToken() {
    var holder = document.querySelector("[data-csrf-token]");
    if (holder) {
      return holder.getAttribute("data-csrf-token");
    }
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") : null;
  }

  document.addEventListener("htmx:configRequest", function (event) {
    if (event.detail.verb === "get") {
      return;
    }
    var token = csrfToken();
    if (token) {
      event.detail.headers["X-CSRF-Token"] = token;
    }
  });

  function rowBoxes(form) {
    return form ? form.querySelectorAll('input[type="checkbox"][name="selected"]') : [];
  }

  function syncSelectAll(form) {
    var all = form && form.querySelector(".select-all");
    if (!all) {
      return;
    }
    var boxes = rowBoxes(form);
    var checked = 0;
    boxes.forEach(function (box) {
      if (box.checked) {
        checked += 1;
      }
    });
    all.checked = boxes.length > 0 && checked === boxes.length;
    all.indeterminate = checked > 0 && checked < boxes.length;
  }

  function revealSelectAll(root) {
    var scope = root && root.querySelectorAll ? root : document;
    scope.querySelectorAll(".select-all").forEach(function (all) {
      all.hidden = false;
      syncSelectAll(all.form);
    });
  }

  document.addEventListener("change", function (event) {
    var box = event.target;
    if (!box.matches) {
      return;
    }
    if (box.matches(".select-all")) {
      rowBoxes(box.form).forEach(function (row) {
        row.checked = box.checked;
      });
      box.indeterminate = false;
    } else if (box.matches('input[type="checkbox"][name="selected"]')) {
      syncSelectAll(box.form);
    }
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      revealSelectAll(document);
    });
  } else {
    revealSelectAll(document);
  }
  document.addEventListener("htmx:load", function (event) {
    revealSelectAll(event.detail && event.detail.elt);
  });

  document.addEventListener("input", function (event) {
    var box = event.target;
    if (!box.matches || !box.matches(".model-filter")) {
      return;
    }
    var term = box.value.trim().toLowerCase();
    var total = 0;
    document.querySelectorAll(".sidebar .group").forEach(function (group) {
      var visible = 0;
      group.querySelectorAll("li").forEach(function (item) {
        var match = item.textContent.toLowerCase().indexOf(term) !== -1;
        item.hidden = !match;
        if (match) {
          visible += 1;
        }
      });
      group.hidden = visible === 0;
      total += visible;
    });
    var empty = document.querySelector(".sidebar .nav-empty");
    if (empty) {
      empty.hidden = total !== 0;
    }
  });

  document.addEventListener("keydown", function (event) {
    var target = event.target;
    var typing = target && target.matches && target.matches("input, textarea, select, [contenteditable]");
    var box = document.querySelector(".model-filter");
    if (!box) {
      return;
    }
    if (event.key === "/" && !typing && !event.ctrlKey && !event.metaKey && !event.altKey) {
      event.preventDefault();
      box.focus();
      box.select();
    } else if (event.key === "Enter" && target === box) {
      var first = document.querySelector(".sidebar li:not([hidden]) a");
      if (first) {
        first.click();
      }
    }
  });

  function showCurrent() {
    var current = document.querySelector('.sidebar a[aria-current="page"]');
    if (current && current.scrollIntoView) {
      current.scrollIntoView({ block: "nearest" });
    }
  }
  document.addEventListener("DOMContentLoaded", showCurrent);
  document.addEventListener("htmx:load", showCurrent);
})();
