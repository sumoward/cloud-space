document.querySelectorAll(".scan-form").forEach((form) => {
  const button = form.querySelector("button");
  const feedback = form.querySelector(".scan-feedback");
  const jobs = form.querySelector(".scan-jobs");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (button.disabled) return;
    const show = (text, retry) => {
      feedback.textContent = text;
      feedback.hidden = false;
      button.textContent = retry ? "Retry scan" : "Scan";
      jobs.hidden = retry;
    };
    button.disabled = true;
    try {
      const response = await fetch(form.action, {
        method: "POST", body: new FormData(form), headers: { Accept: "application/json" },
      });
      if (!response.ok) {
        show("Scan did not start. Check your connection and retry.", true);
      } else {
        show("Scan queued.", false);
      }
    } catch {
      show("Could not reach Cloud Space. Reconnect and retry the scan.", true);
    } finally {
      button.disabled = false;
    }
  });
});
