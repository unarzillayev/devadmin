(function () {
  "use strict";

  var DELAY = 200;
  var counter = 0;

  function combobox(wrapper, visible, handlers) {
    counter += 1;
    var listId = "autocomplete-list-" + counter;
    var list = document.createElement("ul");
    list.id = listId;
    list.className = "autocomplete-results";
    list.setAttribute("role", "listbox");
    list.hidden = true;
    wrapper.appendChild(list);

    visible.setAttribute("role", "combobox");
    visible.setAttribute("aria-autocomplete", "list");
    visible.setAttribute("aria-expanded", "false");
    visible.setAttribute("aria-controls", listId);

    var results = [];
    var active = -1;
    var timer = null;
    var sent = 0;
    var shown = 0;

    function close() {
      list.hidden = true;
      list.textContent = "";
      results = [];
      active = -1;
      visible.setAttribute("aria-expanded", "false");
      visible.removeAttribute("aria-activedescendant");
    }

    function pick(item) {
      handlers.choose(item.id, item.text);
      close();
    }

    function highlight(index) {
      var options = list.querySelectorAll("[role=option]");
      options.forEach(function (option, position) {
        option.setAttribute("aria-selected", position === index ? "true" : "false");
      });
      active = index;
      if (index >= 0 && options[index]) {
        visible.setAttribute("aria-activedescendant", options[index].id);
        options[index].scrollIntoView({ block: "nearest" });
      } else {
        visible.removeAttribute("aria-activedescendant");
      }
    }

    function show(items) {
      list.textContent = "";
      results = items;
      active = -1;
      if (!items.length) {
        var empty = document.createElement("li");
        empty.className = "autocomplete-empty";
        var searches = wrapper.getAttribute("data-searches");
        empty.textContent = searches ? "No matches (searches by " + searches + ")" : "No matches";
        list.appendChild(empty);
      }
      items.forEach(function (item, index) {
        var option = document.createElement("li");
        option.id = listId + "-" + index;
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", "false");
        option.textContent = item.text;
        var key = document.createElement("span");
        key.className = "autocomplete-key";
        key.textContent = item.id;
        option.appendChild(key);
        option.addEventListener("mousedown", function (event) {
          event.preventDefault();
          pick(item);
        });
        list.appendChild(option);
      });
      list.hidden = false;
      visible.setAttribute("aria-expanded", "true");
    }

    function search() {
      sent += 1;
      var ticket = sent;
      var address = new URL(wrapper.getAttribute("data-url"), window.location.href);
      address.searchParams.set("q", visible.value.trim());
      fetch(address.toString(), {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      })
        .then(function (response) {
          return response.ok ? response.json() : { results: [] };
        })
        .then(function (body) {
          if (ticket < shown || document.activeElement !== visible) {
            return;
          }
          shown = ticket;
          show(Array.isArray(body.results) ? body.results : []);
        })
        .catch(function () {
          if (ticket >= shown) {
            close();
          }
        });
    }

    function schedule() {
      window.clearTimeout(timer);
      timer = window.setTimeout(search, DELAY);
    }

    visible.addEventListener("input", schedule);
    visible.addEventListener("focus", handlers.focus);
    visible.addEventListener("blur", function () {
      window.clearTimeout(timer);
      sent += 1;
      shown = sent;
      close();
      handlers.restore();
    });
    visible.addEventListener("keydown", function (event) {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        if (list.hidden) {
          search();
        } else if (results.length) {
          highlight(Math.min(active + 1, results.length - 1));
        }
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        if (results.length) {
          highlight(Math.max(active - 1, 0));
        }
      } else if (event.key === "Enter") {
        if (!list.hidden) {
          event.preventDefault();
          if (active >= 0 && results[active]) {
            pick(results[active]);
          }
        } else if (handlers.many) {
          event.preventDefault();
        }
      } else if (event.key === "Escape") {
        if (!list.hidden) {
          event.preventDefault();
          close();
          handlers.restore();
        }
      }
    });
  }

  function clearError(wrapper, visible) {
    var describedBy = visible.getAttribute("aria-describedby");
    if (describedBy) {
      var message = document.getElementById(describedBy);
      if (message && message.classList.contains("field-error")) {
        message.remove();
      }
    }
    visible.removeAttribute("aria-describedby");
    visible.removeAttribute("aria-invalid");
    var field = wrapper.closest(".field");
    if (field) {
      field.classList.remove("has-error");
    }
  }

  function claim(wrapper) {
    if (wrapper.getAttribute("data-enhanced") === "true") {
      return false;
    }
    wrapper.setAttribute("data-enhanced", "true");
    return true;
  }

  function enhance(wrapper) {
    if (!claim(wrapper)) {
      return;
    }
    var visible = wrapper.querySelector("input[type=text]");
    var current = wrapper.querySelector(".fk-current");
    var hidden = document.createElement("input");
    hidden.type = "hidden";
    hidden.name = visible.name;
    hidden.value = visible.value;
    visible.removeAttribute("name");
    wrapper.appendChild(hidden);
    if (current) {
      current.hidden = true;
    }

    var chosenText = wrapper.getAttribute("data-repr") || hidden.value;
    visible.value = chosenText;

    function choose(id, text) {
      hidden.value = id;
      chosenText = text;
      visible.value = text;
      if (id !== "") {
        clearError(wrapper, visible);
      }
    }

    combobox(wrapper, visible, {
      choose: choose,
      focus: function () {
        if (visible.value === chosenText) {
          visible.select();
        }
      },
      restore: function () {
        visible.value = chosenText;
      },
    });

    if (wrapper.hasAttribute("data-nullable")) {
      var clear = document.createElement("button");
      clear.type = "button";
      clear.className = "link-button autocomplete-clear";
      clear.textContent = "Clear";
      clear.addEventListener("click", function () {
        choose("", "");
        visible.focus();
      });
      wrapper.appendChild(clear);
    }
  }

  function enhanceMany(wrapper) {
    if (!claim(wrapper)) {
      return;
    }
    var visible = wrapper.querySelector("input[type=text]");
    var name = wrapper.getAttribute("data-name");
    var list = document.getElementById(wrapper.getAttribute("data-list"));
    if (!visible || !name || !list) {
      return;
    }
    var room = parseInt(wrapper.getAttribute("data-room") || "0", 10);
    var full = document.createElement("span");
    full.className = "hint link-note";
    full.textContent = "This form cannot hold more links for this field. Removing links, saving and reloading the page leaves room for more.";
    full.hidden = true;
    wrapper.appendChild(full);
    var pending = document.createElement("span");
    pending.className = "hint link-pending";
    pending.setAttribute("aria-live", "polite");
    pending.hidden = true;
    wrapper.appendChild(pending);

    function showPending() {
      var typed = visible.value.trim();
      if (typed !== "" && room <= 0) {
        pending.hidden = true;
        pending.textContent = "";
        full.hidden = false;
        return;
      }
      pending.hidden = typed === "";
      pending.textContent = typed === "" ? "" : "Will be added as key " + typed + " when you save, unless you pick a result.";
    }

    visible.addEventListener("input", showPending);

    function add(id, text) {
      var boxes = list.querySelectorAll("input[type=checkbox]");
      for (var index = 0; index < boxes.length; index += 1) {
        if (boxes[index].value === id) {
          boxes[index].checked = true;
          return;
        }
      }
      if (room <= 0) {
        full.hidden = false;
        return;
      }
      room -= 1;
      var item = document.createElement("li");
      var label = document.createElement("label");
      label.className = "check";
      var box = document.createElement("input");
      box.type = "checkbox";
      box.name = name;
      box.value = id;
      box.checked = true;
      label.appendChild(box);
      label.appendChild(document.createTextNode(" " + text + " (#" + id + ")"));
      item.appendChild(label);
      list.appendChild(item);
    }

    combobox(wrapper, visible, {
      choose: function (id, text) {
        if (id !== "") {
          add(id, text);
          clearError(wrapper, visible);
        }
        visible.value = "";
        showPending();
      },
      focus: function () {},
      restore: function () {},
      many: true,
    });
  }

  function enhanceAll(root) {
    var scope = root && root.querySelectorAll ? root : document;
    if (scope.matches && scope.matches("[data-autocomplete]")) {
      enhance(scope);
    }
    if (scope.matches && scope.matches("[data-autocomplete-many]")) {
      enhanceMany(scope);
    }
    scope.querySelectorAll("[data-autocomplete]").forEach(enhance);
    scope.querySelectorAll("[data-autocomplete-many]").forEach(enhanceMany);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      enhanceAll(document);
    });
  } else {
    enhanceAll(document);
  }
  document.addEventListener("htmx:load", function (event) {
    enhanceAll(event.detail && event.detail.elt);
  });
})();
