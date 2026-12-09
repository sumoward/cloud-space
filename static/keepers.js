let saving = false;
document.addEventListener("submit", async (event) => {
  const form = event.target;
  if (!form.matches(".keeper-form")) return;
  event.preventDefault();
  if (saving) return;
  saving = true;
  const feedback = document.getElementById("keeper-feedback");
  const data = new FormData(form);
  const card = form.closest(".match");
  const buttons = [...document.querySelectorAll(".keeper-form button:not(:disabled)")];
  buttons.forEach((button) => { button.disabled = true; });
  try {
    const response = await fetch(form.action, { method: "POST", body: data });
    if (!response.ok) throw new Error();
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    const updated = page.getElementById(card.id);
    const forms = updated.querySelectorAll(".keeper-form");
    card.querySelectorAll(".keeper-form").forEach((current, index) => {
      current.replaceWith(forms[index]);
    });
    feedback.replaceChildren(...page.getElementById("keeper-feedback").childNodes);
  } catch {
    const note = document.createElement("p");
    note.className = "notice";
    note.textContent = "Couldn't confirm the keeper change. Refresh before trying again.";
    feedback.replaceChildren(note);
  } finally {
    buttons.forEach((button) => { button.disabled = false; });
    saving = false;
  }
});
