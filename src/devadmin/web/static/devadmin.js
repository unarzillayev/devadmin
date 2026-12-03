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

  var loadedAssets = document.querySelector('meta[name="devadmin-assets"]');

  document.addEventListener("htmx:beforeSwap", function (event) {
    var detail = event.detail || {};
    var verb = String((detail.requestConfig || {}).verb || "").toLowerCase();
    var found = /<meta name="devadmin-assets" content="([0-9a-f]+)">/.exec(detail.serverResponse || "");
    if (!loadedAssets || verb !== "get" || !found || found[1] === loadedAssets.getAttribute("content")) {
      return;
    }
    detail.shouldSwap = false;
    window.location.assign((detail.pathInfo && detail.pathInfo.finalRequestPath) || window.location.href);
  });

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

  var ROW_ATTRIBUTES = ["name", "id", "for", "aria-describedby", "data-list"];

  function numberRow(row, index) {
    var nodes = [row].concat(Array.prototype.slice.call(row.querySelectorAll("*")));
    nodes.forEach(function (node) {
      ROW_ATTRIBUTES.forEach(function (attribute) {
        var value = node.getAttribute(attribute);
        if (value && value.indexOf("__index__") !== -1) {
          node.setAttribute(attribute, value.split("__index__").join(String(index)));
        }
      });
    });
  }

  function addRow(button) {
    var section = button.closest("[data-inline]");
    var template = section && section.querySelector("template[data-inline-template]");
    var total = section && section.querySelector("input[data-inline-total]");
    var body = section && section.querySelector("tbody[data-inline-rows]");
    if (!template || !total || !body) {
      return;
    }
    var room = parseInt(button.getAttribute("data-room") || "0", 10);
    if (room <= 0) {
      return;
    }
    var index = parseInt(total.value || "0", 10);
    var fragment = template.content.cloneNode(true);
    var rows = Array.prototype.slice.call(fragment.querySelectorAll("tr"));
    rows.forEach(function (row) {
      numberRow(row, index);
    });
    body.appendChild(fragment);
    total.value = String(index + 1);
    button.setAttribute("data-room", String(room - 1));
    var empty = section.querySelector(".inline-empty");
    if (empty) {
      empty.hidden = true;
    }
    if (room - 1 <= 0) {
      button.hidden = true;
      var full = section.querySelector("[data-inline-full]");
      if (full) {
        full.hidden = false;
      }
    }
    rows.forEach(function (row) {
      row.dispatchEvent(new CustomEvent("htmx:load", { bubbles: true, detail: { elt: row } }));
    });
    var first = rows.length ? rows[0].querySelector("input:not([type=hidden]), select, textarea") : null;
    if (first) {
      first.focus();
    }
  }

  function revealAddButtons(root) {
    var scope = root && root.querySelectorAll ? root : document;
    var buttons = Array.prototype.slice.call(scope.querySelectorAll("button[data-inline-add]"));
    if (scope.matches && scope.matches("button[data-inline-add]")) {
      buttons.push(scope);
    }
    buttons.forEach(function (button) {
      if (parseInt(button.getAttribute("data-room") || "0", 10) > 0) {
        button.hidden = false;
      }
    });
  }

  document.addEventListener("click", function (event) {
    var button = event.target && event.target.closest ? event.target.closest("button[data-inline-add]") : null;
    if (button) {
      event.preventDefault();
      addRow(button);
    }
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      revealAddButtons(document);
    });
  } else {
    revealAddButtons(document);
  }
  document.addEventListener("htmx:load", function (event) {
    revealAddButtons(event.detail && event.detail.elt);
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
