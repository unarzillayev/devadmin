(function () {
  "use strict";

  var DELAY = 200;
  var counter = 0;

  function enhance(wrapper) {
    if (wrapper.getAttribute("data-enhanced") === "true") {
      return;
    }
    wrapper.setAttribute("data-enhanced", "true");
    counter += 1;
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

    function clearError() {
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

    function choose(id, text) {
      hidden.value = id;
      chosenText = text;
      visible.value = text;
      if (id !== "") {
        clearError();
      }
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
          choose(item.id, item.text);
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
    visible.addEventListener("focus", function () {
      if (visible.value === chosenText) {
        visible.select();
      }
    });
    visible.addEventListener("blur", function () {
      window.clearTimeout(timer);
      sent += 1;
      shown = sent;
      close();
      visible.value = chosenText;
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
            choose(results[active].id, results[active].text);
          }
        }
      } else if (event.key === "Escape") {
        if (!list.hidden) {
          event.preventDefault();
          close();
          visible.value = chosenText;
        }
      }
    });
  }

  function enhanceAll(root) {
    var scope = root && root.querySelectorAll ? root : document;
    if (scope.matches && scope.matches("[data-autocomplete]")) {
      enhance(scope);
    }
    scope.querySelectorAll("[data-autocomplete]").forEach(enhance);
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
