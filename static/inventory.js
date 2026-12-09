const filters = document.getElementById("inventory-filters");
const search = filters.elements.q;

function restoreFilters() {
  setTimeout(() => {
    search.value = search.defaultValue;
    filters.querySelectorAll("select").forEach((select) => {
      const index = [...select.options].findIndex((option) => option.defaultSelected);
      select.selectedIndex = Math.max(0, index);
    });
  }, 0);
}

window.addEventListener("pageshow", restoreFilters);
window.addEventListener("popstate", restoreFilters);
filters.addEventListener("submit", () => { search.value = search.value.trim(); });
search.addEventListener("input", () => {
  if (!search.value && search.defaultValue) filters.requestSubmit();
});

const bulk = document.getElementById("bulk-transfer");
if (bulk) {
  const all = document.getElementById("select-visible");
  const folder = document.getElementById("transfer-folder");
  const files = [...document.querySelectorAll('input[name="selection"]')];
  all.disabled = files.length === 0;
  const update = () => {
    all.checked = files.length > 0 && files.every((file) => file.checked);
    all.indeterminate = !all.checked && files.some((file) => file.checked);
    const select = bulk.elements.destination;
    const selected = files.filter((file) => file.checked);
    [...select.options].slice(1).forEach((option) => {
      option.disabled = folder?.checked
        ? option.hasAttribute("data-folder-blocked")
        : selected.some((file) => !file.dataset.destinations.split(" ").includes(option.value));
      option.textContent = option.dataset.name + (option.disabled ? " (not available for this selection)" : "");
    });
    if (select.selectedOptions[0]?.disabled) select.value = "";
  };
  all.addEventListener("change", () => {
    files.forEach((file) => { file.checked = all.checked; });
    update();
  });
  files.forEach((file) => file.addEventListener("change", update));
  folder?.addEventListener("change", () => {
    bulk.elements.folder.disabled = !folder.checked;
    all.disabled = folder.checked || files.length === 0;
    files.forEach((file) => { file.disabled = folder.checked; });
    update();
  });
  update();
}

document.querySelectorAll(".transfer, .bulk-transfer").forEach((form) => {
  const details = form.closest("details");
  const feedback = form.querySelector(".transfer-message");
  let pending = false;
  const show = (text) => {
    feedback.textContent = text;
    feedback.hidden = !text;
  };
  details?.addEventListener("toggle", () => {
    if (!details.open && !pending) {
      form.reset();
      show("");
    }
  });
  form.querySelector(".cancel-transfer")?.addEventListener("click", () => { details.open = false; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (pending) return;
    const data = new FormData(form, event.submitter);
    if (data.get("operation") === "Move" && data.get("confirm") !== "yes") {
      show("Check the confirmation box before moving an item.");
      return;
    }
    if (form === bulk && !data.has("folder") && !data.has("selection")) {
      show("Select at least one file.");
      return;
    }
    pending = true;
    show("");
    const buttons = [...form.querySelectorAll("button")];
    buttons.forEach((button) => { button.disabled = true; });
    try {
      const response = await fetch(form.action, {
        method: "POST", body: data, headers: { Accept: "application/json" },
      });
      const result = await response.json();
      if (result.location) {
        window.location.assign(result.location);
        return;
      }
      show(result.message || "This transfer could not start.");
    } catch {
      show("Couldn't confirm the transfer. Check Jobs before retrying.");
    } finally {
      pending = false;
      buttons.forEach((button) => { button.disabled = false; });
    }
  });
});
