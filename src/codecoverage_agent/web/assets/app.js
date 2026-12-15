// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

"use strict";

const PATH_STORAGE_KEY = "codecoverage-agent.source-paths.v1";
const RECENT_STORAGE_KEY = "codecoverage-agent.recent.v1";
const RECENT_LIMIT = 5;
const GAP_SELECTION_LIMIT = 12;
const GAP_POLL_MS = 1500;

const state = {
  session: null,
  intake: null,
  inference: null,
  known: null,
  clarification: null,
  clarificationError: null,
  report: null,
  reportGenerating: false,
  reportRequestedRunId: null,
  reportRequestId: 0,
  reportError: null,
  expandedApiDetails: new Set(),
  coverageDetailView: null,
  analysis: null,
  analysisTimer: null,
  markdown: "",
  resultFilter: "all",
  selectedGapApiIds: new Set(),
  gapAnalysis: null,
  gapProgress: null,
  openGapSections: new Set(),
  gapAnalyzing: false,
  gapError: null,
  busy: false,
  connecting: false,
  modelCatalogLoading: false,
  modelCatalogRequestId: 0,
  modelOptions: [],
  connectionEditing: false,
  authMode: "login",
  pendingSave: false,
  indexTimer: null,
  indexJob: null,
  indexPollError: null,
  reportTimer: null,
  activityTimer: null,
  activityStartedAt: null,
  activityElapsedMs: 0,
  directoryListing: null,
  directoryBrowser: null,
  rejectedCandidateIds: new Set(),
  selectedHeaders: new Set(),
  messages: [],
  messageKeys: new Set(),
  conversationLength: 0,
};

const byId = (id) => document.getElementById(id);
const elements = Object.fromEntries([
  "new-analysis", "flow-steps", "app-shell", "session-label", "account-button", "account-menu",
  "model-connection-status", "model-connection-label", "model-connection-card",
  "model-connected-summary", "model-connected-detail", "model-change",
  "model-connection-form", "model-api-key", "model-name", "model-load",
  "model-provider-name", "model-provider-base-url", "model-catalog-status", "model-http-warning",
  "model-connection-error", "model-disconnect", "model-cancel-change", "model-connect",
  "model-dialog", "model-dialog-content", "model-dialog-close", "setup-model-connection",
  "agent-title", "agent-subtitle", "agent-status", "intake-start", "intake-form",
  "workspace-root-value", "build-root", "browse-build-root", "project-path",
  "browse-project-path", "test-path", "browse-test-path", "target-api",
  "start-analysis", "form-error", "known-inputs-card", "setup-lock-message",
  "recent-analyses", "recent-list", "result-actions", "change-target",
  "agent-workspace", "known-summary", "known-details", "agent-activity",
  "agent-activity-label", "agent-activity-elapsed", "agent-activity-title",
  "agent-activity-detail", "conversation", "plan-card",
  "index-recovery", "retry-index",
  "conversation-recovery", "retry-conversation", "change-conversation-model",
  "plan-summary", "plan-overview", "plan-warnings", "plan-api-samples", "plan-json", "confirm-plan",
  "header-selection", "selected-header-summary", "selected-header-list", "review-headers", "more-headers",
  "agent-form", "agent-input",
  "report-subtitle", "report-status", "download-report", "save-report", "report-body",
  "auth-backdrop", "auth-close", "auth-title", "auth-copy", "login-tab", "register-tab",
  "auth-form", "display-name-group", "display-name", "username", "password",
  "confirm-password-group", "confirm-password", "auth-error", "auth-submit", "toast",
  "directory-browser-backdrop", "directory-browser-close", "directory-browser-title",
  "directory-browser-copy", "directory-browser-path", "directory-browser-up",
  "directory-browser-list", "directory-browser-select",
].map((id) => [id, byId(id)]));

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (options.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  if (options.method && options.method !== "GET" && state.session?.csrfToken) {
    headers.set("X-CSRF-Token", state.session.csrfToken);
  }
  const response = await fetch(path, { credentials: "same-origin", ...options, headers });
  const contentType = response.headers.get("Content-Type") || "";
  const value = contentType.includes("application/json")
    ? await response.json()
    : await response.text();
  if (!response.ok) {
    const error = new Error(value?.detail || value?.error || response.statusText);
    error.status = response.status;
    error.code = value?.error;
    throw error;
  }
  return value;
}

function showError(element, message) {
  element.textContent = message || "";
  element.hidden = !message;
}

function setBusy(busy) {
  state.busy = busy;
  renderSetupAvailability();
  elements["confirm-plan"].disabled = busy;
  elements["agent-input"].disabled = busy;
  elements["agent-form"].querySelector("button").disabled = busy;
}

function renderSetupAvailability() {
  const connected = Boolean(state.session?.modelConnection?.connected);
  const disabled = state.busy || !connected;
  for (const id of [
    "build-root", "browse-build-root", "project-path", "browse-project-path",
    "test-path", "browse-test-path", "target-api", "start-analysis",
  ]) {
    elements[id].disabled = disabled;
  }
  elements["known-inputs-card"].classList.toggle("locked", !connected);
  elements["setup-lock-message"].hidden = connected;
}

const directoryChoices = {
  buildRoot: {
    input: "build-root",
    title: "Choose a Build Root",
    copy: "Select one downloaded build below the Workspace Root.",
    next: "project-path",
  },
  projectPath: {
    input: "project-path",
    title: "Choose a Project Path",
    copy: "Select the product source directory inside the current Build Root.",
    next: "test-path",
  },
  testPath: {
    input: "test-path",
    title: "Choose a Test Path",
    copy: "Select the test source directory inside the current Build Root.",
    next: "target-api",
  },
};

async function openDirectoryBrowser(choice) {
  showError(elements["form-error"], "");
  const config = directoryChoices[choice];
  if (!config) return;
  const buildRoot = choice === "buildRoot" ? null : elements["build-root"].value.trim();
  if (choice !== "buildRoot" && !buildRoot) {
    showError(elements["form-error"], "Choose or enter a Build Root first.");
    elements["build-root"].focus();
    return;
  }
  state.directoryBrowser = { choice, buildRoot };
  elements["directory-browser-title"].textContent = config.title;
  elements["directory-browser-copy"].textContent = config.copy;
  const requested = elements[config.input].value.trim() || ".";
  try {
    await loadDirectory(requested);
  } catch (_) {
    if (requested === ".") return;
    try {
      await loadDirectory(".");
      showError(elements["form-error"], "");
    } catch (_) {
      return;
    }
  }
  elements["directory-browser-backdrop"].hidden = false;
}

async function loadDirectory(path) {
  const parameters = new URLSearchParams({ path });
  if (state.directoryBrowser?.buildRoot) {
    parameters.set("buildRoot", state.directoryBrowser.buildRoot);
  }
  try {
    state.directoryListing = await api(`/api/directories?${parameters.toString()}`);
    renderDirectoryBrowser();
  } catch (error) {
    showError(elements["form-error"], `The directory browser could not open that folder: ${error.message}`);
    closeDirectoryBrowser();
    throw error;
  }
}

function renderDirectoryBrowser() {
  const listing = state.directoryListing;
  if (!listing) return;
  const segments = [listing.workspace_root];
  if (listing.build_root) segments.push(listing.build_root);
  if (listing.path !== ".") segments.push(listing.path);
  elements["directory-browser-path"].textContent = segments.join(" / ");
  elements["directory-browser-up"].disabled = listing.parent === null;
  const directories = listing.directories || [];
  elements["directory-browser-list"].replaceChildren(
    ...(directories.length
      ? directories.map((directory) => node("button", {
        className: "directory-button",
        type: "button",
        dataset: { directoryPath: directory.path },
      }, node("span", { className: "directory-icon", ariaHidden: "true" }, "▸"), directory.name))
      : [node("p", { className: "directory-empty" }, "No subdirectories in this folder.")])
  );
}

function closeDirectoryBrowser() {
  elements["directory-browser-backdrop"].hidden = true;
}

async function selectDirectory() {
  const config = directoryChoices[state.directoryBrowser?.choice];
  const listing = state.directoryListing;
  if (!listing || !config) return;
  elements[config.input].value = listing.path;
  persistPathPreferences();
  closeDirectoryBrowser();
  const suggestTests = config.input === "project-path" && !elements["test-path"].value.trim();
  if (suggestTests && await suggestTestPath(listing)) {
    elements["target-api"].focus();
    return;
  }
  elements[config.next].focus();
}

// Most projects keep their tests in a tests directory inside or beside the sources.
async function suggestTestPath(listing) {
  const find = (directories) => (directories || []).find((directory) => /^tests?$/i.test(directory.name));
  let tests = find(listing.directories);
  if (!tests && listing.parent !== null) {
    const parameters = new URLSearchParams({ path: listing.parent || "." });
    if (listing.build_root) parameters.set("buildRoot", listing.build_root);
    try {
      tests = find((await api(`/api/directories?${parameters.toString()}`)).directories);
    } catch (_) {
      return false;
    }
  }
  if (!tests || elements["test-path"].value.trim()) return false;
  elements["test-path"].value = tests.path;
  persistPathPreferences();
  return true;
}

function persistPathPreferences() {
  try {
    localStorage.setItem(PATH_STORAGE_KEY, JSON.stringify({
      workspaceRoot: state.session?.workspaceRoot || "",
      buildRoot: elements["build-root"].value.trim(),
      projectPath: elements["project-path"].value.trim(),
      testPath: elements["test-path"].value.trim(),
    }));
  } catch (_) {
    // Local storage is optional; analysis remains fully usable without it.
  }
}

function restorePathPreferences() {
  try {
    const saved = JSON.parse(localStorage.getItem(PATH_STORAGE_KEY) || "null");
    if (!saved || saved.workspaceRoot !== state.session?.workspaceRoot) return;
    elements["build-root"].value = saved.buildRoot || "";
    elements["project-path"].value = saved.projectPath || "";
    elements["test-path"].value = saved.testPath || "";
  } catch (_) {
    // Ignore malformed or unavailable local storage.
  }
}

function recentAnalyses() {
  try {
    const saved = JSON.parse(localStorage.getItem(RECENT_STORAGE_KEY) || "[]");
    return Array.isArray(saved)
      ? saved.filter((item) => item?.workspaceRoot === state.session?.workspaceRoot)
      : [];
  } catch (_) {
    return [];
  }
}

function rememberAnalysis(known) {
  try {
    const entry = { workspaceRoot: state.session?.workspaceRoot || "", ...known };
    const same = (item) => ["workspaceRoot", "buildRoot", "projectPath", "testPath", "targetApi"]
      .every((key) => item?.[key] === entry[key]);
    const saved = JSON.parse(localStorage.getItem(RECENT_STORAGE_KEY) || "[]");
    const kept = (Array.isArray(saved) ? saved : []).filter((item) => !same(item));
    localStorage.setItem(RECENT_STORAGE_KEY, JSON.stringify([entry, ...kept].slice(0, RECENT_LIMIT)));
  } catch (_) {
    // Local storage is optional, as for the source paths.
  }
}

function renderRecentAnalyses() {
  const recent = recentAnalyses();
  elements["recent-analyses"].hidden = recent.length === 0;
  const connected = Boolean(state.session?.modelConnection?.connected);
  elements["recent-list"].replaceChildren(...recent.map((item, index) => node("button", {
    className: "recent-chip",
    type: "button",
    disabled: state.busy || !connected,
    title: [item.buildRoot, item.projectPath, item.testPath, item.targetApi].join("\n"),
    dataset: { recentIndex: String(index) },
  }, node("strong", {}, item.targetApi), node("small", {}, item.buildRoot))));
}

function useRecentAnalysis(index) {
  const item = recentAnalyses()[index];
  if (!item) return;
  elements["build-root"].value = item.buildRoot || "";
  elements["project-path"].value = item.projectPath || "";
  elements["test-path"].value = item.testPath || "";
  elements["target-api"].value = item.targetApi || "";
  persistPathPreferences();
  showError(elements["form-error"], "");
  elements["start-analysis"].focus();
}

function addMessage(key, role, text, options = {}) {
  if (state.messageKeys.has(key)) return;
  state.messageKeys.add(key);
  state.messages.push({ key, role, text, ...options });
}

function render() {
  renderAccount();
  renderModelConnection();
  renderAgent();
  renderReport();
  ensureReport();
}

function renderModelConnection() {
  const dialog = elements["model-dialog"];
  const container = state.intake ? elements["model-dialog-content"] : elements["setup-model-connection"];
  if (elements["model-connection-card"].parentElement !== container) {
    container.append(elements["model-connection-card"]);
  }
  if (state.intake && state.connectionEditing && !dialog.open) dialog.showModal();
  if ((!state.intake || !state.connectionEditing) && dialog.open) dialog.close();
  const connection = state.session?.modelConnection || {};
  const connected = Boolean(connection?.connected);
  const showForm = !connected || state.connectionEditing;
  const modelReady = state.modelOptions.length > 0;
  // Catalog ids name the provider too, as in anthropic::claude-5-5-sonnet.
  const model = String(connection.model || "").split("::").pop();
  elements["model-connection-status"].hidden = !connected;
  elements["model-connection-status"].title = connection.model || "";
  elements["model-connection-label"].textContent = connected
    ? `Agent connected · ${model || "model ready"}`
    : "Agent disconnected";
  elements["model-connected-summary"].hidden = showForm;
  elements["model-connected-detail"].textContent = `${model || "Model"} · key held in session memory`;
  elements["model-http-warning"].hidden = location.protocol !== "http:"
    || ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
  elements["model-connection-form"].hidden = !showForm;
  elements["model-connection-card"].classList.toggle("connected", connected && !showForm);
  elements["model-provider-name"].textContent = connection.provider || "Model service";
  elements["model-provider-base-url"].textContent = connection.baseUrl || "Not configured";
  elements["model-api-key"].disabled = state.connecting || state.modelCatalogLoading;
  elements["model-name"].disabled = state.connecting || state.modelCatalogLoading || !modelReady;
  elements["model-load"].disabled = state.connecting
    || state.modelCatalogLoading
    || elements["model-api-key"].value.trim().length < 8;
  elements["model-load"].textContent = state.modelCatalogLoading ? "Loading…" : "Load models";
  elements["model-connect"].disabled = state.connecting
    || state.modelCatalogLoading
    || !elements["model-name"].value;
  elements["model-change"].disabled = state.connecting;
  elements["model-disconnect"].disabled = state.connecting;
  elements["model-cancel-change"].disabled = state.connecting;
  elements["model-connect"].textContent = state.connecting
    ? "Connecting…"
    : connected ? "Replace connection" : "Connect Agent";
  elements["model-cancel-change"].hidden = !connected;
  elements["model-catalog-status"].classList.toggle("loading", state.modelCatalogLoading);
  elements["model-catalog-status"].textContent = state.modelCatalogLoading
    ? "Loading chat models…"
    : modelReady
      ? `${state.modelOptions.length} chat models loaded. Choose the model for this session.`
      : "The service will list the models available to this key.";
  renderSetupAvailability();
}

function populateModelConnectionFields() {
  elements["model-api-key"].value = "";
  invalidateModelCatalog(false);
}

function renderModelOptions(preferredModel = "") {
  const placeholder = node("option", { value: "" }, "Select a model");
  const options = state.modelOptions.map((option) => node(
    "option",
    { value: option.id },
    option.label || option.id,
  ));
  elements["model-name"].replaceChildren(placeholder, ...options);
  if (state.modelOptions.some((option) => option.id === preferredModel)) {
    elements["model-name"].value = preferredModel;
  }
}

function invalidateModelCatalog(shouldRender = true) {
  state.modelCatalogRequestId += 1;
  state.modelCatalogLoading = false;
  state.modelOptions = [];
  elements["model-name"].replaceChildren(
    node("option", { value: "" }, "Enter a key, then load models"),
  );
  if (shouldRender) renderModelConnection();
}

async function loadModelCatalog() {
  const apiKey = elements["model-api-key"].value;
  showError(elements["model-connection-error"], "");
  if (apiKey.trim().length < 8) {
    showError(elements["model-connection-error"], "Enter a valid API key first.");
    elements["model-api-key"].focus();
    return;
  }
  const requestId = ++state.modelCatalogRequestId;
  state.modelCatalogLoading = true;
  state.modelOptions = [];
  renderModelOptions();
  renderModelConnection();
  try {
    const catalog = await api("/api/model-catalog", {
      method: "POST",
      body: JSON.stringify({ apiKey }),
    });
    if (requestId !== state.modelCatalogRequestId) return;
    state.modelOptions = Array.isArray(catalog.models) ? catalog.models : [];
    renderModelOptions(state.session?.modelConnection?.model || "");
    if (!state.modelOptions.length) {
      throw new Error("The service returned no chat models for this key.");
    }
  } catch (error) {
    if (requestId !== state.modelCatalogRequestId) return;
    state.modelOptions = [];
    renderModelOptions();
    showError(elements["model-connection-error"], error.message);
  } finally {
    if (requestId === state.modelCatalogRequestId) {
      state.modelCatalogLoading = false;
      renderModelConnection();
    }
  }
}

function editModelConnection() {
  state.connectionEditing = true;
  populateModelConnectionFields();
  showError(elements["model-connection-error"], "");
  renderModelConnection();
  elements["model-api-key"].focus();
}

function cancelModelConnectionChange() {
  state.connectionEditing = false;
  populateModelConnectionFields();
  showError(elements["model-connection-error"], "");
  renderModelConnection();
}

async function connectModel(event) {
  event.preventDefault();
  showError(elements["model-connection-error"], "");
  state.connecting = true;
  renderModelConnection();
  try {
    state.session.modelConnection = await api("/api/model-connection", {
      method: "POST",
      body: JSON.stringify({
        apiKey: elements["model-api-key"].value,
        model: elements["model-name"].value.trim(),
      }),
    });
    state.connectionEditing = false;
    toast("Agent connected for this browser session.");
  } catch (error) {
    showError(elements["model-connection-error"], error.message);
  } finally {
    elements["model-api-key"].value = "";
    invalidateModelCatalog(false);
    state.connecting = false;
    render();
  }
}

async function disconnectModel() {
  state.connecting = true;
  renderModelConnection();
  try {
    state.session.modelConnection = await api("/api/model-connection/disconnect", {
      method: "POST",
      body: "{}",
    });
    state.connectionEditing = false;
    populateModelConnectionFields();
    toast("Agent disconnected. The in-memory key was removed.");
  } catch (error) {
    showError(elements["model-connection-error"], error.message);
  } finally {
    state.connecting = false;
    render();
  }
}

function renderAccount() {
  const account = state.session?.account;
  elements["session-label"].textContent = account
    ? account.profile.displayName
    : "Guest session";
  elements["account-button"].textContent = account ? "Profile" : "Sign in";
  if (account && !elements["account-menu"].hidden) {
    elements["account-menu"].replaceChildren(
      node("button", { type: "button", dataset: { action: "logout" } }, "Sign out")
    );
  } else if (!account) {
    elements["account-menu"].hidden = true;
  }
}

function intakePresentation() {
  const intake = state.intake;
  const preview = intake?.plan_preview;
  const selectionReviewed = selectionMatchesPreview();
  const blockers = selectionReviewed ? preview?.healthCheck?.blockers || [] : [];
  const apis = preview?.target?.apis || [];
  const scopeReady = Boolean(
    intake?.state === "PLAN_REVIEW"
    && preview
    && blockers.length === 0
    && apis.length > 0
    && selectionReviewed
  );

  if (!intake) {
    return {
      phase: "SETUP",
      scopeReady: false,
      badge: null,
      subtitle: "Static API coverage for C and C++. Nothing is built or run.",
      canTalk: false,
      running: false,
    };
  }
  if (intake.state === "FAILED") {
    return {
      phase: "FAILED",
      scopeReady: false,
      badge: ["Needs attention", "failed"],
      subtitle: "Indexing needs attention",
      activity: {
        tone: "failed",
        label: "Attention required",
        title: "Indexing stopped",
        detail: state.indexPollError || intake.error || "Review the error, then retry indexing.",
      },
      canTalk: false,
      running: false,
    };
  }
  if (intake.state === "CONFIRMED") {
    return {
      phase: "ANALYSIS",
      scopeReady: false,
      badge: ["Scope confirmed", "success"],
      subtitle: "Coverage analysis follows the confirmed scope",
      activity: {
        tone: "complete",
        label: "Intake complete",
        title: "Analysis scope confirmed",
        detail: "Follow coverage analysis and its results on the right.",
      },
      canTalk: false,
      running: false,
    };
  }
  if (intake.state === "INDEXING" || state.busy) {
    const indexing = intake.state === "INDEXING";
    const job = indexing ? state.indexJob : null;
    const age = job?.updated_at ? Math.max(0, Date.now() - Date.parse(job.updated_at)) : 0;
    const disconnected = indexing && state.indexPollError;
    const stalled = job?.state === "running" && age >= 60000;
    const queued = job?.state === "queued";
    const attention = disconnected || stalled;
    return {
      phase: "WORKING",
      scopeReady: false,
      badge: attention ? ["Checking status", "failed"] : [queued ? "Queued" : "Agent working", "neutral"],
      subtitle: indexing ? "Reading the selected code" : "Understanding your target API",
      activity: {
        tone: attention ? "action" : "working",
        label: disconnected ? "Connection interrupted" : stalled ? "Progress needs attention" : queued ? "Waiting for a worker" : "Agent working",
        title: indexing ? (job?.progress || "Checking repository task status") : "Thinking about your target",
        detail: indexing
          ? disconnected
            ? `Unable to check the task: ${state.indexPollError}. Reconnecting automatically; the server task may still be running.`
            : stalled
              ? `No progress update for ${formatElapsed(age)}. The task may be taking longer or stalled; checking the server automatically.`
              : queued
                ? "This indexing job is queued behind another task. It has not started yet."
                : job?.updated_at
                  ? `Last server update ${formatElapsed(age)} ago. Progress reflects the current stage or an active indexing process.`
                  : "Waiting for the server to report the current stage."
          : "Comparing your description with APIs found in the repository.",
      },
      canTalk: false,
      running: true,
    };
  }
  if (state.clarificationError) {
    return {
      phase: "CONVERSATION_FAILED",
      scopeReady: false,
      badge: ["Model needs attention", "failed"],
      subtitle: "Retry the conversation or change the Agent connection",
      activity: {
        tone: "failed",
        label: "Conversation stopped",
        title: "Agent conversation failed",
        detail: state.clarificationError.message,
      },
      canTalk: true,
      running: false,
    };
  }
  if (scopeReady) {
    return {
      phase: "SCOPE_REVIEW",
      scopeReady: true,
      badge: ["Scope ready", "success"],
      subtitle: "Review the APIs declared in the confirmed headers before continuing",
      activity: {
        tone: "action",
        label: "Your review",
        title: "The analysis scope is ready",
        detail: "Review the paths and example APIs below, then confirm the scope.",
      },
      canTalk: true,
      running: false,
    };
  }
  if (state.selectedHeaders.size && !selectionReviewed) {
    return {
      phase: "NEEDS_INPUT", scopeReady: false,
      badge: ["Selection changed", "waiting"],
      subtitle: "Keep selecting, or review the combined scope",
      activity: {
        tone: "action", label: "Your selection", title: `${state.selectedHeaders.size} headers selected`,
        detail: "You can select more headers across questions. Review the full selection when you are ready.",
      },
      canTalk: true, running: false,
    };
  }
  if (blockers.length) {
    return {
      phase: "NEEDS_INPUT",
      scopeReady: false,
      badge: ["Headers need attention", "failed"],
      subtitle: "Some selected declarations could not be resolved",
      activity: {
        tone: "action",
        label: "Review required",
        title: "The selected headers are incomplete",
        detail: "Choose different headers below, or correct the source/index and start a new analysis.",
      },
      canTalk: true,
      running: false,
    };
  }
  return {
    phase: "NEEDS_INPUT",
    scopeReady: false,
    badge: ["Waiting for you", "waiting"],
    subtitle: "Answer one question so the Agent can finish the scope",
    activity: {
      tone: "action",
      label: "Waiting for you",
      title: "The Agent needs one clarification",
      detail: state.clarification?.candidates?.length
        ? "Select one or more headers, reject these suggestions, or answer freely below."
        : "Reply in your own words below. You are not limited to predefined choices.",
    },
    canTalk: ["CLARIFYING", "PLAN_REVIEW"].includes(intake.state),
    running: false,
  };
}

function renderAgent() {
  const started = Boolean(state.intake);
  const presentation = intakePresentation();
  elements["workspace-root-value"].textContent = state.session?.workspaceRoot || "Unavailable";
  elements["workspace-root-value"].title = state.session?.workspaceRoot || "";
  elements["intake-start"].hidden = started;
  elements["agent-workspace"].hidden = !started;
  elements["agent-title"].textContent = started ? "Coverage Agent" : "Start a coverage analysis";
  elements["agent-subtitle"].textContent = presentation.subtitle;
  const confirmed = state.intake?.state === "CONFIRMED";
  elements["app-shell"].classList.toggle("results-mode", confirmed);
  renderFlowSteps();
  renderAgentStatus(presentation);
  renderSetupAvailability();
  if (!started) {
    renderRecentAnalyses();
    return;
  }

  const known = state.known;
  const headers = state.intake.plan_preview?.target?.headers || [];
  elements["known-summary"].textContent = [known.buildRoot, known.projectPath, known.testPath, known.targetApi]
    .filter(Boolean).join(" · ");
  elements["known-details"].replaceChildren(
    node("dt", {}, "Workspace Root"), node("dd", {}, state.session?.workspaceRoot || ""),
    node("dt", {}, "Build Root"), node("dd", {}, known.buildRoot),
    node("dt", {}, "Project Path"), node("dd", {}, known.projectPath),
    node("dt", {}, "Test Path"), node("dd", {}, known.testPath),
    node("dt", {}, "Target API"), node("dd", {}, known.targetApi),
    ...(confirmed && headers.length
      ? [node("dt", {}, "Headers"), node("dd", {}, headers.join(", "))]
      : []),
  );
  renderAgentActivity(presentation);
  renderConversation(presentation);
  renderHeaderSelection();
  renderPlan(presentation);
  const canTalk = presentation.canTalk;
  elements["agent-form"].hidden = confirmed;
  elements["agent-input"].disabled = state.busy || !canTalk;
  elements["agent-form"].querySelector("button").disabled = state.busy || !canTalk;
  elements["agent-input"].placeholder = canTalk
    ? "Add context or revise the target API…"
    : "The code is being indexed…";
}

// Steps match the setup cards: connect, choose code, confirm scope, results.
function renderFlowSteps() {
  const connected = Boolean(state.session?.modelConnection?.connected);
  const current = !state.intake
    ? connected ? 2 : 1
    : state.intake.state === "CONFIRMED" ? 4 : 3;
  for (const item of elements["flow-steps"].children) {
    const step = Number(item.dataset.step);
    item.className = step < current ? "done" : step === current ? "current" : "";
    if (step === current) item.setAttribute("aria-current", "step");
    else item.removeAttribute("aria-current");
  }
}

function renderAgentActivity(presentation) {
  elements["index-recovery"].hidden = state.intake?.state !== "FAILED";
  elements["retry-index"].disabled = state.busy;
  elements["conversation-recovery"].hidden = !state.clarificationError;
  elements["result-actions"].hidden = state.intake?.state !== "CONFIRMED";
  elements["retry-conversation"].disabled = state.busy || state.connecting;
  elements["change-conversation-model"].disabled = state.busy || state.connecting;
  elements["change-conversation-model"].textContent = state.session?.modelConnection?.connected ? "Change model" : "Reconnect Agent";
  const hidden = presentation.phase === "SCOPE_REVIEW";
  elements["agent-activity"].hidden = hidden;
  if (hidden) {
    setActivityClockRunning(false);
    return;
  }
  const configuration = presentation.activity;
  elements["agent-activity"].className = `agent-activity ${configuration.tone}`;
  elements["agent-activity-label"].textContent = configuration.label;
  elements["agent-activity-title"].textContent = configuration.title;
  elements["agent-activity-detail"].textContent = configuration.detail;
  setActivityClockRunning(presentation.running);
  if (presentation.running) {
    updateActivityElapsed();
  } else {
    const labels = {
      NEEDS_INPUT: "Waiting for you",
      SCOPE_REVIEW: "Ready to review",
      ANALYSIS: "Confirmed",
      FAILED: "Stopped",
      CONVERSATION_FAILED: "Stopped",
    };
    elements["agent-activity-elapsed"].textContent = labels[presentation.phase] || "Ready";
  }
}

function currentActivityElapsedMs() {
  return state.activityElapsedMs + (state.activityStartedAt ? Date.now() - state.activityStartedAt : 0);
}

function formatElapsed(milliseconds) {
  const seconds = Math.max(0, Math.floor(milliseconds / 1000));
  const minutes = Math.floor(seconds / 60);
  const remainingSeconds = seconds % 60;
  return minutes ? `${minutes}m ${remainingSeconds}s` : `${remainingSeconds}s`;
}

function updateActivityElapsed() {
  if (!elements["agent-activity-elapsed"]) return;
  const started = state.intake?.state === "INDEXING" && state.indexJob?.started_at;
  const elapsed = started ? Date.now() - Date.parse(started) : currentActivityElapsedMs();
  elements["agent-activity-elapsed"].textContent = `${formatElapsed(elapsed)} elapsed`;
}

function setActivityClockRunning(running) {
  if (running && !state.activityStartedAt) {
    state.activityStartedAt = Date.now();
    state.activityTimer = setInterval(() => {
      updateActivityElapsed();
      if (state.intake?.state === "INDEXING") renderAgentActivity(intakePresentation());
    }, 1000);
  } else if (!running && state.activityStartedAt) {
    state.activityElapsedMs += Date.now() - state.activityStartedAt;
    state.activityStartedAt = null;
    if (state.activityTimer) clearInterval(state.activityTimer);
    state.activityTimer = null;
  }
}

function resetActivityClock() {
  if (state.activityTimer) clearInterval(state.activityTimer);
  state.activityTimer = null;
  state.activityStartedAt = null;
  state.activityElapsedMs = 0;
}

function renderAgentStatus(presentation) {
  const pill = elements["agent-status"];
  if (!presentation.badge) {
    pill.hidden = true;
    return;
  }
  const [label, tone] = presentation.badge;
  pill.textContent = label;
  pill.className = `status-pill ${tone}`;
  pill.hidden = false;
}

function renderConversation(presentation) {
  const fragment = document.createDocumentFragment();
  for (const message of state.messages) {
    const card = node("article", { className: `message ${message.role}` });
    card.append(node("span", { className: "speaker" }, message.role === "user" ? "You" : "Coverage Agent"));
    for (const paragraph of String(message.text || "").split("\n\n")) {
      if (paragraph) card.append(node("p", {}, paragraph));
    }
    if (message.bullets?.length) {
      const list = node("ul");
      for (const item of message.bullets) list.append(node("li", {}, item));
      card.append(list);
    }
    if (message.candidates?.length) {
      const active = message.candidates === state.clarification?.candidates && canEditSelection();
      card.append(node("p", { className: "candidate-help" }, "Suggested product headers — select any that apply"));
      const choices = node("div", { className: "candidate-list" });
      for (const candidate of message.candidates) {
        const checked = (candidate.draft?.headers || []).every((path) => state.selectedHeaders.has(path));
        choices.append(node("label", { className: "candidate-button" },
          node("input", {
            type: "checkbox", checked, disabled: !active,
            dataset: { candidateId: candidate.candidate_id },
            ariaLabel: candidate.label,
          }),
          node("span", {}, node("strong", {}, candidate.label), node("small", {}, candidate.reason)),
        ));
      }
      choices.append(node("button", {
        className: "candidate-reject",
        type: "button",
        disabled: !active,
        dataset: { action: "reject-candidates" },
      }, node("strong", {}, "None of these"), node("small", {}, "Describe it in your own words")));
      card.append(choices);
    }
    fragment.append(card);
  }
  if (presentation.phase === "WORKING" && state.intake?.state !== "INDEXING") {
    fragment.append(node("article", { className: "message agent thinking-message" },
      node("span", { className: "speaker" }, "Coverage Agent"),
      node("div", { className: "thinking-line" },
        node("span", { className: "thinking-dots", ariaHidden: "true" },
          node("i"), node("i"), node("i")),
        node("span", {}, "Thinking and checking repository evidence…"),
      ),
    ));
  }
  const conversation = elements.conversation;
  const scrollTop = conversation.scrollTop;
  conversation.replaceChildren(fragment);
  if (conversation.childElementCount === state.conversationLength) {
    // Re-rendering the same messages, e.g. after a checkbox change, keeps the reader's place.
    conversation.scrollTop = scrollTop;
  } else {
    state.conversationLength = conversation.childElementCount;
    // Show the newest message from its first line; a long one would otherwise open mid-text.
    const latest = conversation.lastElementChild;
    conversation.scrollTop = latest
      ? latest.getBoundingClientRect().top - conversation.getBoundingClientRect().top
        + conversation.scrollTop - parseFloat(getComputedStyle(conversation).paddingTop)
      : 0;
  }
  updateConversationEdges();
}

function updateConversationEdges() {
  const conversation = elements.conversation;
  conversation.classList.toggle("more-above", conversation.scrollTop > 1);
  conversation.classList.toggle("more-below",
    conversation.scrollTop + conversation.clientHeight < conversation.scrollHeight - 1);
}

function renderPlan(presentation) {
  const preview = state.intake?.plan_preview;
  elements["plan-card"].hidden = !presentation.scopeReady;
  elements["confirm-plan"].disabled = state.busy || !presentation.scopeReady;
  if (!presentation.scopeReady) return;
  const count = preview.target?.apis?.length || 0;
  const headers = preview.target?.headers || [];
  elements["plan-summary"].textContent = `${count} exact API${count === 1 ? "" : "s"} derived from ${headers.length} selected header${headers.length === 1 ? "" : "s"}`;
  elements["plan-overview"].replaceChildren(
    node("dt", {}, "Build Root"), node("dd", {}, state.known?.buildRoot || ""),
    node("dt", {}, "Product code"), node("dd", {}, (preview.project?.productPaths || []).join(", ")),
    node("dt", {}, "Tests"), node("dd", {}, (preview.project?.testPaths || []).join(", ")),
    node("dt", {}, "Selected headers"), node("dd", {}, headers.join(", ")),
  );
  const warnings = preview.healthCheck?.warnings || [];
  elements["plan-warnings"].hidden = warnings.length === 0;
  elements["plan-warnings"].replaceChildren(...(warnings.length ? [
    node("strong", {}, `${warnings.length} declaration${warnings.length === 1 ? " has" : "s have"} no implementation in this Build and will not be counted`),
    node("ul", {}, ...warnings.map((item) => node("li", {}, item.detail))),
  ] : []));
  const samples = (preview.target?.apis || []).slice(0, 5).map((api) =>
    api.signature || api.qualifiedName || api.name || api.nodeId
  );
  elements["plan-api-samples"].replaceChildren(
    ...samples.map((label) => node("li", {}, node("code", {}, label))),
    ...(count > samples.length
      ? [node("li", { className: "more-apis" }, `+ ${count - samples.length} more exact APIs`)]
      : []),
  );
  elements["plan-json"].textContent = JSON.stringify(preview, null, 2);
}

// Cross-language links: exact ones are part of the path; probable ones only point at one.
function coverageNotes(item) {
  const bridges = (item.call_chain || []).map((step) => step.incoming_edge?.bridge).filter(Boolean);
  if (item.coverage === "covered" && bridges.length) {
    return [node("span", { className: "coverage-note" }, `Cross-language (${[...new Set(bridges)].join(", ")})`)];
  }
  const possible = item.possible_cross_language_path;
  if (item.coverage !== "covered" && possible) {
    const where = possible.evidence ? ` at ${possible.evidence}` : "";
    return [node("span", { className: "coverage-note" }, `Possible cross-language path (${possible.bridge}${where}), needs confirmation`)];
  }
  return [];
}

function renderReport() {
  const body = elements["report-body"];
  const analysis = state.analysis;
  elements["download-report"].hidden = analysis?.status !== "completed";
  elements["save-report"].hidden = true;
  elements["report-subtitle"].textContent = "Static coverage of the exact APIs you confirm.";
  if (analysis?.status === "completed") {
    const results = analysis.report?.classifications || [];
    const covered = results.filter((item) => item.coverage === "covered").length;
    const notCovered = results.filter((item) => item.coverage === "not_covered");
    const wrappers = results.some((item) => item.wrapper_status);
    const filter = ["covered", "not_covered"].includes(state.resultFilter) ? state.resultFilter : "all";
    const headings = ["AI analysis", "API", "Coverage", ...(wrappers ? ["Wrapper evidence"] : [])];
    const table = node("table", { className: "coverage-table" },
      node("thead", {}, node("tr", {}, ...headings.map((text) => node("th", {}, text)))),
      node("tbody", {}, ...results.map((item) => {
        const selectable = item.coverage === "not_covered";
        return node("tr", { hidden: filter !== "all" && item.coverage !== filter },
          node("td", {}, selectable ? node("input", {
            type: "checkbox",
            checked: state.selectedGapApiIds.has(item.api_node_id),
            dataset: { gapApiId: item.api_node_id },
            ariaLabel: `Select ${item.api_name} for AI test-gap analysis`,
          }) : "—"),
          node("td", {}, node("code", {}, item.api_name)),
          node("td", {}, item.coverage === "covered" ? "Covered" : "Not covered", ...coverageNotes(item)),
          ...(wrappers ? [node("td", {}, item.wrapper_status?.replaceAll("_", " ") || "—")] : []),
        );
      })),
    );
    const report = state.report?.run_id === analysis.run_id ? state.report : null;
    const reportSection = node("section", { className: "report-section" });
    const error = state.reportRequestedRunId === analysis.run_id ? state.reportError : null;
    if (error || report?.status === "failed") {
      setReportStatus("Report unavailable", "failed");
      reportSection.append(reportProgress("Report could not be generated", error || report.error || "Please retry report generation.", true));
    } else if (report?.status === "completed" && state.markdown) {
      setReportStatus("Complete", "success");
      elements["save-report"].hidden = false;
      reportSection.append(node("a", {
        className: "button secondary",
        href: `/api/reports/${encodeURIComponent(report.report_id)}/download`,
      }, "Download Markdown"));
      if (state.coverageDetailView?.runId !== analysis.run_id) {
        state.coverageDetailView = createCoverageDetailView(analysis.run_id);
      }
      const markdown = renderMarkdown(state.markdown, {
        expandedApiIds: state.expandedApiDetails,
        coverageDetails: analysis.report, detailView: state.coverageDetailView,
      });
      if (!state.markdown.split(/\r?\n/).some((line) => line.trim() === "## API coverage detail")) {
        if (analysis.report?.test_entry_paths_complete === true) {
          markdown.append(renderCoverageDetails(analysis.report, state.coverageDetailView));
        } else markdown.append(
          node("h2", {}, "API coverage detail"),
          node("p", {}, covered
            ? "All test entries were not recorded in this older report. Run a new coverage analysis to list every test entry and its call path."
            : "No covered APIs were recorded."),
        );
      }
      reportSection.append(markdown);
    } else {
      setReportStatus("Generating report", "waiting");
      reportSection.append(reportProgress("Generating your report", "Coverage analysis is complete. Your report will appear automatically."));
    }
    const chip = (value, label, count) => node("button", {
      className: `filter-chip${filter === value ? " active" : ""}`,
      type: "button",
      ariaPressed: String(filter === value),
      dataset: { action: "filter-results", filter: value },
    }, label, node("span", {}, String(count)));
    const analysisResult = node("div", { className: "analysis-result" },
      node("h2", {}, `${covered} of ${results.length} APIs covered`),
      node("p", {}, wrappers
        ? "Coverage is based on forward paths from enabled tests. Wrapper evidence does not add coverage credit."
        : "Coverage is based on forward paths from enabled tests."),
      ...(notCovered.length ? [node("div", { className: "gap-cta" },
        node("strong", {}, `${notCovered.length} API${notCovered.length === 1 ? " has" : "s have"} no test path`),
        node("button", { className: "button primary small", type: "button", dataset: { action: "select-gaps" } },
          "Suggest tests with AI"),
      )] : []),
      node("div", { className: "result-filters", role: "group", ariaLabel: "Show" },
        chip("all", "All", results.length),
        chip("covered", "Covered", covered),
        chip("not_covered", "Not covered", notCovered.length),
      ),
      table,
    );
    body.replaceChildren(analysisResult);
    if (notCovered.length) {
      body.append(renderGapAnalysisPanel());
    }
    body.append(reportSection);
    return;
  }
  if (analysis?.status === "failed") {
    setReportStatus("Failed", "failed");
    const card = reportProgress("Coverage analysis stopped", analysis.error || "Analysis did not complete.");
    card.append(node("button", { className: "button secondary", type: "button", dataset: { action: "retry-analysis" } }, "Retry analysis"));
    body.replaceChildren(card);
    return;
  }
  if (state.intake?.state === "CONFIRMED") {
    setReportStatus("Analyzing", "waiting");
    body.replaceChildren(reportProgress("Analyzing test coverage", "Reading tests, tracing call paths, and checking the confirmed inputs."));
    return;
  }
  setReportStatus(null);
  const ready = intakePresentation().scopeReady;
  body.replaceChildren(emptyState("▤", ready ? "Scope ready for confirmation" : "Your analysis will appear here",
    ready ? "Confirm the headers on the left to start coverage analysis." : "Select your code and clarify the target headers on the left.",
    !ready));
}

function scheduleAnalysisPoll() {
  if (state.analysisTimer) clearTimeout(state.analysisTimer);
  if (["planned", "analyzing"].includes(state.analysis?.status)) {
    state.analysisTimer = setTimeout(pollAnalysis, 1000);
  }
}

async function pollAnalysis() {
  state.analysisTimer = null;
  const runId = state.intake?.run_id;
  const previousRunId = state.analysis?.run_id;
  if (!runId) return;
  try {
    const result = await api(`/api/runs/${encodeURIComponent(runId)}/analysis`);
    if (state.intake?.run_id !== runId) return;
    state.analysis = result;
    if (previousRunId && previousRunId !== result.run_id) {
      state.selectedGapApiIds = new Set();
      state.gapAnalysis = null;
      state.gapProgress = null;
      state.openGapSections = new Set();
      state.gapError = null;
    }
  } catch (error) {
    if (state.intake?.run_id !== runId) return;
    addMessage(`analysis-status-${runId}`, "agent", `Could not refresh analysis status: ${error.message}`);
  }
  scheduleAnalysisPoll();
  render();
}

async function retryAnalysis() {
  if (!state.intake) return;
  try {
    state.analysis = await api(`/api/runs/${encodeURIComponent(state.intake.run_id)}/analyze`, { method: "POST", body: "{}" });
    scheduleAnalysisPoll();
  } catch (error) {
    addMessage(`analysis-retry-${Date.now()}`, "agent", error.message);
  }
  render();
}

function setReportStatus(label, tone = "neutral") {
  const pill = elements["report-status"];
  pill.hidden = !label;
  pill.textContent = label || "";
  pill.className = `status-pill ${tone}`;
}

function emptyState(icon, title, copy, sample = false) {
  return node("div", { className: "empty-state" },
    node("div", { className: "empty-state-inner" },
      node("div", { className: "empty-icon", ariaHidden: "true" }, icon),
      node("h2", {}, title),
      node("p", {}, copy),
      ...(sample ? [sampleResult()] : []),
    )
  );
}

// A faded picture of a finished analysis, so the empty pane shows what to expect.
function sampleResult() {
  const row = (name, covered) => node("div", { className: "sample-row" },
    node("code", {}, name),
    node("span", { className: covered ? "covered" : "not-covered" }, covered ? "Covered" : "Not covered"));
  return node("div", { className: "sample-result", ariaHidden: "true" },
    node("strong", {}, "2 of 3 APIs covered"),
    row("net_open()", true),
    row("net_send()", true),
    row("net_reset()", false),
  );
}

function reportProgress(title, copy, failed = false) {
  const card = node("div", { className: `progress-card${failed ? " failed" : ""}` },
    node("div", { className: "report-progress-mark", ariaHidden: "true" }, failed ? "!" : "✦"),
    node("h2", {}, title),
    node("p", {}, copy),
  );
  if (failed) card.append(node("button", { className: "button secondary retry-button", type: "button", dataset: { action: "retry-report" } }, "Retry report"));
  return card;
}

async function startAnalysis(event) {
  event.preventDefault();
  showError(elements["form-error"], "");
  if (!state.session?.modelConnection?.connected) {
    showError(elements["form-error"], "Connect your Agent in step 1 before starting the analysis.");
    elements["model-api-key"].focus();
    return;
  }
  const known = {
    buildRoot: elements["build-root"].value.trim(),
    projectPath: elements["project-path"].value.trim(),
    testPath: elements["test-path"].value.trim(),
    targetApi: elements["target-api"].value.trim(),
  };
  if (!known.buildRoot || !known.projectPath || !known.testPath || !known.targetApi) {
    showError(elements["form-error"], "Build Root, Project Path, Test Path and Target API are all required.");
    return;
  }
  setBusy(true);
  try {
    const result = await api("/api/intake/guided", { method: "POST", body: JSON.stringify(known) });
    state.known = {
      ...known,
      buildRoot: result.inference.buildRoot,
      projectPath: result.inference.projectPath,
      testPath: result.inference.testPath,
    };
    elements["build-root"].value = result.inference.buildRoot;
    elements["project-path"].value = result.inference.projectPath;
    elements["test-path"].value = result.inference.testPath;
    persistPathPreferences();
    rememberAnalysis(state.known);
    state.intake = result.intake;
    state.inference = result.inference;
    state.messages = [];
    state.messageKeys = new Set();
    resetActivityClock();
    render();
    scheduleIndexPoll(250);
  } catch (error) {
    showError(elements["form-error"], error.message);
  } finally {
    setBusy(false);
    render();
  }
}

function scheduleIndexPoll(delay = 700) {
  if (state.indexTimer) clearTimeout(state.indexTimer);
  if (state.intake?.state === "INDEXING") state.indexTimer = setTimeout(pollIndex, delay);
}

async function pollIndex() {
  state.indexTimer = null;
  if (state.intake?.state !== "INDEXING") return;
  const sessionId = state.intake.session_id;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 10000);
  try {
    const path = `/api/intake/${encodeURIComponent(sessionId)}`;
    const [intake, job] = await Promise.all([
      api(path, { signal: controller.signal }),
      api(`${path}/index-status`, { signal: controller.signal }),
    ]);
    if (state.intake?.session_id !== sessionId) return;
    state.intake = intake;
    state.indexJob = job;
    state.indexPollError = null;
    if (state.intake.state === "INDEXING") {
      scheduleIndexPoll();
    } else if (state.intake.state === "CLARIFYING") {
      await resolveTarget(state.inference.targetText, state.inference.intent, false);
    } else if (state.intake.state === "FAILED") {
      addMessage("index-failed", "agent", state.intake.error || "Repository indexing failed.");
    }
  } catch (error) {
    if (state.intake?.session_id !== sessionId) return;
    state.indexPollError = error.name === "AbortError" ? "Status request timed out" : error.message;
    scheduleIndexPoll(3000);
  } finally {
    clearTimeout(timeout);
    controller.abort();
  }
  render();
}

function canEditSelection() {
  return !state.busy && ["CLARIFYING", "PLAN_REVIEW"].includes(state.intake?.state);
}

function selectionMatchesPreview() {
  const headers = state.intake?.plan_preview?.target?.headers;
  return Boolean(headers && headers.length === state.selectedHeaders.size
    && headers.every((path) => state.selectedHeaders.has(path)));
}

function renderHeaderSelection() {
  const editable = canEditSelection();
  elements["header-selection"].hidden = !["CLARIFYING", "PLAN_REVIEW"].includes(state.intake?.state)
    || (!state.selectedHeaders.size && !state.intake?.plan_preview);
  elements["selected-header-summary"].textContent = `${state.selectedHeaders.size} selected header${state.selectedHeaders.size === 1 ? "" : "s"}`;
  elements["selected-header-list"].replaceChildren(...[...state.selectedHeaders].sort().map((path) =>
    node("li", {}, node("span", {}, path), node("button", {
      type: "button", className: "button secondary small", disabled: !editable,
      dataset: { removeHeader: path }, ariaLabel: `Remove ${path}`,
    }, "Remove")),
  ));
  elements["review-headers"].disabled = !editable || !state.selectedHeaders.size || selectionMatchesPreview();
  elements["more-headers"].disabled = !editable;
}

async function retryIndex() {
  if (state.intake?.state !== "FAILED" || state.busy) return;
  const sessionId = state.intake.session_id;
  setBusy(true);
  try {
    const intake = await api(`/api/intake/${encodeURIComponent(sessionId)}/retry`, {
      method: "POST", body: JSON.stringify({ revision: state.intake.revision }),
    });
    if (state.intake?.session_id !== sessionId) return;
    state.intake = intake;
    state.indexJob = null;
    state.indexPollError = null;
    resetActivityClock();
    scheduleIndexPoll(0);
  } catch (error) {
    if (state.intake?.session_id === sessionId) state.indexPollError = error.message;
  } finally {
    setBusy(false);
    render();
  }
}

function isCandidateRejection(text) {
  const value = String(text || "").toLocaleLowerCase();
  return [
    /\bnone\b/, /\bneither\b/, /\bnot (?:one|any|these|those|right|what)\b/,
    /\b(?:do not|don't|does not|doesn't|no) match\b/, /\bwrong\b/,
    /都不是/, /都不对/, /不匹配/, /不符合/, /不是.*(?:想要|需要)/,
    /没有.*(?:匹配|符合|想要|需要)/,
  ].some((pattern) => pattern.test(value));
}

function rejectCurrentCandidates() {
  for (const candidate of state.clarification?.candidates || []) {
    if (!(candidate.draft?.headers || []).some((path) => state.selectedHeaders.has(path))) {
      state.rejectedCandidateIds.add(candidate.candidate_id);
    }
  }
}

async function resolveTarget(text, draft = null, echoUser = true, forceReject = false, retryRequest = null, suggestionsOnly = false) {
  const sessionId = state.intake?.session_id;
  if (!sessionId) return;
  const history = retryRequest?.history || state.messages.slice(-12).map((message) => ({
    role: message.role,
    text: message.text,
  }));
  if (echoUser) addMessage(`user-${Date.now()}`, "user", text);
  if (forceReject || isCandidateRejection(text)) {
    rejectCurrentCandidates();
  }
  const request = retryRequest || {
    text,
    draft,
    rejectedCandidateIds: [...state.rejectedCandidateIds],
    selectedHeaders: [...state.selectedHeaders],
    suggestionsOnly,
    history,
  };
  state.clarificationError = null;
  setBusy(true);
  render();
  try {
    const proposal = await api(`/api/intake/${encodeURIComponent(sessionId)}/clarify`, {
      method: "POST",
      body: JSON.stringify(request),
    });
    if (state.intake?.session_id !== sessionId) return;
    state.clarification = proposal;
    if (proposal.draft) {
      if (proposal.notice) {
        addMessage(`model-${Date.now()}`, "agent", proposal.notice);
      }
      for (const path of proposal.draft.headers || []) state.selectedHeaders.add(path);
      addMessage(`selection-${Date.now()}`, "agent", "Added these headers to your selection. You can add more, remove headers, or review the combined scope.");
      return;
    }
    const candidates = proposal.candidates || [];
    addMessage(`question-${Date.now()}`, "agent", proposal.question?.prompt || "Which product area should be analyzed?", { candidates });
  } catch (error) {
    if (state.intake?.session_id !== sessionId) return;
    if (error.code === "ModelConnectionRequiredError" && state.session?.modelConnection) {
      state.session.modelConnection.connected = false;
    }
    state.clarificationError = { message: error.message, request };
  } finally {
    if (state.intake?.session_id === sessionId) {
      setBusy(false);
      render();
    }
  }
}

async function retryConversation() {
  const request = state.clarificationError?.request;
  if (request && !state.busy) await resolveTarget(request.text, request.draft, false, false, request);
}

function chooseCandidate(candidateId, checked) {
  if (!canEditSelection()) return;
  const candidate = state.clarification?.candidates?.find((item) => item.candidate_id === candidateId);
  if (!candidate) return;
  for (const path of candidate.draft.headers) {
    if (checked) state.selectedHeaders.add(path);
    else state.selectedHeaders.delete(path);
  }
  if (checked) state.rejectedCandidateIds.delete(candidateId);
  // Update selection controls without rebuilding the focused checkbox or scrolling.
  const presentation = intakePresentation();
  renderAgentActivity(presentation);
  renderAgentStatus(presentation);
  elements["agent-subtitle"].textContent = presentation.subtitle;
  renderHeaderSelection();
  renderPlan(presentation);
  renderReport();
}

async function reviewSelectedHeaders() {
  if (!canEditSelection() || !state.selectedHeaders.size) return;
  const intent = { headers: [...state.selectedHeaders].sort() };
  addMessage(`selection-review-${Date.now()}`, "user", `Review these ${intent.headers.length} headers.`, { bullets: intent.headers });
  await submitIntent(intent, [{
    questionKey: "target-headers", answerSource: "manual", value: intent,
  }]);
}

async function submitIntent(intent, clarificationAnswers) {
  const sessionId = state.intake?.session_id;
  setBusy(true);
  render();
  try {
    const intake = await api(`/api/intake/${encodeURIComponent(sessionId)}/intent`, {
      method: "POST",
      body: JSON.stringify({ revision: state.intake.revision, ...intentPayload(intent), clarificationAnswers }),
    });
    if (state.intake?.session_id !== sessionId) return;
    state.intake = intake;
    state.clarificationError = null;
    const blockers = state.intake.plan_preview?.healthCheck?.blockers || [];
    if (blockers.length) {
      addMessage(
        `blocked-${state.intake.revision}`,
        "agent",
        "The selected headers cannot be confirmed yet. Review the details below. Choose another header, or correct the source/index and start a new analysis.",
        { bullets: blockers.map((item) => item.detail) },
      );
    } else {
      const count = state.intake.plan_preview?.target?.apis?.length || 0;
      const paths = state.intake.plan_preview?.project?.productPaths?.join(", ") || "inferred source paths";
      const headers = state.intake.plan_preview?.target?.headers || [];
      const warnings = state.intake.plan_preview?.healthCheck?.warnings || [];
      addMessage(`plan-${state.intake.revision}`, "agent", `Prepared ${headers.length} selected product header${headers.length === 1 ? "" : "s"} and ${count} exact target APIs for review.`, {
        bullets: [
          `Headers: ${headers.join(", ")}`,
          `Product code: ${paths}`,
          ...warnings.map((item) => `Not counted (no implementation found): ${item.detail}`),
        ],
      });
    }
  } catch (error) {
    if (state.intake?.session_id !== sessionId) return;
    addMessage(`intent-error-${Date.now()}`, "agent", `The target needs clarification: ${error.message}`);
  } finally {
    if (state.intake?.session_id === sessionId) {
      setBusy(false);
      render();
    }
  }
}

function intentPayload(intent) {
  return { headers: intent.headers || [] };
}

async function confirmPlan() {
  if (!canEditSelection() || !intakePresentation().scopeReady) return;
  const sessionId = state.intake.session_id;
  setBusy(true);
  render();
  try {
    const confirmed = await api(`/api/intake/${encodeURIComponent(sessionId)}/confirm`, {
      method: "POST",
      body: JSON.stringify({ revision: state.intake.revision }),
    });
    if (state.intake?.session_id !== sessionId) return;
    state.intake = confirmed.intake;
    state.analysis = confirmed.analysis;
    addMessage("confirmed", "agent", "The scope is confirmed. Coverage analysis has started.");
    scheduleAnalysisPoll();
  } catch (error) {
    if (state.intake?.session_id !== sessionId) return;
    addMessage(`confirm-error-${Date.now()}`, "agent", `The Plan could not be confirmed: ${error.message}`);
  } finally {
    if (state.intake?.session_id === sessionId) {
      setBusy(false);
      render();
    }
  }
}

function ensureReport() {
  if (state.analysis?.status === "completed" && state.reportRequestedRunId !== state.analysis.run_id) {
    void generateReport();
  }
}

async function generateReport() {
  const runId = state.analysis?.run_id;
  if (!runId || state.analysis.status !== "completed") return;
  if (state.reportGenerating && state.reportRequestedRunId === runId) return;
  const requestId = ++state.reportRequestId;
  const isCurrent = () => state.analysis?.run_id === runId && state.reportRequestId === requestId;
  state.reportRequestedRunId = runId;
  state.reportGenerating = true;
  state.reportError = null;
  if (state.report?.run_id !== runId) {
    state.report = null;
    state.markdown = "";
    state.expandedApiDetails = new Set();
    state.coverageDetailView = null;
  }
  if (state.reportTimer) clearTimeout(state.reportTimer);
  state.reportTimer = null;
  render();
  try {
    let report = await api(`/api/runs/${encodeURIComponent(runId)}/report`, { method: "POST", body: "{}" });
    if (!isCurrent()) return;
    if (report.status === "failed") {
      report = await api(`/api/reports/${encodeURIComponent(report.report_id)}/retry`, { method: "POST", body: "{}" });
      if (!isCurrent()) return;
    }
    if (report.status === "pending") {
      try {
        report = await api(`/api/reports/${encodeURIComponent(report.report_id)}/generate`, { method: "POST", body: "{}" });
      } catch (error) {
        if (!isCurrent()) return;
        if (error.status !== 409) throw error;
        // The server or another browser may have claimed the same durable report request.
        report = await api(`/api/reports/${encodeURIComponent(report.report_id)}`);
      }
    }
    if (!isCurrent()) return;
    state.report = report;
    if (report.status === "completed") {
      await loadMarkdown();
    } else scheduleReportPoll();
  } catch (error) {
    if (isCurrent()) state.reportError = error.message;
  } finally {
    if (isCurrent()) {
      state.reportGenerating = false;
      render();
    }
  }
}

function scheduleReportPoll() {
  if (state.reportTimer) clearTimeout(state.reportTimer);
  if (["pending", "running"].includes(state.report?.status)) state.reportTimer = setTimeout(pollReport, 1500);
}

async function pollReport() {
  state.reportTimer = null;
  if (!["pending", "running"].includes(state.report?.status)) return;
  const runId = state.analysis?.run_id;
  const reportId = state.report.report_id;
  const requestId = state.reportRequestId;
  const isCurrent = () => state.analysis?.run_id === runId && state.reportRequestId === requestId;
  try {
    const report = await api(`/api/reports/${encodeURIComponent(reportId)}`);
    if (!isCurrent()) return;
    state.report = report;
    if (state.report.status === "completed") await loadMarkdown();
    else scheduleReportPoll();
  } catch (error) {
    if (!isCurrent()) return;
    state.reportError = error.message;
  }
  if (isCurrent()) render();
}

async function loadMarkdown() {
  const report = state.report;
  const requestId = state.reportRequestId;
  const markdown = await api(`/api/reports/${encodeURIComponent(report.report_id)}/content`);
  if (state.analysis?.run_id === report.run_id && state.reportRequestId === requestId) {
    state.markdown = markdown;
  }
}

async function retryReport() {
  await generateReport();
}

async function saveReport() {
  if (!state.report) return;
  if (!state.session?.authenticated) {
    state.pendingSave = true;
    showAuth("login");
    return;
  }
  try {
    state.report = await api(`/api/reports/${encodeURIComponent(state.report.report_id)}/save`, { method: "POST", body: "{}" });
    toast("Report saved to your Profile.");
    render();
  } catch (error) {
    toast(error.message);
  }
}

function downloadReport() {
  if (state.analysis?.status !== "completed") return;
  window.location.assign(`/api/runs/${encodeURIComponent(state.analysis.run_id)}/coverage`);
}

function resetAnalysis() {
  state.busy = false;
  state.indexJob = null;
  state.indexPollError = null;
  if (state.analysisTimer) clearTimeout(state.analysisTimer);
  state.analysisTimer = null;
  state.analysis = null;
  if (state.indexTimer) clearTimeout(state.indexTimer);
  if (state.reportTimer) clearTimeout(state.reportTimer);
  resetActivityClock();
  state.intake = null;
  state.inference = null;
  state.known = null;
  state.clarification = null;
  state.clarificationError = null;
  state.connectionEditing = false;
  state.report = null;
  state.reportGenerating = false;
  state.reportRequestedRunId = null;
  state.reportRequestId += 1;
  state.reportError = null;
  state.markdown = "";
  state.expandedApiDetails = new Set();
  state.coverageDetailView = null;
  state.resultFilter = "all";
  state.selectedGapApiIds = new Set();
  state.gapAnalysis = null;
  state.gapProgress = null;
  state.openGapSections = new Set();
  state.gapAnalyzing = false;
  state.gapError = null;
  state.messages = [];
  state.messageKeys = new Set();
  state.rejectedCandidateIds = new Set();
  state.selectedHeaders = new Set();
  state.indexTimer = null;
  state.reportTimer = null;
  state.directoryListing = null;
  state.directoryBrowser = null;
  elements["intake-form"].reset();
  restorePathPreferences();
  showError(elements["form-error"], "");
  render();
}

// A new analysis of the same code, with the target ready to edit.
function changeTarget() {
  const known = state.known;
  resetAnalysis();
  if (!known) return;
  elements["build-root"].value = known.buildRoot;
  elements["project-path"].value = known.projectPath;
  elements["test-path"].value = known.testPath;
  elements["target-api"].value = known.targetApi;
  elements["target-api"].focus();
  elements["target-api"].select();
}

function selectGaps() {
  if (!state.selectedGapApiIds.size) {
    const ids = (state.analysis?.report?.classifications || [])
      .filter((item) => item.coverage === "not_covered")
      .map((item) => item.api_node_id)
      .slice(0, GAP_SELECTION_LIMIT);
    state.selectedGapApiIds = new Set(ids);
    render();
  }
  elements["report-body"].querySelector(".gap-analysis-panel")
    ?.scrollIntoView({ behavior: "smooth", block: "start" });
}

function renderGapAnalysisPanel() {
  const connected = Boolean(state.session?.modelConnection?.connected);
  const panel = node("section", { className: "gap-analysis-panel" },
    node("div", { className: "gap-analysis-heading" },
      node("div", {},
        node("span", { className: "coverage-eyebrow" }, "AI TEST GAP ANALYSIS"),
        node("h2", {}, "Generate grounded test-change suggestions"),
        node("p", {}, "Uses the selected model and bounded frozen source evidence. Suggestions do not modify code or add coverage credit."),
      ),
      node("button", {
        className: "button primary",
        type: "button",
        disabled: state.gapAnalyzing || !connected || state.selectedGapApiIds.size === 0,
        dataset: { action: "analyze-test-gaps" },
      }, state.gapAnalyzing ? "Analyzing gaps…" : `Analyze ${state.selectedGapApiIds.size || ""} selected gap${state.selectedGapApiIds.size === 1 ? "" : "s"}`.replace("  ", " ")),
    ),
  );
  if (!connected) {
    panel.append(node("p", { className: "gap-analysis-notice" }, "Connect a model before requesting AI suggestions."));
  }
  if (state.gapError) {
    panel.append(node("p", { className: "error" }, state.gapError));
  }
  const runId = state.analysis?.run_id;
  // A rerun in progress replaces the previous suggestions.
  const progress = state.gapProgress?.runId === runId ? state.gapProgress : null;
  const artifact = !progress && (state.gapAnalysis?.run_id === runId || state.gapAnalysis?.runId === runId) ? state.gapAnalysis : null;
  const manifest = (progress || artifact)?.evidenceManifest || artifact?.evidence_manifest || [];
  const files = new Map(manifest.map((item) => [item.refId, item.filePath]));
  const renderSuggestion = (suggestion) => renderGapSuggestion(suggestion, files);
  if (artifact) {
    const count = artifact.suggestions.length;
    panel.append(
      node("div", { className: "gap-analysis-toolbar" },
        node("strong", {}, `${count} AI suggestion${count === 1 ? "" : "s"}`),
        node("span", {}, `Model: ${artifact.model}`),
        node("a", {
          className: "button secondary small",
          href: `/api/runs/${encodeURIComponent(runId)}/test-gaps/download`,
        }, "Download suggestions"),
      ),
      ...artifact.suggestions.map(renderSuggestion),
      ...(artifact.failures || []).map(renderGapFailure),
    );
  } else if (progress) {
    // Each API is answered separately; show every answer as soon as it arrives.
    const finished = new Set([...progress.suggestions, ...progress.failures].map((item) => item.apiNodeId));
    const pending = progress.apiNodeIds.filter((id) => !finished.has(id));
    panel.append(
      node("div", { className: "gap-analysis-toolbar" },
        node("strong", {}, `${finished.size} of ${progress.apiNodeIds.length} APIs analyzed`),
      ),
      ...progress.suggestions.map(renderSuggestion),
      ...progress.failures.map(renderGapFailure),
      ...pending.map((id) => gapCard(gapApiLabel(id), node("span", { className: "gap-status" }, "Analyzing…"))),
    );
  }
  return panel;
}

function gapApiLabel(apiNodeId) {
  const item = (state.analysis?.report?.classifications || []).find((value) => value.api_node_id === apiNodeId);
  return item?.api_name || apiNodeId;
}

function gapFunctionName(label) {
  // "int net_close(int fd)" -> "net_close"; anything else is shown as it is.
  return label.match(/([A-Za-z_~][\w~]*(?:::[A-Za-z_~][\w~]*)*)\s*\(/)?.[1] || label;
}

function gapCard(label, badge, ...content) {
  const name = gapFunctionName(label);
  return node("article", { className: "gap-suggestion-card" },
    node("header", {},
      node("div", { className: "gap-title" },
        node("h3", {}, name),
        name === label ? null : node("code", { className: "gap-signature" }, label),
      ),
      badge,
    ),
    ...content,
  );
}

function renderGapFailure(failure) {
  return gapCard(failure.apiLabel,
    node("span", { className: "gap-status failed" }, "Not analyzed"),
    node("p", { className: "error" }, failure.error),
  );
}

function gapCitations(citations, files) {
  // The file name and lines; the full path is in the tooltip.
  const locations = new Map();
  for (const citation of citations || []) {
    const path = files.get(citation.refId || citation.ref_id);
    if (!path) continue;
    const start = citation.startLine ?? citation.start_line;
    const end = citation.endLine ?? citation.end_line;
    const lines = start === end ? `${start}` : `${start}-${end}`;
    locations.set(`${path}:${lines}`, `${path.split("/").pop()}:${lines}`);
  }
  return [...locations].map(([title, label]) => node("code", { className: "gap-cite", title }, label));
}

function renderGapSuggestion(suggestion, files = new Map()) {
  const reasons = suggestion.uncovered_reason || suggestion.uncoveredReason || [];
  const targetFile = suggestion.target_test_file || suggestion.targetTestFile;
  const code = suggestion.candidate_gtest ?? suggestion.candidateGtest ?? "";
  const section = (title, values) => values?.length
    ? node("div", { className: "gap-suggestion-section" },
      node("h4", {}, title),
      // A single point reads as a sentence, not a list.
      values.length === 1
        ? node("p", {}, values[0])
        : node("ul", {}, ...values.map((item) => node("li", {}, item))),
    )
    : null;
  const apiNodeId = suggestion.api_node_id || suggestion.apiNodeId;
  const details = [
    section("Change strategy", suggestion.change_strategy || suggestion.changeStrategy),
    section("Fixtures and mocks", suggestion.fixtures_and_mocks || suggestion.fixturesAndMocks),
    section("Setup", suggestion.setup_steps || suggestion.setupSteps),
    section("Assumptions", suggestion.assumptions),
    section("Risks", suggestion.risks),
    section("Missing evidence", suggestion.missing_evidence || suggestion.missingEvidence),
  ].filter(Boolean);
  return gapCard(suggestion.api_label || suggestion.apiLabel,
    node("span", { className: `confidence-badge ${suggestion.confidence}` }, `${suggestion.confidence} confidence`),
    targetFile ? node("p", { className: "gap-file" }, "Add to ", node("code", {}, targetFile)) : null,
    section("Why it is currently not covered",
      reasons.map((item) => node("span", {}, item.claim, " ", ...gapCitations(item.citations, files)))),
    section("Assertions", suggestion.assertions),
    code
      ? renderGapCode(code)
      : node("p", { className: "gap-analysis-notice" }, "No code candidate was generated because evidence was insufficient."),
    details.length ? gapToggle(`${apiNodeId}:details`, "Details", ...details) : null,
  );
}

function renderGapCode(code) {
  const copy = node("button", { className: "gap-copy", type: "button" }, "Copy");
  copy.addEventListener("click", async () => {
    try {
      await copyText(code);
      copy.textContent = "Copied";
      setTimeout(() => { copy.textContent = "Copy"; }, 1600);
    } catch {
      toast("Could not copy the code; select it instead.");
    }
  });
  // One element per line, so the lines left to confirm stand out.
  const lines = code.split("\n").map((line) =>
    node("span", { className: /\/\/\s*TODO\b/.test(line) ? "gap-todo" : "" }, line || " "));
  return node("div", { className: "gap-code" },
    node("div", { className: "gap-code-heading" }, node("h4", {}, "Candidate GoogleTest"), copy),
    node("pre", {}, node("code", { className: "language-cpp" }, ...lines)),
  );
}

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  // Pages served over plain HTTP have no Clipboard API.
  const area = node("textarea", { value: text, readOnly: true });
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.append(area);
  area.select();
  const copied = document.execCommand("copy");
  area.remove();
  if (!copied) throw new Error("Copy failed");
}

function gapToggle(key, summary, ...content) {
  // The panel is rebuilt when another answer arrives; keep an opened section open.
  const element = node("details", { className: "gap-toggle", open: state.openGapSections.has(key) },
    node("summary", {}, summary),
    ...content,
  );
  element.addEventListener("toggle", () => {
    if (element.open) state.openGapSections.add(key);
    else state.openGapSections.delete(key);
  });
  return element;
}

async function analyzeSelectedTestGaps() {
  const runId = state.analysis?.run_id;
  if (!runId || state.gapAnalyzing || !state.selectedGapApiIds.size) return;
  state.gapAnalyzing = true;
  state.gapError = null;
  state.gapProgress = null;
  render();
  const route = `/api/runs/${encodeURIComponent(runId)}/test-gaps`;
  try {
    try {
      await api(route, { method: "POST", body: JSON.stringify({ apiNodeIds: [...state.selectedGapApiIds] }) });
    } catch (error) {
      // 409: an analysis for this run is already running; wait for it instead.
      if (error.status !== 409) throw error;
    }
    // The model calls run on the server and can take minutes; answers arrive one API at a time.
    let job = await api(`${route}/status`);
    while (job.status === "running") {
      if (state.analysis?.run_id !== runId) return;
      const answered = (job.suggestions?.length || 0) + (job.failures?.length || 0);
      const shown = state.gapProgress ? state.gapProgress.suggestions.length + state.gapProgress.failures.length : -1;
      if (job.apiNodeIds && answered !== shown) {
        state.gapProgress = {
          runId, apiNodeIds: job.apiNodeIds, suggestions: job.suggestions || [], failures: job.failures || [],
          evidenceManifest: job.evidenceManifest || [],
        };
        render();
      }
      await new Promise((resolve) => setTimeout(resolve, GAP_POLL_MS));
      if (state.analysis?.run_id !== runId) return;
      job = await api(`${route}/status`);
    }
    if (job.status === "failed") throw new Error(job.error || "AI test-gap analysis failed.");
    const artifact = await api(route);
    if (state.analysis?.run_id !== runId) return;
    state.gapAnalysis = artifact;
    state.gapProgress = null;
    const failed = artifact.failures?.length || 0;
    toast(failed
      ? `AI suggestions generated for ${artifact.suggestions.length} of ${artifact.suggestions.length + failed} APIs. Review them before changing code.`
      : "AI test-gap suggestions generated. Review them before changing code.");
  } catch (error) {
    if (state.analysis?.run_id === runId) {
      state.gapError = error.message;
      state.gapProgress = null;
    }
  } finally {
    state.gapAnalyzing = false;
    render();
  }
}

function setAuthMode(mode) {
  state.authMode = mode;
  const register = mode === "register";
  elements["auth-title"].textContent = register ? "Create a Profile" : state.pendingSave ? "Log in to save" : "Log in";
  elements["auth-copy"].textContent = register
    ? "Create a password-protected Profile. Your current analysis stays open."
    : state.pendingSave
      ? "Your current analysis stays open. Signing in is only required to save this report to your Profile."
      : "Signing in is optional and enables your personal Profile.";
  elements["login-tab"].classList.toggle("active", !register);
  elements["register-tab"].classList.toggle("active", register);
  elements["display-name-group"].hidden = !register;
  elements["confirm-password-group"].hidden = !register;
  elements.password.autocomplete = register ? "new-password" : "current-password";
  elements["auth-submit"].textContent = register ? "Create Profile" : "Log in";
  showError(elements["auth-error"], "");
}

function showAuth(mode = "login") {
  setAuthMode(mode);
  elements["auth-backdrop"].hidden = false;
  elements.username.focus();
}

function hideAuth() {
  elements["auth-backdrop"].hidden = true;
  elements["auth-form"].reset();
  showError(elements["auth-error"], "");
}

async function authenticate(event) {
  event.preventDefault();
  const register = state.authMode === "register";
  showError(elements["auth-error"], "");
  if (register && elements.password.value !== elements["confirm-password"].value) {
    showError(elements["auth-error"], "Passwords do not match.");
    return;
  }
  try {
    await api(`/api/auth/${register ? "register" : "login"}`, {
      method: "POST",
      body: JSON.stringify({
        username: elements.username.value,
        password: elements.password.value,
        displayName: elements["display-name"].value,
      }),
    });
    state.session = await api("/api/session");
    hideAuth();
    if (state.pendingSave) {
      state.pendingSave = false;
      await saveReport();
    }
    render();
  } catch (error) {
    showError(elements["auth-error"], error.message);
  }
}

async function logout() {
  try {
    await api("/api/auth/logout", { method: "POST", body: "{}" });
    state.session = await api("/api/session");
    elements["account-menu"].hidden = true;
    toast("Signed out. Guest use remains available.");
    render();
  } catch (error) {
    toast(error.message);
  }
}

function toast(message) {
  elements.toast.textContent = message;
  elements.toast.hidden = false;
  setTimeout(() => { elements.toast.hidden = true; }, 2800);
}

function node(tag, attributes = {}, ...children) {
  const element = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (key === "className") element.className = value;
    else if (key === "dataset") Object.assign(element.dataset, value);
    else if (key === "ariaHidden") element.setAttribute("aria-hidden", String(value));
    else element[key] = value;
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined) continue;
    element.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return element;
}

function renderMarkdown(markdown, {
  expandedApiIds = null, coverageDetails = null, detailView = null,
} = {}) {
  const root = node("article", { className: "markdown-report" });
  let container = root;
  let inCoverageDetail = false;
  const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) { index += 1; continue; }
    if (line.startsWith("```")) {
      const language = line.slice(3).trim();
      const code = [];
      index += 1;
      while (index < lines.length && !lines[index].startsWith("```")) code.push(lines[index++]);
      if (index < lines.length) index += 1;
      container.append(node("pre", {}, node("code", { className: language ? `language-${language}` : "" }, code.join("\n"))));
      continue;
    }
    const heading = /^(#{1,6})\s+(.+)$/.exec(line);
    if (heading) {
      const level = heading[1].length;
      if (level <= 2) {
        container = root;
        inCoverageDetail = level === 2 && heading[2].trim() === "API coverage detail";
      }
      if (inCoverageDetail && level === 2 && coverageDetails?.test_entry_paths_complete === true) {
        root.append(renderCoverageDetails(coverageDetails, detailView || createCoverageDetailView()));
        index += 1;
        let fenced = false;
        while (index < lines.length) {
          if (lines[index].startsWith("```")) fenced = !fenced;
          if (!fenced && /^#{1,2}\s+/.test(lines[index])) break;
          index += 1;
        }
        inCoverageDetail = false;
        continue;
      }
      if (inCoverageDetail && level === 3) {
        const summary = node("summary");
        appendInline(summary, heading[2]);
        const detailLines = [];
        index += 1;
        let fenced = false;
        while (index < lines.length) {
          const detailLine = lines[index];
          if (detailLine.startsWith("```")) fenced = !fenced;
          if (!fenced && /^#{1,3}\s+/.test(detailLine)) break;
          detailLines.push(detailLine);
          index += 1;
        }
        const key = detailLines.find((value) => value.startsWith("API node ID: ")) || heading[2];
        const group = node("details", { className: "api-coverage-detail", open: expandedApiIds?.has(key) || false }, summary);
        let loaded = false;
        const load = () => {
          if (loaded || !group.open) return;
          loaded = true;
          group.append(renderMarkdown(detailLines.join("\n")));
        };
        group.addEventListener("toggle", () => {
          if (group.open) expandedApiIds?.add(key);
          else expandedApiIds?.delete(key);
          load();
        });
        load();
        root.append(group);
        container = root;
        continue;
      }
      const title = node(`h${heading[1].length}`);
      appendInline(title, heading[2]);
      container.append(title);
      index += 1;
      continue;
    }
    if (/^\s*([-*_])(?:\s*\1){2,}\s*$/.test(line)) {
      container.append(node("hr")); index += 1; continue;
    }
    if (line.includes("|") && index + 1 < lines.length && /^\s*\|?\s*:?-{3,}/.test(lines[index + 1])) {
      const rows = [splitTableRow(line)];
      index += 2;
      while (index < lines.length && lines[index].includes("|") && lines[index].trim()) rows.push(splitTableRow(lines[index++]));
      const table = renderReportTable(rows);
      if (table) container.append(table);
      continue;
    }
    const listMatch = /^\s*([-*+] |\d+\. )(.+)$/.exec(line);
    if (listMatch) {
      const ordered = /^\d/.test(listMatch[1]);
      const list = node(ordered ? "ol" : "ul");
      while (index < lines.length) {
        const item = /^\s*([-*+] |\d+\. )(.+)$/.exec(lines[index]);
        if (!item || /^\d/.test(item[1]) !== ordered) break;
        const li = node("li"); appendInline(li, item[2]); list.append(li); index += 1;
      }
      container.append(list); continue;
    }
    if (line.startsWith(">")) {
      const quote = [];
      while (index < lines.length && lines[index].startsWith(">")) quote.push(lines[index++].replace(/^>\s?/, ""));
      const block = node("blockquote"); appendInline(block, quote.join(" ")); container.append(block); continue;
    }
    const paragraph = [line.trim()];
    index += 1;
    while (index < lines.length && lines[index].trim() && !isMarkdownBlock(lines, index)) paragraph.push(lines[index++].trim());
    const p = node("p"); appendInline(p, paragraph.join(" ")); container.append(p);
  }
  return root;
}

function createCoverageDetailView(runId = null) {
  return { runId, query: "", page: 0, entryPages: new Map(), expandedApis: new Set(), expandedEntries: new Set() };
}

function coverageLocation(step, compact = false) {
  const path = String(step?.file_path || "Not provided").replaceAll("\\", "/");
  const display = compact ? path.split("/").slice(-2).join("/") : path;
  return step?.start_line ? `${display}:${step.start_line}` : display;
}

function coverageDetailModel(report) {
  return (report.classifications || []).filter((api) => api.coverage === "covered").map((api) => {
    const entries = (api.test_entry_paths || []).map((entry) => {
      const chain = entry.call_chain || [];
      const label = chain[0]?.label || "Unnamed test entry";
      return { ...entry, label, chain, search: `${label} ${coverageLocation(chain[0])}`.toLowerCase() };
    }).sort((a, b) => a.label.localeCompare(b.label) || a.test_node_id.localeCompare(b.test_node_id));
    const label = api.api_name || entries[0]?.chain.at(-1)?.label || "Unnamed API";
    const location = coverageLocation(entries[0]?.chain.at(-1));
    // coverage.json keeps the shortest entries and counts every entry that reaches the API.
    const count = Math.max(entries.length, Number.isInteger(api.test_entry_count) ? api.test_entry_count : 0);
    return { id: api.api_node_id, label, location, entries, count, search: `${label} ${location}`.toLowerCase() };
  }).sort((a, b) => a.label.localeCompare(b.label) || a.id.localeCompare(b.id));
}

function filterCoverageDetails(apis, query) {
  const terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (!terms.length) return apis;
  return apis.map((api) => {
    if (terms.every((term) => api.search.includes(term))) return api;
    const entries = api.entries.filter((entry) => terms.every((term) => `${api.search} ${entry.search}`.includes(term)));
    return { ...api, entries, count: entries.length };
  }).filter((api) => api.entries.length);
}

function coveragePager(pageSize, label, change) {
  const caption = node("span", { className: "api-detail-page-count", ariaLive: "polite" });
  const previous = node("button", { type: "button", className: "api-detail-page-button", ariaLabel: `Previous ${label} page` }, "Previous");
  const next = node("button", { type: "button", className: "api-detail-page-button", ariaLabel: `Next ${label} page` }, "Next");
  let current = 0;
  previous.addEventListener("click", () => change(current - 1));
  next.addEventListener("click", () => change(current + 1));
  const element = node("nav", { className: "api-detail-pagination", ariaLabel: `${label} pages` },
    caption, node("span", { className: "api-detail-page-actions" }, previous, next));
  return {
    element,
    update(total, page) {
      current = Math.min(Math.max(0, page), Math.max(0, Math.ceil(total / pageSize) - 1));
      caption.textContent = total ? `${current * pageSize + 1}–${Math.min(total, (current + 1) * pageSize)} of ${total} ${label}` : `0 ${label}`;
      previous.disabled = current === 0;
      next.disabled = (current + 1) * pageSize >= total;
      previous.hidden = next.hidden = total <= pageSize;
      return current;
    },
  };
}

function renderCoveragePath(entry, api) {
  const path = node("ol", { className: "api-detail-path", ariaLabel: `Call path for ${entry.label}` });
  entry.chain.forEach((step, index) => {
    const edge = step.incoming_edge;
    const meta = node("div", { className: "api-detail-step-meta" },
      node("span", { title: `Definition: ${coverageLocation(step)}` }, coverageLocation(step, true)));
    if (edge?.line) {
      const caller = { file_path: entry.chain[index - 1]?.file_path, start_line: edge.line };
      meta.append(node("span", { title: `Call site: ${coverageLocation(caller)}` }, `Called from ${coverageLocation(caller, true)}`));
    }
    const phase = { before_test: "Test setup", test_body: "Test body", after_test: "Test cleanup" }[edge?.phase];
    if (phase) meta.append(node("span", { className: "api-detail-phase", title: edge.kind }, phase));
    if (edge?.buildActivity === "inactive_in_selected_build_but_included_as_candidate") {
      meta.append(node("span", { className: "api-detail-conditional", title: "This path includes a candidate edge from an inactive build branch." }, "Conditional branch"));
    }
    const endpoint = index === entry.chain.length - 1;
    path.append(node("li", { className: endpoint ? "api-detail-step target" : "api-detail-step" },
      node("span", { className: "api-detail-step-number", ariaHidden: true }, index + 1),
      node("div", { className: "api-detail-step-content" },
        node("code", { className: "api-detail-step-name" }, endpoint ? api.label : step.label), meta)));
  });
  return node("div", { className: "api-detail-path-panel" },
    node("p", { className: "api-detail-path-caption" }, `One shortest static path · ${Math.max(0, entry.chain.length - 1)} steps`), path);
}

function renderCoverageEntry(entry, api, view) {
  const key = JSON.stringify([api.id, entry.test_node_id]);
  const summary = node("summary", { className: "api-detail-entry-summary" },
    node("span", { className: "api-detail-chevron", ariaHidden: true }, "›"),
    node("span", { className: "api-detail-entry-label" },
      node("span", { className: "api-detail-test-name" }, entry.label),
      node("span", { className: "api-detail-entry-location", title: coverageLocation(entry.chain[0]) }, coverageLocation(entry.chain[0], true))),
    node("span", { className: `api-detail-relation ${entry.relation === "direct" ? "direct" : "indirect"}` }, entry.relation === "direct" ? "Direct" : "Indirect"),
    node("span", { className: "api-detail-length" }, `${Math.max(0, entry.chain.length - 1)} steps`));
  const row = node("details", { className: "api-detail-entry", open: view.expandedEntries.has(key) }, summary);
  let loaded = false;
  const load = () => {
    if (loaded || !row.open) return;
    loaded = true;
    row.append(renderCoveragePath(entry, api));
  };
  row.addEventListener("toggle", () => {
    if (row.open) view.expandedEntries.add(key);
    else view.expandedEntries.delete(key);
    load();
  });
  load();
  return row;
}

function renderCoverageApi(api, view) {
  const parens = api.label.indexOf("(");
  const name = parens < 0 ? api.label : api.label.slice(0, parens);
  const signature = parens < 0 ? "" : api.label.slice(parens);
  const summary = node("summary", { className: "api-detail-api-summary" },
    node("span", { className: "api-detail-chevron", ariaHidden: true }, "›"),
    node("span", { className: "api-detail-api-label", title: api.label },
      node("span", { className: "api-detail-api-name" }, name),
      signature ? node("span", { className: "api-detail-signature" }, signature) : null),
    node("span", { className: "api-detail-entry-count" }, `${api.count} ${api.count === 1 ? "entry" : "entries"}`));
  const group = node("details", { className: "api-detail-api", open: view.expandedApis.has(api.id) }, summary);
  let loaded = false;
  const load = () => {
    if (loaded || !group.open) return;
    loaded = true;
    const list = node("div", { className: "api-detail-entries" });
    const pager = coveragePager(8, "test entries", (page) => { view.entryPages.set(api.id, page); paint(); });
    const paint = () => {
      const page = pager.update(api.entries.length, view.entryPages.get(api.id) || 0);
      view.entryPages.set(api.id, page);
      list.replaceChildren(...api.entries.slice(page * 8, page * 8 + 8).map((entry) => renderCoverageEntry(entry, api, view)));
    };
    const content = node("div", { className: "api-detail-api-content" },
      node("p", { className: "api-detail-api-location" }, api.location),
      node("div", { className: "api-detail-entry-heading" }, "TEST ENTRIES", node("span", {}, "Expand an entry to see its call path")),
      api.count > api.entries.length
        ? node("p", { className: "api-detail-api-location" }, `The ${api.entries.length} shortest of ${api.count}`)
        : null,
      list, pager.element);
    group.append(content);
    paint();
  };
  group.addEventListener("toggle", () => {
    if (group.open) view.expandedApis.add(api.id);
    else view.expandedApis.delete(api.id);
    load();
  });
  load();
  return group;
}

function renderCoverageDetails(report, view = createCoverageDetailView()) {
  const apis = coverageDetailModel(report);
  const uniqueTests = new Set(apis.flatMap((api) => api.entries.map((entry) => entry.test_node_id))).size;
  const search = node("input", { className: "api-detail-search", type: "search", value: view.query,
    placeholder: "Search APIs or test entries…", ariaLabel: "Search APIs or test entries" });
  const clear = node("button", { className: "api-detail-clear", type: "button" }, "Clear");
  const list = node("div", { className: "api-detail-api-list" });
  const pager = coveragePager(8, "APIs", (page) => { view.page = page; paint(); });
  const paint = () => {
    const matches = filterCoverageDetails(apis, view.query);
    view.page = pager.update(matches.length, view.page);
    clear.hidden = !view.query;
    list.replaceChildren(...matches.slice(view.page * 8, view.page * 8 + 8).map((api) => renderCoverageApi(api, view)));
    if (!matches.length) list.append(node("p", { className: "api-detail-empty", role: "status" },
      apis.length ? "No APIs or test entries match your search." : "No covered APIs were recorded."));
  };
  search.addEventListener("input", () => {
    view.query = search.value;
    view.page = 0;
    view.entryPages.clear();
    paint();
  });
  clear.addEventListener("click", () => {
    search.value = view.query = "";
    view.page = 0;
    view.entryPages.clear();
    paint();
    search.focus();
  });
  const section = node("section", { className: "api-detail-browser", ariaLabel: "API coverage detail" },
    node("header", { className: "api-detail-header" },
      node("h2", {}, "API coverage detail"),
      node("p", {}, `${apis.length} covered APIs · ${uniqueTests} test entries`)),
    node("p", { className: "api-detail-intro" }, "Select an API, then a test entry to follow its call path."),
    node("div", { className: "api-detail-toolbar" }, search, clear), list, pager.element);
  paint();
  return section;
}

function isMarkdownBlock(lines, index) {
  const line = lines[index];
  return /^(#{1,6})\s+/.test(line)
    || line.startsWith("```")
    || /^\s*([-*+] |\d+\. )/.test(line)
    || line.startsWith(">")
    || (line.includes("|") && index + 1 < lines.length && /^\s*\|?\s*:?-{3,}/.test(lines[index + 1]));
}

function splitTableRow(line) {
  const source = line.trim().replace(/^\||\|$/g, "");
  const cells = [];
  let cell = "";
  for (let index = 0; index < source.length; index += 1) {
    if (source[index] === "\\" && index + 1 < source.length) {
      cell += source[index] + source[++index];
    } else if (source[index] === "|") {
      cells.push(cell.trim());
      cell = "";
    } else cell += source[index];
  }
  cells.push(cell.trim());
  return cells;
}

function reportNumber(value) {
  const number = Number(String(value).replaceAll(",", "").trim());
  return Number.isFinite(number) && number >= 0 ? number : null;
}

function reportRate(value) {
  const match = /^(\d+(?:\.\d+)?)%$/.exec(String(value).trim());
  if (!match) return null;
  const number = Number(match[1]);
  return Number.isFinite(number) && number >= 0 && number <= 100 ? number : null;
}

function summaryDashboard(rows) {
  const labels = ["Target APIs", "Covered APIs", "Not-covered APIs", "Direct coverage", "Indirect coverage"];
  if (rows[0]?.join("|") !== "Metric|Count|Rate") return null;
  const metrics = new Map(rows.slice(1).map((row) => [row[0], row]));
  if (!labels.every((label) => metrics.has(label))) return null;
  const values = labels.map((label) => {
    const row = metrics.get(label);
    return { label, count: reportNumber(row[1]), rate: reportRate(row[2]), rateText: row[2] };
  });
  if (values.some((metric) => metric.count === null || metric.rate === null)) return null;
  const byLabel = new Map(values.map((metric) => [metric.label, metric]));
  const covered = byLabel.get("Covered APIs");
  const target = byLabel.get("Target APIs");
  const hero = node("div", { className: "coverage-hero" },
    node("div", { className: "coverage-hero-copy" },
      node("span", { className: "coverage-eyebrow" }, "OVERALL API COVERAGE"),
      node("strong", { className: "coverage-score" }, covered.rateText),
      node("span", { className: "coverage-caption" }, `${covered.count} of ${target.count} target APIs covered`),
    ),
    node("progress", {
      className: "coverage-progress primary",
      max: 100,
      value: covered.rate,
      ariaLabel: `Overall API coverage ${covered.rateText}`,
    }),
  );
  const tones = ["neutral", "success", "danger", "direct", "indirect"];
  const cards = node("div", { className: "coverage-metric-grid" }, ...values.map((metric, index) =>
    node("article", { className: `coverage-metric-card ${tones[index]}` },
      node("span", { className: "coverage-metric-label" }, metric.label),
      node("strong", { className: "coverage-metric-value" }, String(metric.count)),
      node("span", { className: "coverage-metric-rate" }, metric.rateText),
      node("progress", {
        className: "coverage-progress",
        max: 100,
        value: metric.rate,
        ariaLabel: `${metric.label} ${metric.rateText}`,
      }),
    ),
  ));
  return node("section", { className: "coverage-dashboard", ariaLabel: "Coverage summary" }, hero, cards);
}

function testMetricDashboard(rows) {
  if (rows[0]?.join("|") !== "Test metric|Value") return null;
  const metrics = rows.slice(1).map((row) => ({
    label: row[0],
    rawValue: row[1],
    value: reportNumber(row[1]),
  }));
  if (!metrics.length || metrics.some((metric) =>
    metric.value === null && metric.rawValue !== "Not provided"
  )) return null;
  return node("section", { className: "test-metric-grid", ariaLabel: "Test analysis metrics" },
    ...metrics.map((metric) => node("article", { className: "test-metric-card" },
      node("strong", {}, metric.value === null ? metric.rawValue : String(metric.value)),
      node("span", {}, metric.label),
    )),
  );
}

function renderReportTable(rows) {
  return summaryDashboard(rows) || testMetricDashboard(rows);
}

function appendInline(parent, text) {
  const token = /(\\[\\`*_{}\[\]<>()#+.!|]|\[[^\]]+\]\([^)]+\)|`[^`]+`|\*\*[^*]+\*\*|__[^_]+__|\*[^*]+\*|_[^_]+_)/g;
  let cursor = 0;
  for (const match of text.matchAll(token)) {
    parent.append(document.createTextNode(text.slice(cursor, match.index)));
    const value = match[0];
    const link = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(value);
    if (value.startsWith("\\")) parent.append(document.createTextNode(value.slice(1)));
    else if (link && safeLink(link[2])) parent.append(node("a", { href: link[2], target: "_blank", rel: "noopener noreferrer" }, link[1]));
    else if (value.startsWith("`")) parent.append(node("code", {}, value.slice(1, -1)));
    else if (value.startsWith("**") || value.startsWith("__")) parent.append(node("strong", {}, value.slice(2, -2)));
    else parent.append(node("em", {}, value.slice(1, -1)));
    cursor = match.index + value.length;
  }
  parent.append(document.createTextNode(text.slice(cursor)));
}

function safeLink(value) {
  try {
    const url = new URL(value, window.location.origin);
    return ["http:", "https:", "mailto:"].includes(url.protocol);
  } catch (_) {
    return false;
  }
}

elements["intake-form"].addEventListener("submit", startAnalysis);
elements["model-connection-form"].addEventListener("submit", connectModel);
elements["model-load"].addEventListener("click", loadModelCatalog);
elements["model-api-key"].addEventListener("input", () => {
  showError(elements["model-connection-error"], "");
  invalidateModelCatalog();
});
elements["model-name"].addEventListener("change", renderModelConnection);
elements["model-disconnect"].addEventListener("click", disconnectModel);
elements["model-change"].addEventListener("click", editModelConnection);
elements["model-cancel-change"].addEventListener("click", cancelModelConnectionChange);
elements["model-dialog-close"].addEventListener("click", cancelModelConnectionChange);
elements["model-dialog"].addEventListener("cancel", (event) => {
  event.preventDefault();
  cancelModelConnectionChange();
});
elements["retry-conversation"].addEventListener("click", retryConversation);
elements["retry-index"].addEventListener("click", retryIndex);
elements["change-conversation-model"].addEventListener("click", editModelConnection);
elements["change-target"].addEventListener("click", changeTarget);
elements["recent-list"].addEventListener("click", (event) => {
  const index = event.target.closest("[data-recent-index]")?.dataset.recentIndex;
  if (index !== undefined) useRecentAnalysis(Number(index));
});
elements["browse-build-root"].addEventListener("click", () => openDirectoryBrowser("buildRoot"));
elements["browse-project-path"].addEventListener("click", () => openDirectoryBrowser("projectPath"));
elements["browse-test-path"].addEventListener("click", () => openDirectoryBrowser("testPath"));
for (const id of ["build-root", "project-path", "test-path"]) {
  elements[id].addEventListener("change", persistPathPreferences);
}
elements["directory-browser-close"].addEventListener("click", closeDirectoryBrowser);
elements["directory-browser-up"].addEventListener("click", () => {
  if (state.directoryListing?.parent !== null) {
    loadDirectory(state.directoryListing.parent).catch(() => {});
  }
});
elements["directory-browser-select"].addEventListener("click", selectDirectory);
elements["directory-browser-list"].addEventListener("click", (event) => {
  const path = event.target.closest("[data-directory-path]")?.dataset.directoryPath;
  if (path) loadDirectory(path).catch(() => {});
});
elements["directory-browser-backdrop"].addEventListener("click", (event) => {
  if (event.target === elements["directory-browser-backdrop"]) closeDirectoryBrowser();
});
elements["confirm-plan"].addEventListener("click", confirmPlan);
elements["review-headers"].addEventListener("click", reviewSelectedHeaders);
elements["more-headers"].addEventListener("click", () => {
  if (canEditSelection()) resolveTarget(`Find more headers for ${state.known?.targetApi || "this target"}. Keep my selected headers.`, null, true, false, null, true);
});
elements["selected-header-list"].addEventListener("click", (event) => {
  const path = event.target.closest("[data-remove-header]")?.dataset.removeHeader;
  if (path && canEditSelection()) {
    state.selectedHeaders.delete(path);
    render();
  }
});
elements["new-analysis"].addEventListener("click", resetAnalysis);
elements["download-report"].addEventListener("click", downloadReport);
elements["save-report"].addEventListener("click", saveReport);
elements["agent-form"].addEventListener("submit", async (event) => {
  event.preventDefault();
  const value = elements["agent-input"].value.trim();
  if (!value || state.busy) return;
  elements["agent-input"].value = "";
  await resolveTarget(value);
});
elements.conversation.addEventListener("scroll", updateConversationEdges, { passive: true });
window.addEventListener("resize", updateConversationEdges);
elements.conversation.addEventListener("change", (event) => {
  const candidateId = event.target.dataset.candidateId;
  if (candidateId) chooseCandidate(candidateId, event.target.checked);
});
elements.conversation.addEventListener("click", (event) => {
  if (event.target.closest('[data-action="reject-candidates"]')) {
    resolveTarget("None of these suggestions match what I mean.", null, true, true).then(() => {
      elements["agent-input"].focus();
    });
  }
});
elements["report-body"].addEventListener("change", (event) => {
  const apiId = event.target.dataset.gapApiId;
  if (!apiId) return;
  if (event.target.checked) {
    if (state.selectedGapApiIds.size >= GAP_SELECTION_LIMIT) {
      event.target.checked = false;
      toast("Select at most 12 uncovered APIs per AI analysis.");
      return;
    }
    state.selectedGapApiIds.add(apiId);
  } else state.selectedGapApiIds.delete(apiId);
  render();
});
elements["report-body"].addEventListener("click", (event) => {
  if (event.target.closest('[data-action="analyze-test-gaps"]')) analyzeSelectedTestGaps();
  if (event.target.closest('[data-action="retry-report"]')) retryReport();
  if (event.target.closest('[data-action="retry-analysis"]')) retryAnalysis();
  if (event.target.closest('[data-action="select-gaps"]')) selectGaps();
  const filter = event.target.closest('[data-action="filter-results"]')?.dataset.filter;
  if (filter) {
    state.resultFilter = filter;
    renderReport();
  }
});
elements["account-button"].addEventListener("click", () => {
  if (!state.session?.authenticated) showAuth("login");
  else elements["account-menu"].hidden = !elements["account-menu"].hidden;
});
elements["account-menu"].addEventListener("click", (event) => {
  if (event.target.closest('[data-action="logout"]')) logout();
});
elements["login-tab"].addEventListener("click", () => setAuthMode("login"));
elements["register-tab"].addEventListener("click", () => setAuthMode("register"));
elements["auth-form"].addEventListener("submit", authenticate);
elements["auth-close"].addEventListener("click", () => { state.pendingSave = false; hideAuth(); });
elements["auth-backdrop"].addEventListener("click", (event) => {
  if (event.target === elements["auth-backdrop"]) { state.pendingSave = false; hideAuth(); }
});

(async function initialize() {
  try {
    state.session = await api("/api/session");
    populateModelConnectionFields();
    restorePathPreferences();
  } catch (error) {
    showError(elements["form-error"], `The Agent session could not be opened: ${error.message}`);
  }
  render();
})();
