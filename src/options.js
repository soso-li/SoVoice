import {
  ACTIONS,
  DEFAULT_SETTINGS,
  normalizeBackendUrl,
  normalizeCopyFormat,
  normalizePromptPresets,
  resolvePromptPreset
} from "./shared.js";

const refs = {
  form: document.getElementById("settings-form"),
  backendUrl: document.getElementById("backend-url"),
  copyFormat: document.getElementById("copy-format"),
  promptSelect: document.getElementById("prompt-preset-select"),
  promptName: document.getElementById("prompt-preset-name"),
  promptPreset: document.getElementById("prompt-preset"),
  reset: document.getElementById("reset-defaults"),
  test: document.getElementById("test-connection"),
  status: document.getElementById("status")
};

const state = {
  promptPresets: normalizePromptPresets(DEFAULT_SETTINGS.promptPresets),
  selectedPromptId: DEFAULT_SETTINGS.selectedPromptId,
  savedSignature: ""
};

function send(action, payload = {}) {
  return new Promise((resolve, reject) => {
    chrome.runtime.sendMessage({ action, payload }, (response) => {
      const runtimeError = chrome.runtime.lastError;
      if (runtimeError) {
        reject(new Error(runtimeError.message || "Extension runtime error"));
        return;
      }
      if (!response || !response.ok) {
        reject(new Error(response?.error?.message || "Unknown extension error"));
        return;
      }
      resolve(response.result);
    });
  });
}

function setStatus(message, isError = false) {
  refs.status.textContent = message;
  refs.status.classList.toggle("error", !!isError);
}

function setBusy(button, busy) {
  if (!button) return;
  button.disabled = !!busy;
  button.setAttribute("aria-busy", busy ? "true" : "false");
}

function currentPrompt() {
  return resolvePromptPreset(
    {
      promptPresets: state.promptPresets,
      selectedPromptId: state.selectedPromptId
    }
  );
}

function collectSettings() {
  const prompt = currentPrompt();
  return {
    backendUrl: normalizeBackendUrl(refs.backendUrl.value),
    copyFormat: normalizeCopyFormat(refs.copyFormat.value),
    selectedPromptId: prompt.id,
    promptPresets: state.promptPresets
  };
}

function settingsSignature() {
  return JSON.stringify(collectSettings());
}

function hasUnsavedSettings() {
  return !!state.savedSignature && settingsSignature() !== state.savedSignature;
}

function renderPromptSelect() {
  refs.promptSelect.textContent = "";
  for (const item of state.promptPresets) {
    const option = document.createElement("option");
    option.value = item.id;
    option.textContent = item.name;
    refs.promptSelect.appendChild(option);
  }
  const prompt = currentPrompt();
  refs.promptSelect.value = prompt.id;
  refs.promptName.value = prompt.name;
  refs.promptPreset.value = prompt.content;
}

function render(settings) {
  state.promptPresets = normalizePromptPresets(settings.promptPresets);
  state.selectedPromptId = resolvePromptPreset({
    promptPresets: state.promptPresets,
    selectedPromptId: settings.selectedPromptId
  }).id;
  refs.backendUrl.value = normalizeBackendUrl(settings.backendUrl);
  refs.copyFormat.value = normalizeCopyFormat(settings.copyFormat);
  renderPromptSelect();
  state.savedSignature = settingsSignature();
}

async function load() {
  const result = await send(ACTIONS.GET_SETTINGS);
  render(result.settings || DEFAULT_SETTINGS);
}

refs.promptSelect.addEventListener("change", () => {
  state.selectedPromptId = refs.promptSelect.value;
  renderPromptSelect();
});

refs.form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = event.submitter || refs.form.querySelector("button[type='submit']");
  setBusy(submit, true);
  try {
    const result = await send(ACTIONS.SAVE_SETTINGS, { settings: collectSettings() });
    render(result.settings || collectSettings());
    setStatus("已保存。");
  } catch (error) {
    setStatus(`保存失败：${error instanceof Error ? error.message : String(error)}`, true);
  } finally {
    setBusy(submit, false);
  }
});

refs.reset.addEventListener("click", async () => {
  if (!window.confirm("确定恢复默认设置吗？当前修改将被覆盖。")) return;
  setBusy(refs.reset, true);
  refs.backendUrl.value = DEFAULT_SETTINGS.backendUrl;
  refs.copyFormat.value = DEFAULT_SETTINGS.copyFormat;
  state.promptPresets = normalizePromptPresets(DEFAULT_SETTINGS.promptPresets);
  state.selectedPromptId = DEFAULT_SETTINGS.selectedPromptId;
  renderPromptSelect();
  try {
    const result = await send(ACTIONS.SAVE_SETTINGS, { settings: collectSettings() });
    render(result.settings || collectSettings());
    setStatus("已恢复默认设置。");
  } catch (error) {
    setStatus(`恢复失败：${error instanceof Error ? error.message : String(error)}`, true);
  } finally {
    setBusy(refs.reset, false);
  }
});

refs.test.addEventListener("click", async () => {
  const settings = collectSettings();
  setBusy(refs.test, true);
  setStatus("正在测试连接…");
  try {
    const response = await fetch(`${settings.backendUrl}/api/media`, {
      cache: "no-store",
      signal: AbortSignal.timeout(5000)
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    setStatus("连接正常。");
  } catch (error) {
    setStatus(`连接失败：${error instanceof Error ? error.message : String(error)}`, true);
  } finally {
    setBusy(refs.test, false);
  }
});

window.addEventListener("beforeunload", (event) => {
  if (!hasUnsavedSettings()) return;
  event.preventDefault();
  event.returnValue = "";
});

load();
