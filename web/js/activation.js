(() => {
  const button = document.getElementById("btn-activation");
  const dialog = document.getElementById("activation-dialog");
  const form = document.getElementById("activation-form");
  const message = document.getElementById("activation-message");
  const fields = document.getElementById("activation-fields");
  const submit = document.getElementById("activation-submit");
  const code = form.elements.code;

  async function request(body) {
    const response = await fetch("/api/activation", body === undefined ? { cache: "no-store" } : {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await response.json();
    if (!response.ok) {
      throw new Error(typeof data.detail === "string" ? data.detail : "请检查输入后重试。");
    }
    return data;
  }

  function showStatus(status) {
    fields.hidden = submit.hidden = !!status.active;
    message.textContent = status.active
      ? "本机已永久激活"
      : status.message || "请输入官方发放的激活码。";
  }

  async function open() {
    button.hidden = false;
    if (dialog.open) return;
    message.textContent = "正在检查授权…";
    fields.hidden = submit.hidden = true;
    dialog.showModal();
    try {
      showStatus(await request());
    } catch {
      showStatus({ message: "无法读取授权状态，请重试。" });
    }
  }

  button.addEventListener("click", open);
  document.getElementById("activation-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    code.value = "";
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.hidden || submit.disabled) return;
    const value = code.value.trim();
    if (!/^[A-Za-z0-9_-]{8,100}$/.test(value)) {
      message.textContent = "请输入有效格式的激活码，区分大小写。";
      code.focus();
      return;
    }
    submit.disabled = true;
    message.textContent = "正在激活本机…";
    try {
      const status = await request({ code: value });
      form.reset();
      showStatus(status);
    } catch (error) {
      message.textContent = error.message;
    } finally {
      submit.disabled = false;
    }
  });

  window.activationFetch = async (...args) => {
    const response = await fetch(...args);
    if (response.headers.has("X-Activation-Required")) void open();
    return response;
  };

  request().then(status => { button.hidden = !status.required; }).catch(() => {});
})();
